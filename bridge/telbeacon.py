# Decoder for the '#TEL:' position beacons a companion app posts as channel text.
#
# The body is unpadded base64 of 11 bytes: latitude then longitude as big-endian
# signed 32-bit integers in 1e-7 degrees, then three bytes whose meaning is unknown.
# Worked out from received beacons (Dec 2026), not from a published specification.
import base64
import re
import struct

_BEACON = re.compile(r'#TEL:([A-Za-z0-9+/]{15})=?')


def decode(text):
    """(lat, lon) in degrees, or None if the text is not a usable beacon."""
    m = _BEACON.fullmatch((text or '').strip())
    if not m:
        return None
    lat, lon = (v / 1e7 for v in struct.unpack('>ii', base64.b64decode(m.group(1) + '=')[:8]))
    if not (lat or lon) or abs(lat) > 90 or abs(lon) > 180:      # 0/0 = no fix yet
        return None
    return round(lat, 6), round(lon, 6)
