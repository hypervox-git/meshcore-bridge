# Regression tests for the Dec-2026 ingest bugs: the node held a full contact list and
# was hearing the mesh, yet node_db, the map and the message log were all empty.
#
# Every payload below is shaped exactly as the meshcore library builds it (see its
# reader.py), which is the point: the handlers were written against guessed field names
# and nothing caught the difference.
import asyncio
import hashlib

import pytest

from bridge import meshcore_io as io
from bridge import mqtt_bridge, state


class Ev:
    def __init__(self, payload, etype='event'):
        self.type, self.payload = etype, payload


class FakeCommands:
    def __init__(self, channel=None, fail=None, device=None, channels=None, queue=None):
        self._channel, self._fail = channel, fail
        self._device = device
        self._channels = channels          # per-slot payloads, for the diagnostics scan
        self._queue = list(queue or [])    # messages the node is holding for us
        self.asked = []

    async def get_channel(self, idx):
        self.asked.append(idx)
        if self._fail:
            raise RuntimeError(self._fail)
        raw = self._channels[idx] if self._channels is not None else (self._channel or {})
        p = dict(raw, channel_idx=idx)
        # the library's reader derives this from the stored secret; mirror it
        p.setdefault('channel_hash',
                     hashlib.sha256(p.get('channel_secret') or b'').hexdigest()[:2])
        return Ev(p, 'channel_info')

    async def send_device_query(self):
        return Ev(dict(self._device or {}), 'device_info')

    async def set_channel(self, idx, name, secret=None):
        self.written = (idx, name, secret)
        if self._channels is not None:          # make the read-back reflect the write
            self._channels[idx] = {'channel_name': name, 'channel_secret': secret}
        return Ev({}, io.EventType.OK)

    async def get_msg(self):
        self.msg_calls = getattr(self, 'msg_calls', 0) + 1
        if self._queue:
            return self._queue.pop(0)
        return Ev({}, io.EventType.NO_MORE_MSGS)


class FakeMC:
    """Stands in for a connected node: a contact list and a channel table."""

    def __init__(self, contacts=None, channel=None, fail=None, device=None,
                 channels=None, pending=None, self_info=None, queue=None):
        self.contacts = contacts or {}
        self.pending_contacts = pending or {}
        self.self_info = self_info or {}
        self.commands = FakeCommands(channel, fail, device, channels, queue)
        self.auto_update_contacts = False
        self.refreshed = 0
        self.subscribed = []

    def subscribe(self, etype, cb, attribute_filters=None):
        self.subscribed.append(etype)
        return object()

    async def start_auto_message_fetching(self):
        return None

    def get_contact_by_key_prefix(self, prefix):
        for key, c in self.contacts.items():
            if key.lower().startswith(prefix.lower()) or prefix.lower().startswith(key.lower()):
                return c
        return None

    async def ensure_contacts(self, follow=False):
        self.refreshed += 1
        return True


OAK = {'public_key': '57dc03b6' + 'ab' * 28, 'adv_name': 'OAK RPTR', 'type': 'repeater',
       'adv_lat': 51.481449, 'adv_lon': -2.600109}
NOX = {'public_key': 'c6e2f790' + 'cd' * 28, 'adv_name': 'Nox Solar Repeater',
       'type': 'repeater', 'adv_lat': 0, 'adv_lon': 0}          # no position stored

PUBLIC_SECRET = bytes.fromhex(io.PUBLIC_CHANNEL_SECRET)


@pytest.fixture
def quiet(monkeypatch):
    """Capture Socket.IO emits; keep MQTT out of it."""
    emitted = []
    monkeypatch.setattr(io.socketio, 'emit', lambda ev, data=None, **k: emitted.append((ev, data)))
    for name in ('publish_packet', 'publish_position'):
        monkeypatch.setattr(mqtt_bridge, name, lambda *a, **k: None)
    monkeypatch.setattr(mqtt_bridge, 'publish_ha_state', lambda *a, **k: None)
    monkeypatch.setattr(io, 'record_position_history', lambda *a, **k: None)
    state.node_db.clear()
    state.message_log.clear()
    yield emitted
    state.node_db.clear()


# ---- adverts -----------------------------------------------------------------

def test_advert_records_the_node_from_its_contact(quiet, monkeypatch):
    """The ADVERTISEMENT push carries the public key ALONE. Name and position have to
    come from the contact entry; reading them off the payload recorded nothing."""
    monkeypatch.setattr(io, 'mc', FakeMC({OAK['public_key']: OAK}))
    io._on_advert(Ev({'public_key': OAK['public_key']}, 'advertisement'))

    entry = state.node_db.get('!57dc03b6')
    assert entry, 'the advert left no node in the database'
    assert entry['name'] == 'OAK RPTR'
    assert (entry['lat'], entry['lon']) == (51.481449, -2.600109)
    assert entry['hw'] == 'repeater'
    assert any(e == 'packet' and d['decoded']['portnum'] == 'POSITION_APP'
               for e, d in quiet), 'no position packet reached the map'


def test_advert_without_a_known_contact_still_records_the_node(quiet, monkeypatch):
    monkeypatch.setattr(io, 'mc', FakeMC({}))
    io._on_advert(Ev({'public_key': 'deadbeef' + '00' * 28}, 'advertisement'))
    assert '!deadbeef' in state.node_db      # nameless, but present and timestamped


def test_zero_coordinates_are_not_a_position(quiet, monkeypatch):
    monkeypatch.setattr(io, 'mc', FakeMC({NOX['public_key']: NOX}))
    io._on_advert(Ev({'public_key': NOX['public_key']}, 'advertisement'))
    entry = state.node_db['!c6e2f790']
    assert entry['name'] == 'Nox Solar Repeater'
    assert 'lat' not in entry and 'lon' not in entry
    assert not any(e == 'packet' for e, _ in quiet)   # nothing to put on the map


# ---- contact list ------------------------------------------------------------

def test_contacts_event_fills_node_db_from_its_payload(quiet, monkeypatch):
    """The list has to be read from the event, not from mc.contacts: the library's own
    handler that fills mc.contacts is a coroutine and may not have run yet. That race
    is what left node_db empty while the node held 20 contacts."""
    monkeypatch.setattr(io, 'mc', FakeMC({}))        # mc.contacts still empty
    io._on_contacts(Ev({OAK['public_key']: OAK, NOX['public_key']: NOX}, 'contacts'))
    assert set(state.node_db) == {'!57dc03b6', '!c6e2f790'}
    assert state.node_db['!57dc03b6']['name'] == 'OAK RPTR'


def test_contact_ingest_writes_the_file_once(quiet, monkeypatch):
    """A whole contact list is one file write, not one per node - this runs on every
    refresh and the node DB lives on the Pi's SD card."""
    saves = []
    monkeypatch.setattr(state, 'save_json', lambda p, d: saves.append(p))
    monkeypatch.setattr(io, 'mc', FakeMC({}))
    io._on_contacts(Ev({OAK['public_key']: OAK, NOX['public_key']: NOX}, 'contacts'))
    assert len(state.node_db) == 2 and len(saves) == 1


def test_next_contact_lands_without_waiting_for_the_terminator(quiet, monkeypatch):
    """The contact list is a stream of NEXT_CONTACT frames closed by a CONTACT_END, and
    only CONTACT_END makes the library raise CONTACTS and fill mc.contacts. The node
    here never sends it, so waiting for CONTACTS left every node a bare public key."""
    saves = []
    monkeypatch.setattr(state, 'save_json', lambda p, d: saves.append(p))
    monkeypatch.setattr(io, 'mc', FakeMC({}))
    monkeypatch.setattr(io, '_loop', None)          # no loop: save immediately
    io._on_next_contact(Ev(OAK, 'next_contact'))
    io._on_next_contact(Ev(NOX, 'next_contact'))

    assert state.node_db['!57dc03b6']['name'] == 'OAK RPTR'
    assert state.node_db['!57dc03b6']['lat'] == 51.481449
    assert state.node_db['!c6e2f790']['name'] == 'Nox Solar Repeater'
    assert len(saves) == 2


def test_contact_burst_is_coalesced_into_one_save(quiet, monkeypatch):
    """A contact list is tens of frames back to back; the node DB is on an SD card."""
    saves, timers = [], []
    monkeypatch.setattr(state, 'save_json', lambda p, d: saves.append(p))
    monkeypatch.setattr(io, 'mc', FakeMC({}))

    class Loop:
        def call_later(self, delay, fn):
            timers.append(fn)
            handle = type('H', (), {'cancel': lambda s: timers.remove(fn)})()
            return handle

    monkeypatch.setattr(io, '_loop', Loop())
    monkeypatch.setattr(io, '_flush_handle', None)
    for _ in range(10):
        io._on_next_contact(Ev(OAK, 'next_contact'))
    assert saves == []                  # nothing written during the burst
    assert len(timers) == 1             # one pending flush, not ten
    timers[0]()
    assert len(saves) == 1


def test_new_contact_keeps_its_position(quiet, monkeypatch):
    monkeypatch.setattr(io, 'mc', FakeMC({}))
    io._on_contact(Ev(OAK, 'new_contact'))
    assert state.node_db['!57dc03b6']['lat'] == 51.481449


def test_housekeeping_only_asks_while_connected(monkeypatch):
    fake = FakeMC({}, channel={'channel_name': 'public', 'channel_secret': PUBLIC_SECRET,
                               'channel_hash': '8b'})
    monkeypatch.setattr(io, 'mc', fake)
    monkeypatch.setattr(io, 'HOUSEKEEP_S', 0)
    monkeypatch.setattr(io, 'CHANNEL_SCAN', 1)
    monkeypatch.setattr(io, 'last_channels', [{'index': 0, 'configured': True}])
    monkeypatch.setattr(io.socketio, 'emit', lambda *a, **k: None)

    async def run_one_cycle():
        task = asyncio.ensure_future(io._housekeeping_loop())
        for _ in range(4):
            await asyncio.sleep(0)
        task.cancel()

    state.serial_connected = False
    asyncio.run(run_one_cycle())
    assert fake.refreshed == 0

    state.serial_connected = True
    asyncio.run(run_one_cycle())
    assert fake.refreshed >= 1
    assert fake.commands.asked == []       # channel already known: not re-asked
    state.serial_connected = False


def test_housekeeping_retries_an_unanswered_channel(monkeypatch):
    fake = FakeMC({}, channel={'channel_name': 'public', 'channel_secret': PUBLIC_SECRET,
                               'channel_hash': '8b'})
    monkeypatch.setattr(io, 'mc', fake)
    monkeypatch.setattr(io, 'HOUSEKEEP_S', 0)
    monkeypatch.setattr(io, 'CHANNEL_SCAN', 1)
    monkeypatch.setattr(io, 'last_channels', [{'index': 0, 'configured': None}])
    monkeypatch.setattr(io.socketio, 'emit', lambda *a, **k: None)
    state.serial_connected = True

    async def run_one_cycle():
        task = asyncio.ensure_future(io._housekeeping_loop())
        for _ in range(6):
            await asyncio.sleep(0)
        task.cancel()

    asyncio.run(run_one_cycle())
    state.serial_connected = False
    assert fake.commands.asked == [0]      # asked again after the node stayed silent
    assert io.last_channels[0]['configured'] is True


def test_connect_subscribes_reads_channels_and_leaves_auto_updates_off(quiet, monkeypatch):
    """mc.auto_update_contacts re-fetches the whole contact list on every advert. On one
    serial link those fetches collide with each other and with ordinary commands: the
    node ended up with no contacts at all and get_channel answered ERROR. Connect must
    subscribe to CONTACTS and read the channel table without turning that on."""
    fake = FakeMC({OAK['public_key']: OAK},
                  channel={'channel_name': 'public', 'channel_secret': PUBLIC_SECRET,
                           'channel_hash': '8b'})
    monkeypatch.setattr(io.os.path, 'exists', lambda p: True)
    monkeypatch.setattr(io, 'CHANNEL_SCAN', 1)

    async def fake_create(*a, **k):
        return fake

    monkeypatch.setattr(io.MeshCore, 'create_serial', fake_create)
    asyncio.run(io._connect_once())

    assert fake.auto_update_contacts is False
    assert io.EventType.CONTACTS in fake.subscribed
    assert io.EventType.CHANNEL_MSG_RECV in fake.subscribed
    assert fake.commands.asked == [0]                  # the node's own channel table
    assert io.last_channels[0]['configured'] is True
    assert state.node_db['!57dc03b6']['name'] == 'OAK RPTR'   # contacts in hand at connect
    assert state.serial_connected is True
    state.serial_connected = False


# ---- channels ----------------------------------------------------------------

def test_channel_list_returns_every_configured_slot(monkeypatch):
    """A channel the node holds has to reach the UI's channel list, or its thread shows
    up unnamed and only when a message happens to arrive on it."""
    slots = [{'channel_name': 'Public', 'channel_secret': PUBLIC_SECRET},
             {'channel_name': 'Ironhorse', 'channel_secret': bytes.fromhex(KEY)},
             dict(EMPTY_SLOT), dict(EMPTY_SLOT)]
    monkeypatch.setattr(io, 'mc', FakeMC({}, channels=slots))
    monkeypatch.setattr(io, 'CHANNEL_SCAN', 4)
    chans = asyncio.run(io._channel_list())

    assert [c['index'] for c in chans] == [0, 1]        # empty slots left out
    assert [c['name'] for c in chans] == ['Public', 'Ironhorse']
    assert chans[1]['hash'] == '57' and chans[1]['psk_type'] == 'custom'


def test_channel_list_keeps_slot_0_even_when_unset(monkeypatch):
    monkeypatch.setattr(io, 'mc', FakeMC({}, channels=[dict(EMPTY_SLOT) for _ in range(4)]))
    monkeypatch.setattr(io, 'CHANNEL_SCAN', 4)
    chans = asyncio.run(io._channel_list())
    assert [c['index'] for c in chans] == [0] and chans[0]['configured'] is False


def test_public_channel_is_reported_as_configured(monkeypatch):
    monkeypatch.setattr(io, 'mc', FakeMC(channel={'channel_name': 'public',
                                                  'channel_secret': PUBLIC_SECRET,
                                                  'channel_hash': '8b'}))
    ch = asyncio.run(io._channel_info(0))
    assert ch == {'index': 0, 'name': 'public', 'hash': '8b', 'role': 'PRIMARY',
                  'psk_type': 'public', 'configured': True}


def test_empty_secret_means_the_node_has_no_such_channel(monkeypatch):
    """A node reflashed to companion firmware can come up with channel 0 unset. The
    bridge used to claim a public channel 0 regardless, so the Messages tab showed an
    empty public thread and no reason for it."""
    monkeypatch.setattr(io, 'mc', FakeMC(channel={'channel_name': '',
                                                  'channel_secret': b'\x00' * 16,
                                                  'channel_hash': '00'}))
    ch = asyncio.run(io._channel_info(0))
    assert ch['configured'] is False
    assert ch['psk_type'] == 'unset'


def test_custom_channel_secret_is_configured_but_not_public(monkeypatch):
    monkeypatch.setattr(io, 'mc', FakeMC(channel={'channel_name': 'graham_main',
                                                  'channel_secret': b'\x11' * 16,
                                                  'channel_hash': '4f'}))
    ch = asyncio.run(io._channel_info(0))
    assert (ch['name'], ch['psk_type'], ch['configured']) == ('graham_main', 'custom', True)


def test_no_node_or_no_reply_raises(monkeypatch):
    monkeypatch.setattr(io, 'mc', None)
    with pytest.raises(RuntimeError, match='not connected'):
        asyncio.run(io._channel_info(0))
    monkeypatch.setattr(io, 'mc', FakeMC(channel={}))        # reply without a secret
    with pytest.raises(RuntimeError, match='did not return channel'):
        asyncio.run(io._channel_info(0))


def test_refresh_channels_emits_and_caches(monkeypatch):
    emitted = []
    monkeypatch.setattr(io.socketio, 'emit', lambda ev, data=None, **k: emitted.append((ev, data)))
    monkeypatch.setattr(io, 'mc', FakeMC(channel={'channel_name': 'public',
                                                  'channel_secret': PUBLIC_SECRET,
                                                  'channel_hash': '8b'}))
    asyncio.run(io._refresh_channels())
    assert emitted[0][0] == 'channels'
    assert io.last_channels[0]['configured'] is True


def test_refresh_channels_survives_a_silent_node(monkeypatch):
    monkeypatch.setattr(io.socketio, 'emit', lambda *a, **k: None)
    monkeypatch.setattr(io, 'mc', FakeMC(fail='timeout'))
    chans = asyncio.run(io._refresh_channels())
    assert chans[0]['configured'] is None and 'timeout' in chans[0]['error']


def test_error_reply_keeps_the_nodes_reason(monkeypatch):
    """'EventType.ERROR' alone says nothing. The reply carries a code, often with a
    string for it - that is the part worth reporting."""
    monkeypatch.setattr(io, 'mc', FakeMC(channel={'error_code': 2,
                                                  'code_string': 'unsupported command'}))
    with pytest.raises(RuntimeError, match='unsupported command'):
        asyncio.run(io._channel_info(0))


# ---- collecting queued messages ----------------------------------------------

def test_drain_pulls_every_queued_message(quiet, monkeypatch):
    """The node decrypts a message, holds it, and raises MESSAGES_WAITING - the client
    has to ask for each one. Relying on the library's auto-fetch failed silently on a
    version that doesn't have it: the signal arrived and nothing collected anything."""
    fake = FakeMC({}, queue=[Ev({'channel_idx': 0, 'text': 'Oak: one',
                                 'sender_timestamp': 1796568000},
                                io.EventType.CHANNEL_MSG_RECV),
                             Ev({'channel_idx': 0, 'text': 'Oak: two',
                                 'sender_timestamp': 1796568001},
                                io.EventType.CHANNEL_MSG_RECV)])

    # the real library dispatches each reply as an event; mirror that
    async def get_msg():
        ev = await FakeCommands.get_msg(fake.commands)
        if ev.type == io.EventType.CHANNEL_MSG_RECV:
            io._on_chan(ev)
        return ev

    fake.commands.get_msg = get_msg
    monkeypatch.setattr(io, 'mc', fake)
    asyncio.run(io._drain_messages())

    assert [m['text'] for m in state.message_log] == ['one', 'two']
    assert fake.commands.msg_calls == 3          # two messages, then NO_MORE_MSGS


def test_drain_stops_at_the_cap(quiet, monkeypatch):
    """A node that never says NO_MORE_MSGS must not spin forever."""
    endless = Ev({'channel_idx': 0, 'text': 'x: y', 'sender_timestamp': 1},
                 io.EventType.CHANNEL_MSG_RECV)

    class Endless(FakeCommands):
        async def get_msg(self):
            self.msg_calls = getattr(self, 'msg_calls', 0) + 1
            return endless

    fake = FakeMC({})
    fake.commands = Endless()
    monkeypatch.setattr(io, 'mc', fake)
    monkeypatch.setattr(io, 'MSG_DRAIN_MAX', 5)
    asyncio.run(io._drain_messages())
    assert fake.commands.msg_calls == 5


def test_drain_survives_a_refusing_node(quiet, monkeypatch):
    class Angry(FakeCommands):
        async def get_msg(self):
            raise RuntimeError('timeout')

    fake = FakeMC({})
    fake.commands = Angry()
    monkeypatch.setattr(io, 'mc', fake)
    asyncio.run(io._drain_messages())            # logged, not raised
    assert io._draining is False                 # and the guard is released


# ---- library compatibility ---------------------------------------------------

def test_serial_kwargs_drops_options_the_library_lacks(monkeypatch):
    """An older meshcore rejects dtr/rts outright rather than ignoring them, which puts
    the bridge in a reconnect loop. Check the signature before passing anything."""
    monkeypatch.setattr(io, 'SERIAL_DTR', False)
    monkeypatch.setattr(io, 'SERIAL_RTS', False)

    async def old_create(port, baud, auto_reconnect=True, max_reconnect_attempts=10):
        return None

    monkeypatch.setattr(io.MeshCore, 'create_serial', old_create)
    assert io._serial_kwargs() == {'auto_reconnect': True, 'max_reconnect_attempts': 10}

    async def new_create(port, baud, auto_reconnect=True, max_reconnect_attempts=10,
                         dtr=None, rts=None):
        return None

    monkeypatch.setattr(io.MeshCore, 'create_serial', new_create)
    assert io._serial_kwargs()['dtr'] is False and io._serial_kwargs()['rts'] is False


def test_serial_kwargs_passes_nothing_when_unset(monkeypatch):
    monkeypatch.setattr(io, 'SERIAL_DTR', None)
    monkeypatch.setattr(io, 'SERIAL_RTS', None)
    assert io._serial_kwargs() == {'auto_reconnect': True, 'max_reconnect_attempts': 10}


def test_contact_refresh_falls_back_when_follow_is_unsupported(monkeypatch):
    calls = []

    class Old(FakeMC):
        async def ensure_contacts(self, *a, **k):
            calls.append(k)
            if k:
                raise TypeError("unexpected keyword argument 'follow'")

    monkeypatch.setattr(io, 'mc', Old({}))
    asyncio.run(io._refresh_contacts())
    assert calls == [{'follow': True}, {}]


def test_channel_retry_gives_up(monkeypatch):
    """A node that refuses get_channel refuses it every time; each attempt costs a long
    timeout on the one serial link, so stop after a few."""
    monkeypatch.setattr(io.socketio, 'emit', lambda *a, **k: None)
    monkeypatch.setattr(io, 'mc', FakeMC({}, fail='no reply'))
    monkeypatch.setattr(io, '_channel_tries', 0)
    monkeypatch.setattr(io, 'HOUSEKEEP_S', 0)
    state.serial_connected = True

    async def cycles():
        task = asyncio.ensure_future(io._housekeeping_loop())
        for _ in range(40):
            await asyncio.sleep(0)
        task.cancel()

    asyncio.run(cycles())
    state.serial_connected = False
    assert io._channel_tries == io.CHANNEL_MAX_TRIES


# ---- writing a channel -------------------------------------------------------

EMPTY_SLOT = {'channel_name': '', 'channel_secret': b'\x00' * 16}
KEY = '517de43911cb9ff1b23aef00b040aadb'


def _writable(slots=None):
    return FakeMC({}, channels=slots or [dict(EMPTY_SLOT) for _ in range(4)])


def test_set_channel_writes_and_reads_back(monkeypatch):
    fake = _writable()
    monkeypatch.setattr(io, 'mc', fake)
    written = asyncio.run(io._set_channel(1, 'Ironhorse', KEY))

    assert fake.commands.written[:2] == (1, 'Ironhorse')
    assert fake.commands.written[2] == bytes.fromhex(KEY)   # our key, not a derived one
    assert written['configured'] is True and written['name'] == 'Ironhorse'
    assert written['hash'] == '57'                          # sha256(key)[0], verified


def test_hash_name_is_refused_because_the_node_would_drop_the_key(monkeypatch):
    """set_channel replaces the secret with sha256(name) when the name starts with '#'.
    Writing a private key under such a name would quietly make the channel readable by
    anyone who guesses the name."""
    monkeypatch.setattr(io, 'mc', _writable())
    with pytest.raises(ValueError, match='derive its key from the name'):
        asyncio.run(io._set_channel(1, '#Ironhorse', KEY))


def test_occupied_slot_needs_force(monkeypatch):
    slots = [dict(EMPTY_SLOT) for _ in range(4)]
    slots[1] = {'channel_name': 'somerset', 'channel_secret': b'\x11' * 16}
    fake = _writable(slots)
    monkeypatch.setattr(io, 'mc', fake)

    with pytest.raises(ValueError, match="already holds 'somerset'"):
        asyncio.run(io._set_channel(1, 'Ironhorse', KEY))
    assert not hasattr(fake.commands, 'written')            # nothing was sent

    asyncio.run(io._set_channel(1, 'Ironhorse', KEY, force=True))
    assert fake.commands.written[0] == 1


def test_bad_keys_are_refused(monkeypatch):
    monkeypatch.setattr(io, 'mc', _writable())
    for key, msg in [('00' * 16, 'all zeros'), ('abcd', '32 hex'), ('zz' * 16, 'hexadecimal')]:
        with pytest.raises(ValueError, match=msg):
            asyncio.run(io._set_channel(1, 'Ironhorse', key))
    with pytest.raises(ValueError, match='needs a name'):
        asyncio.run(io._set_channel(1, '  ', KEY))


def test_read_back_mismatch_is_not_reported_as_success(monkeypatch):
    """The node's ack is not proof the key landed - the table is."""
    fake = FakeMC({}, channels=[dict(EMPTY_SLOT) for _ in range(4)])

    async def lying_set_channel(idx, name, secret=None):
        fake.commands._channels[idx] = {'channel_name': name,
                                        'channel_secret': b'\x99' * 16}   # not ours
        return Ev({}, io.EventType.OK)

    fake.commands.set_channel = lying_set_channel
    monkeypatch.setattr(io, 'mc', fake)
    with pytest.raises(RuntimeError, match='read-back mismatch'):
        asyncio.run(io._set_channel(1, 'Ironhorse', KEY))


def test_api_post_channel(monkeypatch):
    from bridge import web  # noqa: F401 — registers the routes
    from bridge.extensions import app
    monkeypatch.setattr(io, 'mc', _writable())
    monkeypatch.setattr(io, 'set_channel',
                        lambda i, n, k, f=False: asyncio.run(io._set_channel(i, n, k, f)))
    with app.test_client() as c:
        r = c.post('/api/channels', json={'index': 1, 'name': 'Ironhorse', 'key': KEY})
        assert r.get_json()['channel']['hash'] == '57'

        bad = c.post('/api/channels', json={'index': 1, 'name': 'X', 'key': 'nope'})
        assert bad.status_code == 400 and 'hex' in bad.get_json()['error']


# ---- node diagnostics --------------------------------------------------------

def test_node_diag_reports_firmware_channels_and_contacts(monkeypatch):
    fake = FakeMC({OAK['public_key']: OAK},
                  device={'fw ver': 10, 'max_channels': 3, 'model': 'Heltec V3',
                          'ver': 'v1.16.0', 'fw_build': '20260601'},
                  channels=[{'channel_name': 'public', 'channel_secret': PUBLIC_SECRET,
                             'channel_hash': '8b'},
                            {'channel_name': '', 'channel_secret': b'\x00' * 16,
                             'channel_hash': '00'},
                            {'channel_name': '', 'channel_secret': b'\x00' * 16,
                             'channel_hash': '00'}],
                  pending={'abc': {}},
                  self_info={'name': 'Ironhorse', 'manual_add_contacts': True})
    monkeypatch.setattr(io, 'mc', fake)
    d = asyncio.run(io._node_diag(scan_channels=3))

    assert d['device']['max_channels'] == 3 and d['device']['ver'] == 'v1.16.0'
    assert fake.commands.asked == [0, 1, 2]          # every slot the firmware reports
    assert d['channels'][0]['configured'] is True
    assert [c['configured'] for c in d['channels'][1:]] == [False, False]
    assert d['contacts'] == 1 and d['pending_contacts'] == 1
    assert d['self']['manual_add_contacts'] is True  # why adverts become no contacts


def test_node_diag_still_asks_channel_0_when_firmware_wont_say(monkeypatch):
    fake = FakeMC({}, device={'fw ver': 2},          # too old for max_channels
                  channel={'channel_name': 'public', 'channel_secret': PUBLIC_SECRET,
                           'channel_hash': '8b'})
    monkeypatch.setattr(io, 'mc', fake)
    d = asyncio.run(io._node_diag())
    assert fake.commands.asked == [0]
    assert d['channels'][0]['configured'] is True


def test_node_diag_records_a_refused_channel_rather_than_failing(monkeypatch):
    fake = FakeMC({}, device={'fw ver': 10, 'max_channels': 2}, fail='no reply')
    monkeypatch.setattr(io, 'mc', fake)
    d = asyncio.run(io._node_diag())
    assert [set(c) >= {'index', 'error'} for c in d['channels']] == [True, True]


def test_node_diag_scan_is_capped_by_default(monkeypatch):
    """Each channel read can cost a long timeout on a node that refuses the command, so
    the default report asks for a couple of slots, not every one the firmware claims."""
    fake = FakeMC({}, device={'max_channels': 8},
                  channels=[{'channel_name': '', 'channel_secret': b'\x00' * 16}] * 8)
    monkeypatch.setattr(io, 'mc', fake)
    asyncio.run(io._node_diag())
    assert fake.commands.asked == [0, 1]


def test_node_diag_local_facts_survive_a_silent_node(monkeypatch):
    """A node that answers nothing still leaves the locally-held facts worth having -
    library version, contact counts, and self_info."""
    class Mute(FakeCommands):
        async def send_device_query(self):
            await asyncio.sleep(10)

    fake = FakeMC({}, pending={'a': {}, 'b': {}},
                  self_info={'name': 'Ironhorse', 'manual_add_contacts': True})
    fake.commands = Mute(fail='no reply')
    monkeypatch.setattr(io, 'mc', fake)
    monkeypatch.setattr(io, 'DIAG_STEP_S', 0.01)
    d = asyncio.run(io._node_diag())

    assert d['lib'] == io.MESHCORE_LIB
    assert d['pending_contacts'] == 2
    assert d['self']['manual_add_contacts'] is True
    assert d['device']['error'] == 'TimeoutError'    # named, not an empty string


def test_api_node_endpoint(monkeypatch):
    from bridge import web  # noqa: F401 — registers the routes
    from bridge.extensions import app
    monkeypatch.setattr(io, 'node_diag', lambda n=2: {'contacts': 0, 'scan': n,
                                                      'device': {'ver': 'x'}})
    with app.test_client() as c:
        assert c.get('/api/node').get_json()['device']['ver'] == 'x'
        assert c.get('/api/node?channels=5').get_json()['scan'] == 5

    def boom(n=2):
        raise TimeoutError()                          # str() of this is empty

    monkeypatch.setattr(io, 'node_diag', boom)
    with app.test_client() as c:
        assert c.get('/api/node').get_json() == {'error': 'TimeoutError()'}


def test_api_channels_reports_the_nodes_table(monkeypatch):
    from bridge import web  # noqa: F401 — registers the routes
    from bridge.extensions import app
    monkeypatch.setattr(io, 'mc', FakeMC(channel={'channel_name': 'public',
                                                  'channel_secret': PUBLIC_SECRET,
                                                  'channel_hash': '8b'}))
    monkeypatch.setattr(io, 'CHANNEL_SCAN', 1)
    monkeypatch.setattr(io, 'channel_list', lambda: asyncio.run(io._channel_list()))
    with app.test_client() as c:
        data = c.get('/api/channels').get_json()
    assert data[0]['configured'] is True and data[0]['name'] == 'public'


def test_api_channels_falls_back_to_the_cache(monkeypatch):
    from bridge import web  # noqa: F401 — registers the routes
    from bridge.extensions import app
    cached = [{'index': 0, 'name': 'public', 'configured': True}]
    monkeypatch.setattr(io, 'last_channels', cached)
    monkeypatch.setattr(io, 'channel_list', lambda: (_ for _ in ()).throw(RuntimeError('loop not started')))
    with app.test_client() as c:
        assert c.get('/api/channels').get_json() == cached

    monkeypatch.setattr(io, 'last_channels', [])
    with app.test_client() as c:
        d = c.get('/api/channels').get_json()
    assert d[0]['configured'] is None and 'loop not started' in d[0]['error']
