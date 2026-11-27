"""
Escape Room GM Control Center
Flask + Socket.IO web UI, bridged to the Mosquitto broker on the Pi.

Browser  --Socket.IO-->  this app  --MQTT (localhost:1883)-->  Mosquitto  -->ESP32 gateways / PLC

Topic contract:
  rr/<room>/<device>/cmd        GM command (QoS 1, never retained)
  rr/<room>/<device>/status     "online" / "offline" (retained, LWT)
  rr/<room>/<device>/heartbeat  anything, sent every ~1 s
  rr/<room>/room/state          current workflow step number, or phase text (retained)
  rr/<room>/room/details        optional detail line under the phase (retained)

  rr/<room>/room/cmd sound_off  sent when guests enter a room (Timer, or the room's first button
                                in ROOM_START_ACTIONS): room sounds off

PLC (one P1-550 for every room):
  rr/all/plc/cmd                integer command code from PLC_CODES (QoS 1, never retained)
  rr/all/plc/heartbeat          anything, published by the PLC every 1 s
"""

import os
import json
import threading
import time

from flask import Flask, render_template
from flask_socketio import SocketIO
import paho.mqtt.client as mqtt


# ------------------------------------------------------------
# SETTINGS  (override with environment variables / .env)
# ------------------------------------------------------------

def load_env_file(path):
    if not os.path.exists(path):
        return
    with open(path) as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith('#') and '=' in line:
                k, v = line.split('=', 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))

load_env_file(os.path.join(os.path.dirname(os.path.abspath(__file__)), '.env'))

MQTT_HOST = os.environ.get('MQTT_HOST', 'localhost')
MQTT_PORT = int(os.environ.get('MQTT_PORT', '1883'))
MQTT_USER = os.environ.get('MQTT_USER', 'gm')
MQTT_PASS = os.environ.get('MQTT_PASS', '')

WEB_HOST = os.environ.get('WEB_HOST', '0.0.0.0')
WEB_PORT = int(os.environ.get('WEB_PORT', '5000'))

HEARTBEAT_TIMEOUT = float(os.environ.get('HEARTBEAT_TIMEOUT', '3'))
GRAIL_TELEMETRY_TOPIC = os.environ.get(
    'GRAIL_TELEMETRY_TOPIC', 'holygrail/radar/telemetry'
)
LOST_ARK_TELEMETRY_TOPIC = os.environ.get(
    'LOST_ARK_TELEMETRY_TOPIC', 'thelostark/ads1232/raw'
)

# NEW: PLC topics. Four levels on purpose so they match the existing
# rr/+/+/cmd and rr/+/+/heartbeat ACL patterns.
PLC_CMD_TOPIC = os.environ.get('PLC_CMD_TOPIC', 'rr/all/plc/cmd')
PLC_HEARTBEAT_TOPIC = os.environ.get('PLC_HEARTBEAT_TOPIC', 'rr/all/plc/heartbeat')

# Display rows follow the physical sensor order along the tile puzzle. The
# page still labels these rows visually as Sensor 1 through Sensor 12.
GRAIL_SENSOR_ORDER = [
    'BankA_Sensor2', 'BankA_Sensor4', 'BankA_Sensor1',
    'BankA_Sensor3', 'BankA_Sensor6', 'BankA_Sensor5',
    'BankB_Sensor1', 'BankB_Sensor2', 'BankB_Sensor4',
    'BankB_Sensor6', 'BankB_Sensor3', 'BankB_Sensor5',
]

LIGHTING_COMMAND_TOPIC = os.environ.get(
    'LIGHTING_COMMAND_TOPIC', 'lighting/master/command'
)
LIGHTING_RF_COMMAND_TOPIC = os.environ.get(
    'LIGHTING_RF_COMMAND_TOPIC', 'lighting/master/RFcommand'
)


# ------------------------------------------------------------
# ROOM CONFIGURATION
# code        -> the <room> part of every MQTT topic
# controller  -> MQTT device name of the room's ESP32
# plc         -> MQTT device name the PLC gateway reports as
# ------------------------------------------------------------

ROOMS = {
    "Room 1": {
        "name": "Maintenance Room",
        "code": "mr",
        "controller": "ronnie",
        "plc": "plc",
    },
    "Room 2": {
        "name": "Tron Room",
        "code": "tron",
        "controller": "controller",
        "plc": "plc",
    },
    "Room 3": {
        "name": "Temple Room",
        "code": "ij",
        "controller": "winston",
        "plc": "plc",
    },
    "Room 4": {
        "name": "Haunted House Room",
        "code": "st",
        "controller": "demogorgon",
        "plc": "plc",
    },
}


# ------------------------------------------------------------
# BUTTON -> MQTT MAPPING
# action (from the HTML button)  ->  (device, payload)
# Publishes to rr/<room code>/<device>/cmd
# ------------------------------------------------------------

ACTIONS = {
    "Room 1": {
        "ronnie_power_on": ("ronnie", "power_on"),
        "show_toggle":     ("room", "show_toggle"),
        "phone_toggle":    ("room", "phone_toggle"),
        "audio_toggle":    ("room", "alarm_toggle"),
        "tim_show":        ("room", "tim_show"),
    },
    "Room 2": {
        "voice_above_1":   ("room", "voice1"),
        "voice_above_2":   ("room", "voice2"),
    },
    "Room 3": {
        "temple_ambience": ("room", "ambience"),
        "tail_animation":  ("monkey", "tail"),
        "temple_door":     ("room", "temple_door"),
        "Emergency_stop":  ("monkey", "Emergency Stop"),
        "Six_Seven_Motion": ("monkey", "67Movement"),
        
    },
    "Room 4": {
        "st_ambience":       ("room", "ambience"),
        "demogorgon_show_1": ("demogorgon", "show1"),
        "demogorgon_reset":  ("demogorgon", "reset"),
        "demogorgon_show_2": ("demogorgon", "show2"),
    },
}


# ------------------------------------------------------------
# NEW: BUTTON -> PLC CODE
# (room, action) -> integer the PLC reads into GM_CMD.
# 0 is reserved: the PLC copies 0 back into GM_CMD after acting.
# Only list buttons that are wired through the PLC. Anything not listed
# here still goes out on rr/<room>/<device>/cmd exactly like before.
# ------------------------------------------------------------

PLC_CODES = {
    ("Room 4", "demogorgon_show_1"): 1,
    ("Room 4", "demogorgon_show_2"): 2,
    ("Room 4", "demogorgon_reset"):  3,
    ("Room 4", "reset_room"):        9,
    # Add more as they get wired to the PLC, e.g.:
    # ("Room 3", "temple_door"):     10,
    # ("Room 3", "tail_animation"):  11,
}


# ------------------------------------------------------------
# ROOM STATUS
# ------------------------------------------------------------

room_status = {
    room: {
        "controller": False,
        "plc": False,
        "phase": "Waiting",
        "details": "Waiting for game to begin.",
        "step": 0,
        "grail_distances": [None] * 12,
        "lost_ark_adc": None,
    }
    for room in ROOMS
}

# NEW: room stopwatches. Times are server epoch seconds so every GM screen
# shows the same time and a page refresh doesn't lose it.
#   start = when the GM pressed Timer (None = never started)
#   end   = when the room was reset (None = still running)
timers = {room: {"start": None, "end": None} for room in ROOMS}

# NEW: whole-visit timer. Starts when the group enters the first room,
# stops when the GM presses Finish.
overall = {"start": None, "end": None}
FIRST_ROOM = next(iter(ROOMS))   # "Room 1" - entering it starts a new group

# NEW: the button that means "guests just entered this room".
# Pressing it stops the previous room's timer and starts this room's.
# Action names must match ACTIONS.
ROOM_START_ACTIONS = {
    "Room 1": "ronnie_power_on",
    "Room 2": "voice_above_1",
    "Room 3": "temple_ambience",
    "Room 4": "st_ambience",
}

# last time each (room, "controller"/"plc") was heard from
last_seen = {}
# devices that explicitly said "offline" (LWT)
reported_offline = set()

broker_connected = False
lock = threading.Lock()

CODE_TO_ROOM = {cfg["code"]: room for room, cfg in ROOMS.items()}

# The command names are deliberately kept in the server so the browser cannot
# publish arbitrary MQTT payloads. These mirror the physical remotes.
IR_LIGHT_COMMANDS = {
    'power_on': 0, 'blue': 1, 'dark_purple': 2, 'yellow': 3,
    'power_off': 4, 'jump7': 5, 'brightness_up': 6,
    'brightness_down': 7, 'forward': 8, 'diy1_up': 9, 'diy2_up': 10,
    'diy3_up': 11, 'quick': 12, 'diy1_down': 13, 'diy2_down': 14,
    'diy3_down': 15, 'slow': 16, 'three_hour': 17, 'six_hour': 18,
    'twelve_hour': 19, 'flash': 20, 'jump3': 21, 'fade3': 22,
    'fade7': 23, 'red': 24, 'green': 25, 'white': 26, 'orange': 27,
    'lime': 28, 'light_blue': 29, 'pink': 30, 'dark_orange': 31,
    'dark_sky_blue': 32, 'tan': 33, 'dark_yellow': 34,
    'blue_green': 35, 'purple': 36, 'sky_blue': 37, 'dark_green': 38,
    'light_purple': 39, 'light_sky_blue': 40,
}

RF_LIGHT_COMMANDS = {
    'power_on': 0, 'power_off': 1, 'flash': 2, 'strobe': 3,
    'fade': 4, 'smooth': 5, 'brightness_up': 6,
    'brightness_down': 7, 'white': 8,
    'color_1_1': 9, 'color_1_2': 10, 'color_1_3': 11,
    'color_2_1': 12, 'color_2_2': 13, 'color_2_3': 14,
    'color_3_1': 15, 'color_3_2': 16, 'color_3_3': 17,
    'color_4_1': 18, 'color_4_2': 19, 'color_4_3': 20,
    'color_5_1': 21, 'color_5_2': 22, 'color_5_3': 23,
}


# ------------------------------------------------------------
# FLASK / SOCKET.IO
# ------------------------------------------------------------

app = Flask(__name__)
app.config['SECRET_KEY'] = os.environ.get('SECRET_KEY', 'escape-room-secret')

socketio = SocketIO(app, async_mode='threading')


def push_status():
    with lock:
        snapshot = {r: dict(s) for r, s in room_status.items()}
    socketio.emit('status_update', snapshot)


def push_broker():
    socketio.emit('broker_status', {'connected': broker_connected})


def push_timers():
    # NEW: send the room timers; "now" lets each browser correct for its own clock
    with lock:
        snapshot = {r: dict(t) for r, t in timers.items()}
        total = dict(overall)
    socketio.emit('timer_update', {'now': time.time(), 'rooms': snapshot, 'overall': total})


@app.route('/')
def index():
    return render_template('index.html', rooms=ROOMS)


@socketio.on('connect')
def on_browser_connect():
    # New or refreshed GM page gets the current picture right away
    push_broker()
    push_status()
    push_timers()


# ------------------------------------------------------------
# MQTT
# ------------------------------------------------------------

def role_for(room, device):
    cfg = ROOMS[room]
    if device == cfg["controller"]:
        return "controller"
    if device == cfg["plc"]:
        return "plc"
    return None


def on_mqtt_connect(client, userdata, flags, reason_code, properties=None):
    global broker_connected
    if reason_code == 0:
        broker_connected = True
        print("MQTT: connected to broker")
        client.subscribe([
            ("rr/+/+/status", 1),
            ("rr/+/+/heartbeat", 0),   # also covers PLC_HEARTBEAT_TOPIC
            ("rr/+/room/state", 1),
            ("rr/+/room/details", 1),
            (GRAIL_TELEMETRY_TOPIC, 0),
            (LOST_ARK_TELEMETRY_TOPIC, 0),
        ])
    else:
        broker_connected = False
        print(f"MQTT: connect refused ({reason_code}) - check MQTT_USER / MQTT_PASS")
    push_broker()


def on_mqtt_disconnect(client, userdata, flags, reason_code, properties=None):
    global broker_connected
    broker_connected = False
    print(f"MQTT: disconnected ({reason_code}), retrying...")
    with lock:
        for s in room_status.values():
            s["controller"] = False
            s["plc"] = False
    push_broker()
    push_status()


def on_mqtt_message(client, userdata, msg):
    # NEW: one PLC serves every room, so its heartbeat lights the PLC dot in all of them
    if msg.topic == PLC_HEARTBEAT_TOPIC:
        now = time.monotonic()
        changed = False
        with lock:
            for room in ROOMS:
                key = (room, "plc")
                reported_offline.discard(key)
                last_seen[key] = now
                if not room_status[room]["plc"]:
                    room_status[room]["plc"] = True
                    changed = True
        if changed:
            push_status()
        return

    if msg.topic == LOST_ARK_TELEMETRY_TOPIC:
        try:
            telemetry = json.loads(msg.payload.decode(errors='replace'))
            raw_value = telemetry.get('raw')
            raw_hex = telemetry.get('raw_hex')
            if raw_value is None:
                return
            reading = {
                'raw': int(raw_value),
                'raw_hex': str(raw_hex) if raw_hex is not None else '',
                'sequence': telemetry.get('sequence'),
            }
        except (ValueError, TypeError, json.JSONDecodeError):
            print("MQTT: ignoring malformed Lost Ark ADC telemetry")
            return

        with lock:
            room_status["Room 3"]["lost_ark_adc"] = reading
        socketio.emit('lost_ark_update', reading)
        return

    if msg.topic == GRAIL_TELEMETRY_TOPIC:
        try:
            telemetry = json.loads(msg.payload.decode(errors='replace'))
            distances = []
            for name in GRAIL_SENSOR_ORDER:
                value = telemetry.get(name)
                distances.append(float(value) if value is not None else None)
        except (ValueError, TypeError, json.JSONDecodeError):
            print("MQTT: ignoring malformed Holy Grail telemetry")
            return

        with lock:
            room_status["Room 3"]["grail_distances"] = distances
        socketio.emit('grail_update', {'distances': distances})
        return

    parts = msg.topic.split('/')
    if len(parts) != 4 or parts[0] != 'rr':
        return
    _, code, device, kind = parts
    room = CODE_TO_ROOM.get(code)
    if room is None:
        return
    payload = msg.payload.decode(errors='replace').strip()

    changed = False
    with lock:
        status = room_status[room]

        if kind in ('heartbeat', 'status'):
            role = role_for(room, device)
            if role:
                key = (room, role)
                if kind == 'status' and payload.lower() == 'offline':
                    reported_offline.add(key)
                    last_seen.pop(key, None)
                    if status[role]:
                        status[role] = False
                        changed = True
                else:
                    reported_offline.discard(key)
                    last_seen[key] = time.monotonic()
                    if not status[role]:
                        status[role] = True
                        changed = True

        elif device == 'room' and kind == 'state':
            if payload.isdigit():
                status["step"] = int(payload)
                status["phase"] = f"Step {payload}"
            else:
                status["step"] = 0
                status["phase"] = payload or "Waiting"
            changed = True

        elif device == 'room' and kind == 'details':
            status["details"] = payload
            changed = True

    if changed:
        push_status()


mqttc = mqtt.Client(
    mqtt.CallbackAPIVersion.VERSION2,
    client_id=f"gm-server-{os.getpid()}",
)
mqttc.username_pw_set(MQTT_USER, MQTT_PASS)
mqttc.on_connect = on_mqtt_connect
mqttc.on_disconnect = on_mqtt_disconnect
mqttc.on_message = on_mqtt_message
mqttc.reconnect_delay_set(min_delay=1, max_delay=5)


def heartbeat_watchdog():
    """Mark a device offline if no heartbeat within HEARTBEAT_TIMEOUT seconds."""
    while True:
        socketio.sleep(0.5)
        now = time.monotonic()
        changed = False
        with lock:
            for room, status in room_status.items():
                for role in ("controller", "plc"):
                    seen = last_seen.get((room, role))
                    if status[role] and (seen is None or now - seen > HEARTBEAT_TIMEOUT):
                        status[role] = False
                        changed = True
        if changed:
            push_status()


def publish_cmd(room, device, payload):
    """Send a GM command. Returns (ok, message)."""
    if not broker_connected:
        return False, "Broker offline - command NOT sent"
    topic = f"rr/{ROOMS[room]['code']}/{device}/cmd"
    info = mqttc.publish(topic, payload, qos=1, retain=False)
    if info.rc != mqtt.MQTT_ERR_SUCCESS:
        return False, f"Publish failed ({info.rc})"
    print(f"CMD  {topic}  {payload}")
    return True, f"Sent {payload} to {ROOMS[room]['name']}"


def publish_plc(room, action):
    """NEW: send the PLC code for this button, if it has one.
    Returns None if the button isn't a PLC button, else (ok, message)."""
    code = PLC_CODES.get((room, action))
    if code is None:
        return None
    if not broker_connected:
        return False, "Broker offline - PLC command NOT sent"
    info = mqttc.publish(PLC_CMD_TOPIC, str(code), qos=1, retain=False)
    if info.rc != mqtt.MQTT_ERR_SUCCESS:
        return False, f"PLC publish failed ({info.rc})"
    print(f"PLC  {PLC_CMD_TOPIC}  {code}  ({room} / {action})")
    return True, f"PLC code {code}"


# ------------------------------------------------------------
# GM COMMANDS FROM THE BROWSER
# ------------------------------------------------------------

@socketio.on('trigger_action')
def handle_action(data):
    room = data.get('room')
    action = data.get('action')

    if room not in ROOMS:
        return {'ok': False, 'msg': f"Unknown room: {room}"}

    mapping = ACTIONS.get(room, {}).get(action)
    if mapping is None:
        print(f"Unmapped action: {room} / {action}")
        return {'ok': False, 'msg': f"No MQTT mapping for '{action}' - add it to ACTIONS in app.py"}

    # NEW: first button of a room = guests just walked in.
    # Stop the previous room's timer, start this one, and turn this room's sounds off
    # BEFORE the button's own command goes out (so it can start its own sound after).
    entered = False
    if ROOM_START_ACTIONS.get(room) == action:
        entered = start_room_timer(room, restart=False)
        if entered:
            publish_cmd(room, 'room', 'sound_off')

    device, payload = mapping
    ok, msg = publish_cmd(room, device, payload)
    if not ok:
        return {'ok': ok, 'msg': msg}
    if entered:
        msg = f"{msg} ({ROOMS[room]['name']} timer started)"

    # NEW: also send to the PLC if this button is a PLC button
    plc = publish_plc(room, action)
    if plc is not None:
        plc_ok, plc_msg = plc
        if not plc_ok:
            return {'ok': False, 'msg': plc_msg}
        msg = f"{msg} ({plc_msg})"

    return {'ok': ok, 'msg': msg}


@socketio.on('lighting_command')
def handle_lighting_command(data):
    """Publish a validated physical-remote command to the lighting bridge."""
    system = data.get('system')
    command = data.get('command')
    target = data.get('target', 255)

    command_table = {
        'ir': (IR_LIGHT_COMMANDS, LIGHTING_COMMAND_TOPIC),
        'rf': (RF_LIGHT_COMMANDS, LIGHTING_RF_COMMAND_TOPIC),
    }.get(system)
    if command_table is None:
        return {'ok': False, 'msg': 'Unknown lighting system'}

    commands, topic = command_table
    if command not in commands:
        return {'ok': False, 'msg': f"Unknown {system.upper()} lighting command"}

    try:
        target = int(target)
    except (TypeError, ValueError):
        return {'ok': False, 'msg': 'Lighting target must be a number'}
    if system == 'ir' and target not in (1, 2, 3, 4, 255):
        return {'ok': False, 'msg': 'IR target must be 1-4 or All'}
    if system == 'rf' and target not in (1, 2, 3, 4, 255):
        return {'ok': False, 'msg': 'RF target must be 1-4 or All'}

    if not broker_connected:
        return {'ok': False, 'msg': 'Broker offline - lighting command NOT sent'}

    payload = json.dumps({
        'target': target,
        'command': command,
        'command_id': commands[command],
    }, separators=(',', ':'))
    info = mqttc.publish(topic, payload, qos=1, retain=False)
    if info.rc != mqtt.MQTT_ERR_SUCCESS:
        return {'ok': False, 'msg': f'Lighting publish failed ({info.rc})'}
    print(f"LIGHT  {topic}  {payload}")
    return {'ok': True, 'msg': f'Sent {system.upper()} lighting command: {command}'}


def start_room_timer(room, restart=True):
    """NEW: guests entered `room`.
    - Entering the first room (or any room with no visit running) starts a new
      group: the overall timer restarts and every room's old time is cleared.
    - Any other room still running is frozen (guests moved on from it).
    - restart=False leaves an already-running room alone (re-pressing its first button).
    Returns True if the room's timer was (re)started."""
    now = time.time()
    with lock:
        t = timers[room]
        if t["start"] is not None and t["end"] is None and not restart:
            return False

        visit_running = overall["start"] is not None and overall["end"] is None
        if room == FIRST_ROOM or not visit_running:
            overall["start"], overall["end"] = now, None
            for r in timers:
                timers[r] = {"start": None, "end": None}
            print("TIMER  overall started (new group)")

        for r, other in timers.items():
            if r != room and other["start"] is not None and other["end"] is None:
                other["end"] = now
                print(f"TIMER  {r} stopped at {now - other['start']:.0f} s (moved on)")

        timers[room] = {"start": now, "end": None}
    push_timers()
    print(f"TIMER  {room} started")
    return True


@socketio.on('timer_start')
def handle_timer_start(data):
    """NEW: GM pressed Timer - guests are in the room.
    Starts (or restarts) the room stopwatch and powers off the room's sounds."""
    room = data.get('room')
    if room not in ROOMS:
        return {'ok': False, 'msg': f"Unknown room: {room}"}

    start_room_timer(room, restart=True)

    # The timer always starts, even if the broker is down; only the sound_off can fail
    ok, msg = publish_cmd(room, 'room', 'sound_off')
    name = ROOMS[room]['name']
    if not ok:
        return {'ok': False, 'msg': f"{name} timer started, but sounds NOT turned off: {msg}"}
    return {'ok': True, 'msg': f"{name} timer started, sounds off"}


def stop_timer(room):
    """NEW: freeze the room's stopwatch so the final time stays on screen."""
    with lock:
        t = timers[room]
        if t["start"] is not None and t["end"] is None:
            t["end"] = time.time()
            print(f"TIMER  {room} stopped at {t['end'] - t['start']:.0f} s")
    push_timers()


@socketio.on('finish_visit')
def handle_finish_visit(data=None):
    """NEW: GM pressed Finish - guests are out. Freezes the overall timer
    and any room still running, so the total time stays on screen."""
    now = time.time()
    with lock:
        if overall["start"] is None or overall["end"] is not None:
            return {'ok': False, 'msg': "No visit running"}
        overall["end"] = now
        total = now - overall["start"]
        for t in timers.values():
            if t["start"] is not None and t["end"] is None:
                t["end"] = now
    push_timers()
    print(f"TIMER  overall finished at {total:.0f} s")
    mins, secs = divmod(int(total), 60)
    return {'ok': True, 'msg': f"Finished - total {mins}:{secs:02d}"}


@socketio.on('timer_stop')
def handle_timer_stop(data):
    room = data.get('room')
    if room not in ROOMS:
        return {'ok': False, 'msg': f"Unknown room: {room}"}
    stop_timer(room)
    return {'ok': True, 'msg': f"{ROOMS[room]['name']} timer stopped"}


@socketio.on('reset_room')
def handle_reset_room(data):
    room = data.get('room')
    if room not in ROOMS:
        return {'ok': False, 'msg': f"Unknown room: {room}"}

    stop_timer(room)   # NEW: freeze the time when the room is reset

    ok, msg = publish_cmd(room, 'room', 'reset')
    if not ok:
        return {'ok': ok, 'msg': msg}

    # NEW: tell the PLC too, if this room's reset goes through it
    plc = publish_plc(room, 'reset_room')
    if plc is not None:
        plc_ok, plc_msg = plc
        if not plc_ok:
            return {'ok': False, 'msg': plc_msg}
        msg = f"{msg} ({plc_msg})"

    # The PLC is the source of truth: it publishes the new state after it resets.
    return {'ok': ok, 'msg': msg}


# ------------------------------------------------------------
# START SERVER
# ------------------------------------------------------------

if __name__ == '__main__':
    print()
    print("=" * 60)
    print("ESCAPE ROOM GM CONTROL CENTER")
    print("=" * 60)
    print(f"Web:    http://{WEB_HOST}:{WEB_PORT}")
    print(f"Broker: {MQTT_HOST}:{MQTT_PORT} as '{MQTT_USER}'")
    print(f"PLC:    cmd {PLC_CMD_TOPIC} / heartbeat {PLC_HEARTBEAT_TOPIC}")
    print("=" * 60)
    print()

    if not MQTT_PASS:
        print("WARNING: MQTT_PASS is empty - set it in .env")

    mqttc.connect_async(MQTT_HOST, MQTT_PORT, keepalive=10)
    mqttc.loop_start()
    socketio.start_background_task(heartbeat_watchdog)

    socketio.run(
        app,
        host=WEB_HOST,
        port=WEB_PORT,
        debug=False,
        use_reloader=False,
        allow_unsafe_werkzeug=True,
    )
