# MeshCore radio adapter.
#
# MeshCore's Python library is asyncio-based, so we run its event loop in a
# dedicated thread and marshal outbound sends onto that loop. Inbound events are
# translated into the data shapes the dashboard
# uses — a 'packet' with decoded.text for messages, decoded.position for
# adverts, per-node telemetry — so the UI, map, trails and MQTT view are reused.
#
# NOTE: exact payload dict keys vary by firmware / library version. Every field
# access below is defensive (_g helper). Set MESHCORE_DEBUG=True in config to log
# raw event payloads and confirm the mapping against your node, then tighten.
import asyncio
import os
import threading
import time

from meshcore import MeshCore, EventType

from config import SERIAL_PORT, BAUD_RATE
try:
    from config import MESHCORE_DEBUG
except Exception:
    MESHCORE_DEBUG = False

from bridge import state
from bridge.state import node_db, update_node_db, append_message, iface_ref
from bridge.extensions import socketio
from bridge import mqtt_bridge
from bridge.util import health_score
from bridge.history import record_position_history

_loop = None          # the asyncio loop (own thread)
mc = None             # MeshCore instance
_gone = None          # asyncio.Event: set when a connected link has been lost for good
RETRY_MIN = 5         # s, first reconnect delay (doubles on repeated failure)
RETRY_MAX = 60


# ---- helpers -----------------------------------------------------------------

def _g(payload, *keys, default=None):
    """First present key from a dict-ish payload (defensive against key drift)."""
    if isinstance(payload, dict):
        for k in keys:
            if k in payload and payload[k] is not None:
                return payload[k]
    return default


def _node_id(payload):
    key = _g(payload, 'pubkey_prefix', 'public_key', 'from', 'origin', 'key', default='')
    if key:
        return '!' + str(key)[:8]
    name = _g(payload, 'adv_name', 'name', 'from_name', default=None)
    return name or '?'


def _emit_status():
    socketio.emit('status', {'serial': state.serial_connected,
                             'mqtt': state.mqtt_connected,
                             'error': state.last_serial_error[0]}, namespace='/')


def _set_connected(ok, reason=None):
    state.serial_connected = ok
    state.last_serial_error[0] = None if ok else reason
    _emit_status()


def _publish_node(nid, name=None, snr=None, battery=None, lat=None, lon=None, hw=None):
    entry = {}
    if name is not None:
        entry['name'] = name
    if snr is not None:
        entry['snr'] = snr
    if battery is not None:
        entry['battery'] = battery
    if lat is not None and lon is not None:
        entry['lat'] = lat
        entry['lon'] = lon
    if hw is not None:
        entry['hw'] = hw
    if entry:
        update_node_db(nid, entry)
    score = health_score(node_db.get(nid, {}))
    mqtt_bridge.publish_ha_state(nid, 'health', score)
    if snr is not None:
        mqtt_bridge.publish_ha_state(nid, 'snr', snr)
    if battery is not None:
        mqtt_bridge.publish_ha_state(nid, 'battery', battery)


def _emit_packet(clean):
    """Feed the existing frontend (updateNodes/appendLog) + MQTT."""
    mqtt_bridge.publish_packet(clean)
    socketio.emit('packet', clean, namespace='/')


# ---- event handlers ----------------------------------------------------------

def _on_any(event):
    if MESHCORE_DEBUG:
        try:
            print(f"[meshcore] {event.type}: {event.payload}")
        except Exception:
            print(f"[meshcore] {event.type}")


def _on_dm(event):
    p = event.payload or {}
    nid = _node_id(p)
    text = _g(p, 'text', 'msg', 'message', default='')
    snr = _g(p, 'SNR', 'snr')
    ts = _msg_ts(p)
    # A DM is a conversation with one contact, NOT channel 0. Filing it as channel 0
    # (which is what this did until Dec 2026) drops private replies into the public
    # channel's thread, interleaved with public traffic.
    if text:
        append_message({'ts': ts * 1000, 'from': nid, 'text': text,
                        'peer': nid, 'channel': None, 'sent': False})
    _emit_packet({'from': nid, 'fromId': nid, 'peer': nid, 'channel': None,
                  'rxSnr': snr, 'rxTime': ts,
                  'decoded': {'portnum': 'TEXT_MESSAGE_APP', 'text': text}})
    _publish_node(nid, snr=snr)


_NAME_MAX = 32          # MeshCore adv_name limit


def _msg_ts(p):
    """Sender's clock, in whole seconds. Falls back to now when it is missing or
    obviously wrong (a node with an unset RTC reports 0 / 1970)."""
    try:
        ts = int(_g(p, 'sender_timestamp', 'recv_time', 'timestamp', default=0))
    except (TypeError, ValueError):
        ts = 0
    return ts if ts >= 946684800 else int(time.time())      # 946684800 = 2000-01-01


def _split_sender(text):
    """MeshCore channel messages carry no pubkey - the sender prefixes its own name
    into the text as 'Name: message'. Pull it out so the chat shows who sent it
    instead of '?'. Returns (sender_or_None, text_without_the_prefix)."""
    head, sep, tail = text.partition(': ')
    if sep and tail and 0 < len(head) <= _NAME_MAX and '\n' not in head:
        return head.strip(), tail
    return None, text


def _on_chan(event):
    p = event.payload or {}
    ch = int(_g(p, 'channel', 'channel_idx', 'chan', default=0))
    text = _g(p, 'text', 'msg', 'message', default='')
    sender, body = _split_sender(text)
    nid = sender or _node_id(p)
    snr = _g(p, 'SNR', 'snr')
    rssi = _g(p, 'RSSI', 'rssi')
    ts = _msg_ts(p)
    if text:
        append_message({'ts': ts * 1000, 'from': nid, 'text': body,
                        'channel': ch, 'sent': False})
    _emit_packet({'from': nid, 'fromId': nid, 'channel': ch, 'rxTime': ts,
                  'rxSnr': snr, 'rxRssi': rssi,
                  'decoded': {'portnum': 'TEXT_MESSAGE_APP', 'text': body}})


def _on_advert(event):
    p = event.payload or {}
    nid = _node_id(p)
    name = _g(p, 'adv_name', 'name')
    lat = _g(p, 'adv_lat', 'lat', 'latitude')
    lon = _g(p, 'adv_lon', 'lon', 'longitude')
    snr = _g(p, 'SNR', 'snr')
    if lat and lon:
        lat = round(float(lat), 6)
        lon = round(float(lon), 6)
        record_position_history(nid, lat, lon)
        mqtt_bridge.publish_position(nid, lat, lon)
        _emit_packet({'from': nid, 'fromId': nid,
                      'decoded': {'portnum': 'POSITION_APP',
                                  'position': {'latitudeI': int(lat * 1e7),
                                               'longitudeI': int(lon * 1e7)}}})
    _publish_node(nid, name=name, snr=snr, lat=lat and round(float(lat), 6),
                  lon=lon and round(float(lon), 6))
    try:                                  # persistent neighbour table: only nodes already near us
        from bridge import nbtable
        key = _g(p, 'public_key', 'pubkey', 'pubkey_prefix', default='')
        if key:
            nbtable.heard(key, 'advert', snr=snr, name=name, strict=True)
    except Exception as e:
        print(f'[nbtable] advert: {e}')


def _on_telemetry(event):
    p = event.payload or {}
    nid = _node_id(p)
    battery = _g(p, 'battery', 'bat', 'battery_level', 'voltage')
    _publish_node(nid, battery=battery)
    _emit_packet({'from': nid, 'fromId': nid,
                  'decoded': {'portnum': 'TELEMETRY_APP',
                              'telemetry': {'deviceMetrics': {'batteryLevel': battery}}}})


def _on_battery(event):
    # battery of the local companion node
    p = event.payload or {}
    lvl = _g(p, 'level', 'battery', 'percent', default=p if isinstance(p, (int, float)) else None)
    if lvl is not None and mc is not None:
        nid = _node_id(getattr(mc, 'self_info', {}) or {}) or 'self'
        _publish_node(nid, battery=lvl)


def _on_contact(event):
    p = event.payload or {}
    nid = _node_id(p)
    _publish_node(nid, name=_g(p, 'adv_name', 'name'),
                  hw=_g(p, 'type', 'contact_type'))


def _on_disconnect(event):
    """The library emits this only after it has given up reconnecting."""
    p = event.payload if isinstance(getattr(event, 'payload', None), dict) else {}
    _set_connected(False, f"link lost ({p.get('reason') or 'disconnected'})")
    if _gone is not None:
        _gone.set()


def _on_connected(event):
    p = event.payload if isinstance(getattr(event, 'payload', None), dict) else {}
    if p.get('reconnected'):                 # library-level auto-reconnect succeeded
        _set_connected(True)
        print("[meshcore] link restored.")


# ---- contact ingest ----------------------------------------------------------

def _ingest_contacts():
    try:
        contacts = getattr(mc, 'contacts', {}) or {}
        items = contacts.values() if isinstance(contacts, dict) else contacts
        for c in items:
            nid = _node_id(c)
            _publish_node(nid, name=_g(c, 'adv_name', 'name'),
                          hw=_g(c, 'type', 'contact_type'),
                          lat=_g(c, 'adv_lat', 'lat'), lon=_g(c, 'adv_lon', 'lon'))
    except Exception as e:
        print(f"[meshcore] contact ingest error: {e}")


# ---- async loop --------------------------------------------------------------

async def _connect_once():
    """One connection attempt. Raises with a human-readable reason on failure."""
    global mc
    if not os.path.exists(SERIAL_PORT):
        raise RuntimeError(f"serial port {SERIAL_PORT} not present (node unplugged or re-enumerated? "
                           "check `ls -l /dev/serial/by-id/` and SERIAL_PORT in config.py)")
    print(f"[meshcore] connecting serial {SERIAL_PORT} ...")
    # NB: create_serial() returns None (it does not raise) when the node doesn't answer.
    new = await MeshCore.create_serial(SERIAL_PORT, BAUD_RATE, auto_reconnect=True,
                                       max_reconnect_attempts=10)
    if new is None:
        raise RuntimeError(f"no response from the node on {SERIAL_PORT} - port busy (another "
                           "process using it?) or not flashed as a SERIAL companion")
    mc = new
    iface_ref[0] = mc
    # a single 'channels' emit gives the UI a channel-0 chat tab for sending
    socketio.emit('channels', [{'index': 0, 'name': 'public', 'role': 'PRIMARY',
                               'psk_type': 'meshcore'}], namespace='/')

    if MESHCORE_DEBUG:
        mc.subscribe(None, _on_any)
    mc.subscribe(EventType.CONTACT_MSG_RECV, _on_dm)
    mc.subscribe(EventType.CHANNEL_MSG_RECV, _on_chan)
    mc.subscribe(EventType.ADVERTISEMENT, _on_advert)
    mc.subscribe(EventType.NEW_CONTACT, _on_contact)
    mc.subscribe(EventType.TELEMETRY_RESPONSE, _on_telemetry)
    mc.subscribe(EventType.BATTERY, _on_battery)
    mc.subscribe(EventType.DISCONNECTED, _on_disconnect)
    mc.subscribe(EventType.CONNECTED, _on_connected)

    try:
        await mc.ensure_contacts()
    except Exception as e:
        print(f"[meshcore] ensure_contacts: {e}")
    _ingest_contacts()
    try:
        await mc.start_auto_message_fetching()
    except Exception as e:
        print(f"[meshcore] auto message fetch: {e}")
    _set_connected(True)


async def _supervise():
    """Connect, and keep reconnecting - at start-up and after the link is lost for good
    (e.g. the node was unplugged or USB power-cycled longer than the library retries)."""
    global _gone
    _gone = asyncio.Event()
    delay = RETRY_MIN
    while True:
        _gone.clear()
        try:
            await _connect_once()
            delay = RETRY_MIN
            print("[meshcore] connected.")
            await _gone.wait()
            print(f"[meshcore] link lost - reconnecting in {delay}s ...")
        except asyncio.CancelledError:
            raise
        except Exception as e:
            _set_connected(False, str(e))
            print(f"[meshcore] connect failed: {e} - retrying in {delay}s")
            delay = min(delay * 2, RETRY_MAX)
        old = mc
        if old is not None:
            try:
                await old.disconnect()
            except Exception:
                pass
        await asyncio.sleep(delay)


def _run_loop():
    global _loop
    _loop = asyncio.new_event_loop()
    asyncio.set_event_loop(_loop)
    _loop.create_task(_supervise())
    _loop.run_forever()


# ---- outbound (called from Flask threads) ------------------------------------

def _run(coro, timeout=12):
    if _loop is None:
        raise RuntimeError("MeshCore loop not started")
    fut = asyncio.run_coroutine_threadsafe(coro, _loop)
    return fut.result(timeout=timeout)


def send_channel(chan, text):
    return _run(mc.commands.send_chan_msg(int(chan), text))


def send_dm(dst, text):
    contact = mc.get_contact_by_name(dst) or dst
    return _run(mc.commands.send_msg(contact, text))


def request_telemetry(dst):
    contact = mc.get_contact_by_name(dst) or dst
    return _run(mc.commands.send_telemetry_req(contact))


# ---- lifecycle ---------------------------------------------------------------

_started = False


def start():
    # Idempotent: repeater_cli may hand over to us after the node's role changed, and
    # a second loop would fight for the same serial port.
    global _started
    if _started:
        return
    _started = True
    mqtt_bridge.send_hook = send_channel   # MQTT inject -> channel-0 send
    threading.Thread(target=_run_loop, daemon=True, name="meshcore-loop").start()
