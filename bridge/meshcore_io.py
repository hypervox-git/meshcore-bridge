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
import hashlib
import inspect
import os
import threading
import time

from meshcore import MeshCore, EventType

from config import SERIAL_PORT, BAUD_RATE
try:
    from config import MESHCORE_DEBUG
except Exception:
    MESHCORE_DEBUG = False

# Opening a serial port asserts DTR and RTS by default, which pulses an ESP32 board's
# auto-reset line: the node reboots every time the bridge (re)connects. Set
# SERIAL_DTR/SERIAL_RTS = False in config.py to hold them low and stop that. Left as
# None the library picks, and retries with DTR asserted if the node stays silent.
# MESHCORE_TRACE turns on the library's own debug log: every frame sent and received,
# in hex. That is the only way to tell "the node never replied" from "the reply arrived
# and could not be parsed". It is a firehose - leave it off unless chasing exactly that.
try:
    from config import MESHCORE_TRACE
except Exception:
    MESHCORE_TRACE = False

if MESHCORE_TRACE:
    import logging
    logging.basicConfig(level=logging.INFO)
    logging.getLogger('meshcore').setLevel(logging.DEBUG)

try:
    from config import SERIAL_DTR
except Exception:
    SERIAL_DTR = None
try:
    from config import SERIAL_RTS
except Exception:
    SERIAL_RTS = None

from bridge import state
from bridge.state import node_db, update_node_db, append_message, iface_ref
from bridge.extensions import socketio
from bridge import mqtt_bridge
from bridge.util import health_score
from bridge.history import record_position_history
from bridge import telbeacon, track

_loop = None          # the asyncio loop (own thread)
mc = None             # MeshCore instance
_gone = None          # asyncio.Event: set when a connected link has been lost for good
RETRY_MIN = 5         # s, first reconnect delay (doubles on repeated failure)
RETRY_MAX = 60
MSG_DRAIN_MAX = 50    # messages pulled per drain before yielding, so a backlog or a
                      # node that never says NO_MORE_MSGS cannot spin forever
CHANNEL_SCAN = 8      # slots read when listing the node's channel table (it reports
                      # max_channels 40, but channels in practice sit in the low slots)
DIAG_STEP_S = 8       # per-command bound in /api/node: one unsupported command costs a
                      # ~20 s timeout, and three of those sank the whole report
CHANNEL_MAX_TRIES = 3 # a node that refuses get_channel will refuse it every time; stop
                      # asking rather than tying up the link on a 20 s timeout a minute
HOUSEKEEP_S = 60      # contact re-fetch / channel retry. ensure_contacts() only reaches
                      # the node when the list is empty or the node marked it dirty, so
                      # this is nearly always a no-op

# MeshCore's well-known public-channel key. A channel holding this secret is the
# public channel; one holding all zeros is not configured at all.
PUBLIC_CHANNEL_SECRET = '8b3387e9c5cdea6ac9e5edbaa115cd72'

last_channels = []    # most recent channel table read off the node (for /api/channels
                      # to answer from while the link is down)
_channel_tries = 0    # get_channel attempts on this connection
_flush_handle = None  # pending coalesced node_db save
_draining = False     # a message drain is in flight
_drain_again = False  # ... and another MESSAGES_WAITING landed while it ran
_beacon_ts = {}       # node id -> time of the newest '#TEL:' beacon handled

try:
    from importlib.metadata import version as _pkg_version
    MESHCORE_LIB = _pkg_version('meshcore')
except Exception:
    MESHCORE_LIB = 'unknown'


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


def _contact_for(key):
    """The node's contact entry for a public key (a prefix is fine).

    Push events carry the sender's key and nothing else, so a name or a location
    has to come from here.
    """
    if not key or mc is None:
        return {}
    try:
        return mc.get_contact_by_key_prefix(str(key).lower()) or {}
    except Exception:
        return {}


def _loc(payload):
    """(lat, lon) rounded, or None. A contact with no position stores 0/0, which is
    'unknown' rather than a point in the Gulf of Guinea."""
    try:
        lat = float(_g(payload, 'adv_lat', 'lat', 'latitude', default=0) or 0)
        lon = float(_g(payload, 'adv_lon', 'lon', 'longitude', default=0) or 0)
    except (TypeError, ValueError):
        return None
    return (round(lat, 6), round(lon, 6)) if (lat or lon) else None


def _emit_status():
    socketio.emit('status', {'serial': state.serial_connected,
                             'mqtt': state.mqtt_connected,
                             'error': state.last_serial_error[0]}, namespace='/')


def _set_connected(ok, reason=None):
    state.serial_connected = ok
    state.last_serial_error[0] = None if ok else reason
    _emit_status()


def _publish_node(nid, name=None, snr=None, battery=None, lat=None, lon=None, hw=None,
                  save=True, advert=None):
    if not nid or nid == '?':          # no identifiable sender: nothing to file it under
        return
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
    try:                               # when it last advertised, by its own clock (capped at
        advert = min(int(advert or 0), int(time.time()))     # now). Unlike lastSeen, which a
    except (TypeError, ValueError):    # contact-list refresh stamps on every contact it holds.
        advert = 0
    if advert > node_db.get(nid, {}).get('advert', 0):
        entry['advert'] = advert
    # Always write, even with nothing to add: being heard from is itself the news, and
    # update_node_db stamps lastSeen. Skipping an empty entry (what this did until
    # Dec 2026) meant a node whose details we don't know yet was never recorded at all.
    update_node_db(nid, entry, save=save)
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


def _node_named(name):
    """Node id for an advertised name, or None. A re-keyed node leaves its old identity
    in node_db under the same name, so take the one that advertised most recently.
    lastSeen only stands in for a node with no advert time on file: see _publish_node."""
    ids = [nid for nid, n in node_db.items() if n.get('name') == name]
    return max(ids, default=None,
               key=lambda nid: node_db[nid].get('advert') or node_db[nid].get('lastSeen', 0))


def _on_beacon(sender, channel, text, ts):
    """File a '#TEL:' channel message as a position of the node that sent it.

    Not on channel 0: a channel message is identified only by the name in its text, and
    anyone can post under any name on the public channel."""
    loc = telbeacon.decode(text) if sender and channel != 0 else None
    nid = _node_named(sender) if loc else None
    if not nid:
        return
    ts = min(ts, int(time.time()))              # a sender clock running fast
    if ts <= _beacon_ts.get(nid, 0):            # repeat, or older than what we have
        return
    _beacon_ts[nid] = ts
    lat, lon = loc
    record_position_history(nid, lat, lon, ts)
    mqtt_bridge.publish_position(nid, lat, lon, tracker_state="None")
    _emit_packet({'from': nid, 'fromId': nid, 'rxTime': ts,
                  'decoded': {'portnum': 'POSITION_APP',
                              'position': {'latitudeI': int(lat * 1e7),
                                           'longitudeI': int(lon * 1e7)}}})
    _publish_node(nid, lat=lat, lon=lon)
    node_db[nid]['beacon'] = True               # track.publish_all() republishes these
    track.publish(nid)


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
    try:
        _on_beacon(sender, ch, body, ts)
    except Exception as e:
        print(f'[beacon] {e}')


def _on_advert(event):
    # The ADVERTISEMENT push carries the sender's public key and nothing else
    # (meshcore reader.py: {"public_key": <32 bytes hex>}). Its name and location live
    # in the node's own contact entry, so merge the two before reading fields off it.
    # Reading them straight from the payload - which is what this did until Dec 2026 -
    # left every field None, so _publish_node built an empty entry and no node was ever
    # recorded: an empty node list and map while the node held a full contact list.
    p = event.payload or {}
    key = _g(p, 'public_key', 'pubkey', 'pubkey_prefix', default='')
    merged = dict(_contact_for(key))
    merged.update(p)
    nid = _node_id(merged)
    name = _g(merged, 'adv_name', 'name')
    snr = _g(merged, 'SNR', 'snr')
    hw = _g(merged, 'type', 'contact_type')
    loc = _loc(merged)
    lat, lon = loc if loc else (None, None)
    if loc:
        record_position_history(nid, lat, lon)
        mqtt_bridge.publish_position(nid, lat, lon)
        _emit_packet({'from': nid, 'fromId': nid,
                      'decoded': {'portnum': 'POSITION_APP',
                                  'position': {'latitudeI': int(lat * 1e7),
                                               'longitudeI': int(lon * 1e7)}}})
    _publish_node(nid, name=name, snr=snr, lat=lat, lon=lon, hw=hw, advert=time.time())
    try:                                  # persistent neighbour table: only nodes already near us
        from bridge import nbtable
        if key:
            nbtable.heard(key, 'advert', snr=snr, name=name, lat=lat, lon=lon, strict=True)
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
    loc = _loc(p)
    _publish_node(nid, name=_g(p, 'adv_name', 'name'),
                  hw=_g(p, 'type', 'contact_type'),
                  lat=loc[0] if loc else None, lon=loc[1] if loc else None,
                  advert=_g(p, 'last_advert'))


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

def _ingest_contacts(items=None):
    """Put the node's contact list into node_db. Pass `items` when the contacts are in
    hand (a CONTACTS event payload); otherwise mc.contacts is read."""
    try:
        if items is None:
            contacts = getattr(mc, 'contacts', {}) or {}
            items = contacts.values() if isinstance(contacts, dict) else contacts
        for c in items:
            nid = _node_id(c)
            loc = _loc(c)
            # save=False: one file write at the end, not one per contact
            _publish_node(nid, name=_g(c, 'adv_name', 'name'),
                          hw=_g(c, 'type', 'contact_type'),
                          lat=loc[0] if loc else None, lon=loc[1] if loc else None,
                          save=False, advert=_g(c, 'last_advert'))
        state.save_node_db()
    except Exception as e:
        print(f"[meshcore] contact ingest error: {e}")


def _on_next_contact(event):
    """One contact out of the node's contact list.

    The list arrives as a stream of NEXT_CONTACT frames followed by a CONTACT_END, and
    only CONTACT_END makes the library raise CONTACTS and fill mc.contacts. A node whose
    CONTACT_END never arrives therefore leaves mc.contacts empty however many contacts
    it just sent - which is why every node showed up as a bare public key with no name
    or position. Each frame carries everything we need, so take it as it comes and don't
    wait for the terminator.
    """
    p = event.payload or {}
    nid = _node_id(p)
    loc = _loc(p)
    _publish_node(nid, name=_g(p, 'adv_name', 'name'),
                  hw=_g(p, 'type', 'contact_type'),
                  lat=loc[0] if loc else None, lon=loc[1] if loc else None,
                  save=False, advert=_g(p, 'last_advert'))
    _schedule_nodedb_save()


def _schedule_nodedb_save(delay=2.0):
    """Coalesce a burst of contact writes into one file write (the node DB lives on the
    Pi's SD card, and a contact list is tens of entries at a time)."""
    global _flush_handle
    if _loop is None:
        state.save_node_db()
        return
    if _flush_handle is not None:
        _flush_handle.cancel()
    _flush_handle = _loop.call_later(delay, state.save_node_db)


def _on_contacts(event):
    """The node's contact list arrived.

    Ingest from the event payload rather than mc.contacts: the library's own handler
    that fills mc.contacts is a coroutine and may not have run yet. Waiting on
    mc.contacts straight after ensure_contacts() is what used to leave node_db empty -
    the list landed a moment after the one-shot ingest had already read it as empty,
    and with every contact already in the node's flash no NEW_CONTACT followed to
    cover for it.
    """
    p = event.payload if isinstance(getattr(event, 'payload', None), dict) else {}
    _ingest_contacts(list(p.values()))


# ---- channels ----------------------------------------------------------------

def _secret_hex(v):
    if isinstance(v, (bytes, bytearray)):
        return v.hex()
    return str(v or '').strip().lower()


async def _channel_info(idx=0):
    """One entry of the node's real channel table.

    A channel whose secret is all zeros is not configured, and the firmware cannot
    decrypt - so cannot deliver - group messages on it. The bridge used to report a
    public channel 0 unconditionally, which made an unconfigured node look like an
    empty chat rather than a node with no channel.
    """
    if mc is None:
        raise RuntimeError('not connected to a node')
    ev = await mc.commands.get_channel(int(idx))
    p = getattr(ev, 'payload', None) or {}
    if 'channel_secret' not in p:
        # An ERROR reply carries a code and often a string for it; without them the
        # reason for the refusal is lost and 'EventType.ERROR' is all anyone sees.
        detail = p.get('code_string') or p.get('reason') or p.get('error_code')
        raise RuntimeError(f"node did not return channel {idx} "
                           f"({getattr(ev, 'type', 'no reply')}"
                           + (f": {detail}" if detail is not None else '') + ")")
    secret = _secret_hex(p.get('channel_secret'))
    public = secret == PUBLIC_CHANNEL_SECRET
    configured = bool(secret.strip('0'))
    name = (p.get('channel_name') or '').strip()
    return {'index': int(idx),
            'name': name or ('public' if public else ''),
            'hash': p.get('channel_hash'),
            'role': 'PRIMARY' if int(idx) == 0 else 'SECONDARY',
            'psk_type': 'public' if public else ('custom' if configured else 'unset'),
            'configured': configured}


def channel_info(idx=0):
    """Sync wrapper for Flask threads. Never call this from the asyncio loop itself -
    _run would wait on the loop it is running in."""
    return _run(_channel_info(idx))


def _err(e):
    """str() of a TimeoutError is empty, which makes for a report that says nothing."""
    return str(e) or e.__class__.__name__


async def _set_channel(idx, name, secret_hex, force=False):
    """Write a channel to the node, then read it back to prove it landed.

    Two things this refuses rather than does:

    - A name starting with '#'. The library replaces the supplied secret with
      sha256(name) for those, which is how MeshCore's public #hashtag channels work -
      so a private key passed with such a name is silently dropped and the channel
      becomes readable by anyone who can guess the name.
    - Overwriting a slot that already holds a channel, unless force is set. The node's
      channel table is the only copy of those keys.
    """
    if mc is None:
        raise RuntimeError('not connected to a node')
    idx = int(idx)
    name = (name or '').strip()
    if not name:
        raise ValueError('channel needs a name')
    if name.startswith('#'):
        raise ValueError("a name starting with '#' makes the node derive its key from "
                         "the name and discard the one given - use a name without it")
    try:
        key = bytes.fromhex((secret_hex or '').strip())
    except ValueError:
        raise ValueError('key must be hexadecimal')
    if len(key) != 16:
        raise ValueError('key must be 32 hex characters (16 bytes)')
    if not any(key):
        raise ValueError('key must not be all zeros')

    current = await _channel_info(idx)
    if current.get('configured') and not force:
        raise ValueError(f"channel {idx} already holds "
                         f"'{current.get('name') or 'an unnamed channel'}' - "
                         f"pass force to overwrite it")

    ev = await mc.commands.set_channel(idx, name, key)
    if getattr(ev, 'type', None) == EventType.ERROR:
        p = getattr(ev, 'payload', None) or {}
        raise RuntimeError("node refused the write: "
                           f"{p.get('code_string') or p.get('error_code') or 'error'}")

    written = await _channel_info(idx)      # the ack is not proof; the table is
    expect = hashlib.sha256(key).hexdigest()[:2]
    if written.get('hash') != expect:
        raise RuntimeError(f"read-back mismatch: node reports hash {written.get('hash')}, "
                           f"expected {expect} for this key")
    print(f"[meshcore] channel {idx} set to '{name}' (hash {expect})")
    if idx == 0:
        await _refresh_channels()
    return written


def set_channel(idx, name, secret_hex, force=False):
    return _run(_set_channel(idx, name, secret_hex, force), timeout=DIAG_STEP_S * 4)


async def _node_diag(scan_channels=2):
    """Everything the node will say about itself, in one request: firmware and its
    protocol version, how many channel slots it has and what is in them, and how many
    contacts it holds. For working out why something is missing upstream of the UI -
    an empty contact list, or a channel the node will not report."""
    if mc is None:
        raise RuntimeError('not connected to a node')
    out = {'lib': MESHCORE_LIB,
           'contacts': len(getattr(mc, 'contacts', {}) or {}),
           'pending_contacts': len(getattr(mc, 'pending_contacts', {}) or {}),
           'self': dict(getattr(mc, 'self_info', {}) or {})}
    # Everything above is held locally and always answers. Everything below talks to
    # the node, where one unsupported command can cost a 20 s timeout - so each step is
    # bounded separately and reports its own failure, rather than sinking the report.
    try:
        ev = await asyncio.wait_for(mc.commands.send_device_query(), DIAG_STEP_S)
        out['device'] = dict(getattr(ev, 'payload', None) or {})
    except Exception as e:
        out['device'] = {'error': _err(e)}
    slots = out['device'].get('max_channels')
    try:
        slots = int(slots)
    except (TypeError, ValueError):
        slots = 1                      # firmware too old to say: at least ask for ch 0
    out['channels'] = []
    for i in range(min(max(slots, 1), max(scan_channels, 1))):
        try:
            out['channels'].append(await asyncio.wait_for(_channel_info(i), DIAG_STEP_S))
        except Exception as e:
            out['channels'].append({'index': i, 'error': _err(e)})
    return out


def node_diag(scan_channels=2):
    return _run(_node_diag(scan_channels), timeout=DIAG_STEP_S * (scan_channels + 2))


async def _channel_list():
    """Every channel the node actually holds, plus slot 0 whether or not it is set.

    The Messages tab builds its threads from this. Listing only channel 0 - what this
    did until Dec 2026 - meant a channel the node holds appeared as an unnamed
    '[n] channel' and only once a message happened to arrive on it.
    """
    out = []
    for i in range(max(CHANNEL_SCAN, 1)):
        ch = await _channel_info(i)      # a slot the node won't report ends the scan
        if ch['configured'] or i == 0:
            out.append(ch)
    return out


def channel_list():
    return _run(_channel_list(), timeout=DIAG_STEP_S * 4)


async def _refresh_channels():
    global last_channels, _channel_tries
    _channel_tries += 1
    try:
        last_channels = await _channel_list()
    except Exception as e:
        giving_up = _channel_tries >= CHANNEL_MAX_TRIES
        print(f"[meshcore] channel 0: {e}"
              + (" - not asking again on this connection" if giving_up else ""))
        last_channels = [{'index': 0, 'name': '', 'hash': None, 'role': 'PRIMARY',
                          'psk_type': 'unknown', 'configured': None, 'error': str(e)}]
    socketio.emit('channels', last_channels, namespace='/')
    ch = last_channels[0]
    if ch.get('configured') is False:
        print("[meshcore] channel 0 has no secret: this node cannot receive or send "
              "public-channel messages until the channel is added to it.")
    return last_channels


# ---- async loop --------------------------------------------------------------

async def _housekeeping_loop():
    """Re-fetch the contact list when it is empty or the node has marked it dirty, and
    re-ask for the channel table if the node did not answer last time. Both are no-ops
    once they have succeeded and nothing has changed."""
    while True:
        await asyncio.sleep(HOUSEKEEP_S)
        if mc is None or not state.serial_connected:
            continue
        try:
            await _refresh_contacts()
        except Exception as e:
            print(f"[meshcore] contact refresh: {e}")
        if ((not last_channels or last_channels[0].get('configured') is None)
                and _channel_tries < CHANNEL_MAX_TRIES):
            await _refresh_channels()


def _serial_kwargs():
    """Options for create_serial, filtered to what the installed library accepts.

    Older meshcore releases have no dtr/rts parameters and reject the call outright
    rather than ignoring them, which takes the bridge down in a reconnect loop. Never
    pass an option without checking the signature first.
    """
    kw = {'auto_reconnect': True, 'max_reconnect_attempts': 10}
    try:
        params = inspect.signature(MeshCore.create_serial).parameters
    except (TypeError, ValueError):
        params = {}
    for name, value in (('dtr', SERIAL_DTR), ('rts', SERIAL_RTS)):
        if value is None:
            continue
        if name in params:
            kw[name] = value
        else:
            print(f"[meshcore] meshcore lib {MESHCORE_LIB} has no '{name}' option - "
                  f"ignoring SERIAL_{name.upper()}")
    return kw


async def _drain_messages(_event=None):
    """Collect everything the node has queued for us.

    The node decrypts an incoming message, holds it, and raises MESSAGES_WAITING; the
    client must then ask for each one. The library's start_auto_message_fetching() does
    that, but it is not in every release and the versions without it fail silently -
    MESSAGES_WAITING arrives, nothing collects anything, and the Messages tab stays
    empty while traffic the node has already decrypted goes unread. Draining here
    depends on nothing but get_msg.

    Each reply is dispatched as a normal event, so _on_chan / _on_dm file it as usual.
    """
    global _draining, _drain_again
    if mc is None:
        return
    if _draining:
        _drain_again = True            # landed mid-drain: go round once more after
        return
    _draining = True
    got = 0
    try:
        while True:
            _drain_again = False
            for _ in range(MSG_DRAIN_MAX):
                ev = await mc.commands.get_msg()
                etype = getattr(ev, 'type', None)
                if etype not in (EventType.CONTACT_MSG_RECV, EventType.CHANNEL_MSG_RECV):
                    if got == 0:
                        print(f"[meshcore] drain: nothing collected ({etype})")
                    break              # NO_MORE_MSGS, an error, or no reply
                got += 1
            if not _drain_again:
                break
    except Exception as e:
        print(f"[meshcore] message drain failed after {got}: {_err(e)}")
    finally:
        if got:
            print(f"[meshcore] drain: collected {got} message(s)")
        _draining = False


async def _refresh_contacts():
    """ensure_contacts(follow=...) is newer than some installed versions."""
    try:
        await mc.ensure_contacts(follow=True)
    except TypeError:
        await mc.ensure_contacts()


async def _connect_once():
    """One connection attempt. Raises with a human-readable reason on failure."""
    global mc, _channel_tries
    if not os.path.exists(SERIAL_PORT):
        raise RuntimeError(f"serial port {SERIAL_PORT} not present (node unplugged or re-enumerated? "
                           "check `ls -l /dev/serial/by-id/` and SERIAL_PORT in config.py)")
    print(f"[meshcore] connecting serial {SERIAL_PORT} (meshcore lib {MESHCORE_LIB}) ...")
    # NB: create_serial() returns None (it does not raise) when the node doesn't answer.
    new = await MeshCore.create_serial(SERIAL_PORT, BAUD_RATE, **_serial_kwargs())
    if new is None:
        raise RuntimeError(f"no response from the node on {SERIAL_PORT} - port busy (another "
                           "process using it?) or not flashed as a SERIAL companion")
    mc = new
    iface_ref[0] = mc
    # NB: deliberately NOT mc.auto_update_contacts = True. That re-fetches the whole
    # contact list on every advert, and on one serial link those fetches collide with
    # each other and with ordinary commands - it left the node with no contacts at all
    # and made get_channel answer ERROR. The CONTACTS subscription below plus the
    # dirty-only refresh in _housekeeping_loop cover the same ground without the storm.

    if MESHCORE_DEBUG:
        mc.subscribe(None, _on_any)
    mc.subscribe(EventType.CONTACT_MSG_RECV, _on_dm)
    mc.subscribe(EventType.CHANNEL_MSG_RECV, _on_chan)
    mc.subscribe(EventType.ADVERTISEMENT, _on_advert)
    mc.subscribe(EventType.NEW_CONTACT, _on_contact)
    mc.subscribe(EventType.NEXT_CONTACT, _on_next_contact)
    mc.subscribe(EventType.CONTACTS, _on_contacts)
    mc.subscribe(EventType.TELEMETRY_RESPONSE, _on_telemetry)
    mc.subscribe(EventType.BATTERY, _on_battery)
    mc.subscribe(EventType.DISCONNECTED, _on_disconnect)
    mc.subscribe(EventType.CONNECTED, _on_connected)
    mc.subscribe(EventType.MESSAGES_WAITING, _drain_messages)

    try:
        await mc.ensure_contacts()      # -> CONTACTS -> _on_contacts fills node_db
    except Exception as e:
        print(f"[meshcore] ensure_contacts: {e}")
    _ingest_contacts()                  # whatever is already in hand
    _channel_tries = 0
    # The UI's channel list comes from the node, not from an assumption.
    await _refresh_channels()
    _set_connected(True)
    await _drain_messages()             # anything queued while we were away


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
    _loop.create_task(_housekeeping_loop())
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
