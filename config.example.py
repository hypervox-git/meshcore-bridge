# Copy to config.py and edit. config.py is git-ignored.
SERIAL_PORT     = "/dev/serial/by-id/usb-CHANGEME"   # MeshCore node flashed as a SERIAL companion
BAUD_RATE       = 115200
# "auto"      = probe the node and pick (recommended). If it answers the repeater text
#               CLI it is polled as a repeater; otherwise the companion protocol is used.
#               A node reflashed from repeater to companion is picked up automatically,
#               with no config edit, on the next reconnect.
# "companion" = node runs Companion-USB firmware (full features).
# "repeater"  = node runs Repeater firmware: read-only local RSSI/noise-floor/neighbours
#               via its serial CLI (no discovery/traceroute/remote polling).
SERIAL_MODE     = "auto"
MESHCORE_DEBUG  = False        # True logs raw event payloads (use to confirm field mapping)
# True also turns on the meshcore library's own frame-level debug log: every frame sent
# and received, in hex. Tells "the node never replied" apart from "the reply arrived and
# could not be parsed". A firehose - turn it on only while chasing that question.
MESHCORE_TRACE  = False
# Opening the port asserts DTR and RTS, which pulses an ESP32 board's auto-reset line:
# the node reboots every time the bridge connects or reconnects. Set both to False to
# hold them low and leave the node running. None = let the library decide (it retries
# with DTR asserted if the node stays silent), which is the old behaviour.
SERIAL_DTR      = None
SERIAL_RTS      = None
MQTT_BROKER     = "127.0.0.1"
MQTT_PORT       = 1883
MQTT_TOPIC      = "meshcore"
MQTT_USER       = None
MQTT_PASS       = None
WEB_PORT        = 5001
MSG_LOG_FILE    = "meshcore_messages.json"
NODE_DB_FILE    = "meshcore_nodes.json"
ALIAS_FILE      = "meshcore_aliases.json"
POS_HIST_FILE   = "meshcore_poshist.json"
MAX_LOG         = 500
MAX_TRAIL       = 20
HA_DISCOVERY    = True
HA_PREFIX       = "homeassistant"
GATEWAY_LAT     = 0.0
GATEWAY_LON     = 0.0
POS_HIST_DAYS   = 28
POS_HIST_MAX    = 10000

# --- Neighbours / Test mode (all optional; defaults shown) ---------------------
# Legal duty cycle for your sub-band. None = auto from the node's frequency
# (869.400-869.650 MHz -> 10%, anything else -> 1%). Set explicitly to override,
# e.g. 0.01 for a 1% band.
DUTY_CYCLE_LIMIT      = None
# Fraction of that limit the test features may use, per transmitter (our node AND
# the target), so normal mesh traffic keeps the rest. Capped at 0.9.
TEST_DUTY_SHARE       = 0.25
TEST_MIN_INTERVAL     = 10     # s, floor between live-test radio polls
TEST_LOCAL_POLL       = 2.0    # s, local noise-floor/RSSI refresh (serial only, no airtime)
TEST_MAX_MINUTES      = 30     # live test auto-stops after this long
DISCOVER_MIN_INTERVAL = 30     # s between neighbour discoveries
TRACE_MIN_INTERVAL    = 20     # s between traceroutes
NEIGHBOURS_MAX        = 16     # rows requested from a repeater's neighbour table
# Default guest/admin password used when you leave the password box empty. Repeaters
# only answer status/neighbour requests after a login. Keep it in config.py only.
REPEATER_PASSWORD     = ""

# --- Repeater test mode (SERIAL_MODE = "repeater") ---------------------------------
REP_TEST_MINUTES         = 10     # default test length; the repeater is restored to the mesh after this
REP_TEST_MAX_MINUTES     = 60     # hard cap on what the web UI may request
REP_TEST_OFFLINE         = True   # default: stop forwarding (`set repeat off`) during a test
REP_TEST_SAMPLE          = 1.0    # s between polls while a test runs (serial only, no airtime)
ASSUMED_NEIGHBOUR_TX_DBM = 20     # neighbour TX power used for the path-loss ESTIMATE
REP_RESTORE_FILE         = "meshcore_repeater_restore.json"   # crash-safety marker (git-ignored)
REP_TEST_DISCOVER         = True   # send `discover.neighbors` when a test starts (if the firmware has it)

# --- Public repeater directory + simulated links (map) ---------------------------------
LOCAL_NAME               = None   # our repeater's public name (e.g. "Ironhorse"); None = ask the repeater (`get name`)
LOCAL_ANTENNA_GAIN_DBI   = None   # omni antenna gain; None = from directory/name, else 0
# Directional antenna on OUR repeater - OPTIONAL default; normally enter it on the web UI
# (Test tab -> Antenna), which is saved in meshcore_antenna.json and overrides this field by field.
# Cardioid-family pattern: peak gain on the boresight, `front_back_db` lower directly behind.
LOCAL_ANTENNA = None             # e.g. {"type": "Moxon", "gain_dbi": 5.5, "azimuth_deg": 110, "front_back_db": 25}
SIM_TX_DBM               = 20     # assumed TX power at both ends for the simulated link
PUBLIC_NODES_URL         = "https://map.meshcore.io/api/v1/nodes"   # community map node list (JSON)
PUBLIC_NODES_FILE        = None   # or a local JSON file in the same shape (offline / manual)
PUBLIC_RADIUS_KM         = 40     # show public repeaters within this distance of us
PUBLIC_MAX_NEARBY        = 12     # ...at most this many (nearest first)
PUBLIC_ALWAYS_KM         = 20     # ...but ALWAYS every repeater within this distance, however many there are
PUBLIC_REFRESH_HOURS     = 24
RADIO_FREQ_MHZ           = 869.618   # used if the repeater's `get radio` can't be read
# Antenna gain for specific repeaters (name or public-key prefix) when it is published
# elsewhere, e.g. {"Ironhorse": 6.0, "aabbccdd": 3.0}. Gains found in the directory or in a
# node name such as "...5dBi" are used automatically.
ANTENNA_GAIN_DBI         = {}

# --- Site planner (line of sight + antenna orientation) --------------------------------
LOCAL_MAST_M             = 6      # our antenna height above ground
REMOTE_MAST_M            = 6      # assumed antenna height at other repeaters
PLAN_RADIUS_KM           = 60
PLAN_MAX_REPEATERS       = 30     # nearest N public repeaters analysed (terrain lookups scale with this)
PLAN_FADE_MARGIN_DB      = 10     # a link counts as reachable above sensitivity + this margin
PLAN_SENSITIVITY_DBM     = -130   # fallback if the radio settings can't be read from the repeater
ANTENNA_FILE             = "meshcore_antenna.json"   # aim saved from the web UI (overrides LOCAL_ANTENNA azimuth); git-ignored
STEER_FILE               = "meshcore_steer.json"     # antenna-steering settings saved from the web UI (Test tab); git-ignored
# Optional defaults for the steering action (the web UI overrides them). Topic default: <MQTT_TOPIC>/antenna/azimuth/set
STEER_DEFAULTS           = {}     # e.g. {"action": "mqtt", "topic": "antenna/director/azimuth", "payload": "{azimuth_int}", "qos": 1}

# Persistent neighbour table (Neighbours tab) - survives a reboot, filled from the public database
NEIGHBOUR_TABLE_FILE    = "meshcore_neighbours.json"   # git-ignored
NEIGHBOUR_RADIUS_KM     = 50      # repeaters within this range of ours are listed
NEIGHBOUR_TABLE_MAX     = 60      # nearest N
NEIGHBOUR_SYNC_HOURS    = 24      # background update from the public database
NEIGHBOUR_ACTIVE_HOURS  = 24      # a row stays green this long after it was last heard / discovered

# Sky-Watcher AZ-GTI antenna rotator (Test tab -> "Sky-Watcher mount"); settings saved from the web UI
MOUNT_FILE              = "meshcore_mount.json"   # git-ignored
MOUNT_DEFAULTS          = {}      # e.g. {"host": "192.168.1.60", "travel_deg": 180}
                                  # AllView over USB serial + Zigbee socket: {"transport": "serial", "serial_port": "/dev/ttyUSB0",
                                  #   "power_mode": "zigbee", "power_topic": "zigbee2mqtt/mount_socket", "idle_off_s": 60}

# MQTT monitor page (MQTT tab): raw messages under MQTT_TOPIC, with Subscribe / Unsubscribe
MQTT_MONITOR_FILE       = "meshcore_mqtt_monitor.json"   # remembers filter + subscribed state; git-ignored
MQTT_MONITOR_MAX        = 300     # messages kept in memory
