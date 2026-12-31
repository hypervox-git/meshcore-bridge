import json
import time

import pytest

from bridge import mqtt_bridge, state, track

T0 = int(time.mktime((2026, 6, 1, 12, 0, 0, 0, 0, -1)))


@pytest.fixture
def sent(monkeypatch):
    out = {}
    monkeypatch.setattr(mqtt_bridge.mqttc, 'publish', lambda t, p=None, **k: out.setdefault(t, []).append((p, k)))
    monkeypatch.setattr(state, 'mqtt_connected', True)
    monkeypatch.setattr(mqtt_bridge, 'HA_DISCOVERY', True)
    for d in (state.node_db, state.pos_history, track._last):
        d.clear()
    state.node_db['!bbbbbbbb'] = {'name': 'Rover', 'beacon': True}
    yield out
    for d in (state.node_db, state.pos_history, track._last):
        d.clear()


def test_thin_keeps_movement_and_the_ends_of_a_stop():
    parked = [[T0 + i * 180, 51.5 + i % 2 * 1e-5, -0.12] for i in range(10)]
    moving = [[T0 + 1800 + i * 60, 51.51 + i * 0.01, -0.12] for i in range(4)]
    assert track.thin(parked + moving) == [parked[0], parked[-1]] + moving


def test_thin_keeps_each_day_of_a_long_stop():
    days = [[T0 + d * 86400 + h * 60, 51.5, -0.12] for d in range(3) for h in range(5)]
    assert [f[0] for f in track.thin(days)] == [T0 + d * 86400 + h * 60 for d in range(3) for h in (0, 4)]


def test_thin_is_capped_and_handles_nothing():
    far = [[T0 + i, 10 + i * 0.01, 0] for i in range(1000)]
    assert track.thin(far) == far[-track.MAX_POINTS:]
    assert track.thin([]) == []
    assert len(json.dumps(track.thin([[T0 + i, 10.123456 + i * .01, -100.123456] for i in range(1000)]),
                          separators=(',', ':'))) < 16000


def test_parked_node_is_not_republished_every_beacon(sent):
    state.pos_history['!bbbbbbbb'] = h = [[T0, 51.5, -0.12]]
    assert track.publish('!bbbbbbbb')
    h.append([T0 + 180, 51.50001, -0.12])
    assert not track.publish('!bbbbbbbb')
    h.append([T0 + 360, 51.51, -0.12])
    assert track.publish('!bbbbbbbb')
    h.append([T0 + 360 + track.IDLE_S, 51.51, -0.12])
    assert track.publish('!bbbbbbbb')


def test_payload_is_retained_and_only_beacon_nodes_are_published(sent):
    state.node_db['!cccccccc'] = {'name': 'Fixed'}
    state.pos_history.update({'!bbbbbbbb': [[T0, 51.5, -0.12]], '!cccccccc': [[T0, 51.0, -0.1]]})
    track.publish_all()
    payload, kw = sent['meshcore/nodes/bbbbbbbb/track'][0]
    assert json.loads(payload) == {'updated': T0, 'node': 'Rover', 'track': [[T0, 51.5, -0.12]]}
    assert kw['retain'] is True
    assert not any('cccccccc' in t for t in sent)
