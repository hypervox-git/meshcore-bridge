# Position track of a moving node, published to Home Assistant as one sensor whose
# 'track' attribute is [[epoch, lat, lon], ...] - the Links page of the MeshCore map
# dashboard draws it. Raw history stays in pos_history; this is a thinned copy.
import json
import math
import time

from config import HA_PREFIX, MQTT_TOPIC
from bridge import mqtt_bridge, state

STAY_M = 30           # fixes this close together are one stop, not movement
MAX_POINTS = 400      # keeps the attribute under the 16 kB Home Assistant will record
IDLE_S = 1800         # while parked, refresh the sensor no more often than this
_last = {}            # node id -> the fix last published


def metres(a, b):
    """Distance between two [ts, lat, lon] fixes (flat-earth, fine at this scale)."""
    dy = (b[1] - a[1]) * 111320
    dx = (b[2] - a[2]) * 111320 * math.cos(math.radians(a[1]))
    return math.hypot(dx, dy)


def thin(history):
    """Reduce each stop to its first and last fix of the day; keep every moving fix."""
    out, start, last = [], None, None
    for fix in history:
        same_day = start and time.localtime(fix[0])[:3] == time.localtime(start[0])[:3]
        if same_day and metres(start, fix) < STAY_M:
            last = fix
            continue
        if last:
            out.append(last)
        out.append(fix)
        start, last = fix, None
    if last:
        out.append(last)
    return out[-MAX_POINTS:]


def publish(node_id, force=False):
    """Publish the track if the node moved, or has been parked for IDLE_S."""
    history = state.pos_history.get(node_id)
    if not history or not mqtt_bridge.HA_DISCOVERY or not state.mqtt_connected:
        return False
    fix, prev = history[-1], _last.get(node_id)
    if not force and prev and metres(prev, fix) < STAY_M and fix[0] - prev[0] < IDLE_S:
        return False
    safe = node_id.replace('!', '').replace(':', '_')
    name = state.node_db.get(node_id, {}).get('name') or node_id
    base = f"{MQTT_TOPIC}/nodes/{safe}/track"
    mqtt_bridge.mqttc.publish(f"{HA_PREFIX}/sensor/meshtastic_{safe}_track/config", json.dumps({
        "name": f"{name} Track", "unique_id": f"meshtastic_{safe}_track",
        "state_topic": base, "value_template": "{{ value_json.updated | timestamp_local }}",
        "device_class": "timestamp", "json_attributes_topic": base, "icon": "mdi:map-marker-path",
        "device": {"identifiers": [f"meshtastic_{safe}"], "name": name,
                   "model": "MeshCore node", "manufacturer": "MeshCore"}}), retain=True)
    mqtt_bridge.mqttc.publish(base, json.dumps(
        {"updated": fix[0], "node": name, "track": thin(history)}, separators=(',', ':')), retain=True)
    _last[node_id] = fix
    return True


def publish_all():
    """On (re)connect: every node that has sent position beacons."""
    for nid, node in list(state.node_db.items()):
        if node.get('beacon'):
            publish(nid, force=True)
