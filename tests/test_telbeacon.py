import base64
import struct
import time
from types import SimpleNamespace

import pytest

from bridge import history, meshcore_io, mqtt_bridge, state, telbeacon


def beacon(lat, lon):
    raw = struct.pack('>ii', round(lat * 1e7), round(lon * 1e7)) + b'\x01\x02\x03'
    return '#TEL:' + base64.b64encode(raw).decode().rstrip('=')


@pytest.fixture
def rig(tmp_path, monkeypatch):
    sent = []
    monkeypatch.setattr(history, 'POS_HIST_FILE', str(tmp_path / 'hist.json'))
    monkeypatch.setattr(mqtt_bridge.mqttc, 'publish', lambda t, p=None, **k: sent.append((t, p)))
    monkeypatch.setattr(state, 'mqtt_connected', True)
    monkeypatch.setattr(mqtt_bridge, 'HA_DISCOVERY', True)
    for d in (state.node_db, state.pos_history, state.mqtt_state, meshcore_io._beacon_ts):
        d.clear()
    state.message_log.clear()
    state.node_db.update({'!aaaaaaaa': {'name': 'Rover', 'lastSeen': 100},
                          '!bbbbbbbb': {'name': 'Rover', 'lastSeen': 200}})
    yield sent
    for d in (state.node_db, state.pos_history, state.mqtt_state, meshcore_io._beacon_ts):
        d.clear()
    state.message_log.clear()


def say(text, ts, ch=1):
    meshcore_io._on_chan(SimpleNamespace(payload={'channel_idx': ch, 'text': text, 'sender_timestamp': ts}))


def test_decode():
    assert telbeacon.decode(beacon(51.5, -0.12)) == (51.5, -0.12)
    assert telbeacon.decode(beacon(-33.9, 151.2)) == (-33.9, 151.2)


@pytest.mark.parametrize('text', [None, '', 'hello', '#TEL:', '#TEL:short', '#TEL:!!!!!!!!!!!!!!!',
                                  beacon(0, 0), beacon(95, 0), beacon(0, 200), beacon(1, 1) + ' hi'])
def test_decode_rejects(text):
    assert telbeacon.decode(text) is None


def test_beacon_is_filed_under_the_latest_node_with_that_name(rig):
    now = int(time.time())
    say('Rover: ' + beacon(51.5, -0.12), now - 60)
    assert state.pos_history == {'!bbbbbbbb': [[now - 60, 51.5, -0.12]]}
    assert (state.node_db['!bbbbbbbb']['lat'], state.node_db['!bbbbbbbb']['lon']) == (51.5, -0.12)
    assert ('meshcore/nodes/bbbbbbbb/latitude', '51.5') in rig
    assert ('meshcore/nodes/bbbbbbbb/tracker_state', 'None') in rig
    assert state.message_log[-1]['text'].startswith('#TEL:')          # still shown in chat


def test_repeats_and_older_beacons_are_ignored(rig):
    now = int(time.time())
    say('Rover: ' + beacon(51.5, -0.12), now - 60)
    say('Rover: ' + beacon(51.6, -0.12), now - 60)
    say('Rover: ' + beacon(51.7, -0.12), now - 90)
    assert len(state.pos_history['!bbbbbbbb']) == 1
    say('Rover: ' + beacon(51.8, -0.12), now - 30)
    assert len(state.pos_history['!bbbbbbbb']) == 2


def test_public_channel_unknown_sender_and_chat_are_ignored(rig):
    now = int(time.time())
    say('Rover: ' + beacon(51.5, -0.12), now, ch=0)
    say('Stranger: ' + beacon(51.5, -0.12), now)
    say('Rover: on my way', now)
    assert state.pos_history == {}


def test_advert_positions_still_publish_home(rig):
    mqtt_bridge.publish_position('!cccccccc', 51.5, -0.12)
    assert ('meshcore/nodes/cccccccc/tracker_state', 'home') in rig


def test_contact_refresh_does_not_revive_an_old_identity(rig):
    """The node still holds the old identity as a contact, so every reconnect re-reads it
    and stamps its lastSeen; the current one is known only from its advert."""
    now = int(time.time())
    state.node_db['!bbbbbbbb']['lastSeen'] = now - 5000
    meshcore_io._on_next_contact(SimpleNamespace(payload={
        'public_key': 'aaaaaaaa' * 8, 'adv_name': 'Rover', 'type': 1, 'last_advert': now - 90000}))
    assert state.node_db['!aaaaaaaa']['lastSeen'] >= now
    say('Rover: ' + beacon(51.5, -0.12), now)
    assert list(state.pos_history) == ['!bbbbbbbb']


def test_a_new_advert_moves_beacons_to_that_identity(rig):
    now = int(time.time())
    meshcore_io._on_contact(SimpleNamespace(payload={
        'public_key': 'cccccccc' * 8, 'adv_name': 'Rover', 'type': 1, 'last_advert': now - 10}))
    say('Rover: ' + beacon(51.5, -0.12), now)
    assert list(state.pos_history) == ['!cccccccc']
