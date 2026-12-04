# Regression tests for the Dec-2026 role change (roof node reflashed from Repeater
# firmware to Companion-USB firmware).
#
# Symptom that prompted these: after the reflash the bridge was still in
# SERIAL_MODE="repeater", so it polled a text CLI the node no longer speaks, retried
# for ever, and no public-channel message ever reached the dashboard.
from bridge import meshcore_io as io
from bridge import repeater_cli as rc


class FakeSer:
    """Minimal serial stand-in: unknown commands get no reply (companion firmware
    speaks a binary protocol, so the text CLI is silent)."""

    def __init__(self, replies):
        self.replies, self.buf, self.sent, self.closed = replies, b'', [], False

    def reset_input_buffer(self):
        self.buf = b''

    def write(self, b):
        line = b.decode().strip()
        self.sent.append(line)
        reply = self.replies.get(line)
        self.buf = ('  -> ' + reply + '\r\n').encode() if reply else b''

    def read(self, n):
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def close(self):
        self.closed = True


RADIO_JSON = ('{"noise_floor":-113,"last_rssi":-122,"last_snr":-9.50,'
              '"tx_air_secs":3,"rx_air_secs":17}')


# ---- firmware-role detection -------------------------------------------------

def test_detects_repeater_firmware(monkeypatch):
    monkeypatch.setattr(rc, '_ser', FakeSer({'stats-radio': RADIO_JSON}))
    assert rc._is_repeater_cli() is True


def test_detects_companion_firmware(monkeypatch):
    # Companion firmware: the text CLI answers nothing at all.
    monkeypatch.setattr(rc, '_ser', FakeSer({}))
    assert rc._is_repeater_cli() is False


def test_hand_over_releases_port_and_fires_hook(monkeypatch):
    ser = FakeSer({})
    monkeypatch.setattr(rc, '_ser', ser)
    monkeypatch.setattr(rc.time, 'sleep', lambda *_a: None)
    called = []
    monkeypatch.setattr(rc, 'on_wrong_firmware', [lambda: called.append(True)])
    rc._hand_over()
    assert called == [True]          # companion path was started
    assert ser.closed is True        # ...and the serial port was released first
    assert rc._ser is None


def test_meshcore_start_is_idempotent(monkeypatch):
    """repeater_cli hands over once, but a second start must not open a rival loop
    fighting for the same serial port."""
    starts = []

    class FakeThread:
        def __init__(self, **kw):
            starts.append(kw.get('name'))

        def start(self):
            pass

    monkeypatch.setattr(io.threading, 'Thread', lambda *a, **kw: FakeThread(**kw))
    monkeypatch.setattr(io, '_started', False)
    io.start()
    io.start()
    assert starts == ['meshcore-loop']


# ---- public-channel messages -------------------------------------------------

class Event:
    def __init__(self, payload):
        self.payload = payload
        self.type = 'channel_message'


def _capture(monkeypatch):
    msgs, packets = [], []
    monkeypatch.setattr(io, 'append_message', msgs.append)
    monkeypatch.setattr(io, '_emit_packet', packets.append)
    return msgs, packets


def test_channel_msg_sender_is_taken_from_the_text(monkeypatch):
    """MeshCore channel messages carry no pubkey - the sender prefixes its own name
    into the text. Previously every public-channel message showed as from '?'."""
    msgs, packets = _capture(monkeypatch)
    io._on_chan(Event({'type': 'CHAN', 'channel_idx': 0, 'txt_type': 0,
                       'sender_timestamp': 1796300000, 'text': 'Ironhorse: net control, all copy',
                       'SNR': -7.25, 'RSSI': -118}))
    assert msgs[0]['from'] == 'Ironhorse'
    assert msgs[0]['text'] == 'net control, all copy'
    assert msgs[0]['channel'] == 0
    assert msgs[0]['ts'] == 1796300000 * 1000          # sender's clock, not receive time
    assert packets[0]['rxSnr'] == -7.25 and packets[0]['rxRssi'] == -118


def test_channel_msg_without_a_name_prefix_is_left_alone(monkeypatch):
    msgs, _ = _capture(monkeypatch)
    io._on_chan(Event({'channel_idx': 2, 'text': 'https://example.com/x', 'sender_timestamp': 1796300000}))
    assert msgs[0]['text'] == 'https://example.com/x'   # 'https' is not a sender
    assert msgs[0]['from'] == '?'
    assert msgs[0]['channel'] == 2


def test_channel_msg_with_unset_sender_clock_uses_now(monkeypatch):
    msgs, _ = _capture(monkeypatch)
    monkeypatch.setattr(io.time, 'time', lambda: 1796300123.9)
    io._on_chan(Event({'channel_idx': 0, 'text': 'Bob: hi', 'sender_timestamp': 0}))
    assert msgs[0]['ts'] == 1796300123 * 1000          # not 1970


def test_split_sender_rejects_an_over_long_prefix():
    long_name = 'x' * 40
    assert io._split_sender(long_name + ': hi') == (None, long_name + ': hi')


# ---- neighbour-id validation -------------------------------------------------

def test_neighbour_rows_need_a_hex_pubkey_prefix():
    """CLI chatter was being split on ':' and its first field used as a node id,
    which is where node_db entries like '!eighbors' and '!neigh 35' came from."""
    rows = rc.parse_neighbours([
        'AABBCCDD:12:-14',                 # genuine
        'neighbors -> 35:7:1',             # echoed command line
        'eigh 353:4:2',                    # fragment with a space
    ])
    assert rows[0]['id'] == 'AABBCCDD'
    assert 'id' not in rows[1] and rows[1]['raw'] == 'neighbors -> 35:7:1'
    assert 'id' not in rows[2]


def test_is_pubkey_prefix():
    assert rc._is_pubkey_prefix('aabbccdd')
    assert rc._is_pubkey_prefix('7814')
    assert not rc._is_pubkey_prefix('neigh 35')
    assert not rc._is_pubkey_prefix('n  -> 35')
    assert not rc._is_pubkey_prefix('')
    assert not rc._is_pubkey_prefix(None)


# ---- direct messages get their own thread -----------------------------------

def test_dm_is_filed_against_its_contact_not_channel_zero(monkeypatch):
    """A DM filed as channel 0 lands in the public channel's thread, interleaved
    with public traffic. It belongs to a conversation with one contact."""
    msgs, packets = _capture(monkeypatch)
    io._on_dm(Event({'type': 'PRIV', 'pubkey_prefix': 'a1b2c3d4e5f6',
                     'text': 'login ok', 'SNR': -7.0, 'sender_timestamp': 1796300000}))
    assert msgs[0]['peer'] == '!a1b2c3d4'
    assert msgs[0]['channel'] is None
    assert packets[0]['peer'] == '!a1b2c3d4'
    assert packets[0]['channel'] is None


def test_thread_id_separates_dms_from_channels():
    from bridge.state import thread_id
    assert thread_id({'peer': '!a1b2c3d4', 'channel': None}) == 'dm:!a1b2c3d4'
    assert thread_id({'from': 'M0ABC', 'channel': 0}) == 'ch:0'
    assert thread_id({'from': 'M0ABC', 'channel': 2}) == 'ch:2'
    # a log written before DMs had threads: no 'peer', so it stays channel traffic
    assert thread_id({'from': 'M0ABC'}) == 'ch:0'
    assert thread_id({'from': 'M0ABC', 'channel': None}) == 'ch:0'


def test_channel_message_is_not_given_a_peer(monkeypatch):
    msgs, _ = _capture(monkeypatch)
    io._on_chan(Event({'channel_idx': 0, 'text': 'M0ABC: hello', 'sender_timestamp': 1796300000}))
    assert msgs[0].get('peer') is None
    assert msgs[0]['channel'] == 0
