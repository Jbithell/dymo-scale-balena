"""Dymo USB scale -> MQTT bridge.

The scale is a standard USB HID "weighing device" (usage page 0x8D). We read
it through the kernel's own HID driver via /dev/hidraw* rather than detaching
the kernel driver and talking raw USB: the kernel then owns enumeration,
polling and error recovery, and a scale that powers off simply makes the
hidraw node disappear.
"""
import glob
import json
import os
import select
import signal
import stat
import time

import paho.mqtt.client as mqtt

# --- CONFIGURATION ---
MQTT_BROKER = os.getenv('MQTT_BROKER', 'homeassistant.local')
MQTT_PORT = int(os.getenv('MQTT_PORT', 1883))
MQTT_USER = os.getenv('MQTT_USER', None)
MQTT_PASS = os.getenv('MQTT_PASS', None)

ENABLE_BUTTONS = os.getenv('ENABLE_BUTTONS', 'false').lower() == 'true'
BUTTON_MAP = {17: "Button 1", 27: "Button 2"}
BUTTON_DEBOUNCE = 0.05
VENDOR_ID = 0x0922

# How long (seconds) without a report before the scale is marked "Offline"
DATA_TIMEOUT = float(os.getenv('DATA_TIMEOUT', 5.0))
# How often (seconds) to look for the scale while it is switched off
SCAN_INTERVAL = float(os.getenv('SCAN_INTERVAL', 1.0))

SYSFS_HIDRAW = '/sys/class/hidraw'
NODE_DIR = '/run/dymo'

# HID Point-of-Sale "Scale Status" usage values
STATUS_MAP = {
    1: "Fault",
    2: "Stable at Zero",
    3: "In Motion",
    4: "Stable",
    5: "Under Zero",
    6: "Overload",
    7: "Requires Calibration",
    8: "Requires Re-zeroing",
}

UNIT_MAP = {2: "g", 3: "kg", 11: "oz", 12: "lb"}
GRAMS_PER_UNIT = {2: 1.0, 3: 1000.0, 11: 28.3495, 12: 453.592}

TOPIC_BRIDGE_STATUS = "dymo/bridge/status"
TOPIC_SCALE_STATUS = "dymo/scale/status"
TOPIC_WEIGHT = "dymo/scale/weight"
TOPIC_UNIT = "dymo/scale/unit"

OFFLINE_PAYLOAD = json.dumps({"weight": 0, "status": "Offline"})

running = True
active_buttons = []
GPIO_AVAILABLE = False

try:
    from gpiozero import Button
    GPIO_AVAILABLE = True
except Exception:
    pass


def log(msg):
    print(msg, flush=True)


def signal_handler(sig, frame):
    global running
    log("Stopping...")
    running = False


# --- REPORT PARSING ---

def parse_report(data):
    """Decode a scale report into (status, unit_code, grams), or None.

    Layout: [report id, status, unit, exponent (signed), weight lo, weight hi].
    Some firmware omits the leading report id, shifting everything by one.
    """
    if len(data) >= 6 and data[2] in GRAMS_PER_UNIT:
        base = 1
    elif len(data) >= 5 and data[1] in GRAMS_PER_UNIT:
        base = 0
    else:
        return None

    status = data[base]
    unit_code = data[base + 1]
    exponent = data[base + 2]
    if exponent > 127:
        exponent -= 256
    raw = data[base + 3] | (data[base + 4] << 8)

    grams = round(raw * (10 ** exponent) * GRAMS_PER_UNIT[unit_code], 1)
    if status == 5:
        grams = -abs(grams)
    return status, unit_code, grams


# --- HIDRAW ACCESS ---

def find_scale():
    """Return (name, (major, minor)) of the scale's hidraw node, or None."""
    for path in sorted(glob.glob(os.path.join(SYSFS_HIDRAW, 'hidraw*'))):
        try:
            with open(os.path.join(path, 'device', 'uevent')) as f:
                uevent = f.read()
            with open(os.path.join(path, 'dev')) as f:
                major, minor = f.read().strip().split(':')
        except (OSError, ValueError):
            continue  # device vanished mid-scan
        for line in uevent.splitlines():
            # HID_ID=<bus>:<vendor>:<product>, e.g. 0003:00000922:00008003
            if line.startswith('HID_ID='):
                parts = line[7:].split(':')
                try:
                    if len(parts) == 3 and int(parts[1], 16) == VENDOR_ID:
                        return os.path.basename(path), (int(major), int(minor))
                except ValueError:
                    pass
    return None


def open_scale(name, devnum):
    """Open the hidraw node non-blocking and return its file descriptor.

    Prefers /dev/<name>; if the container's /dev has no (or a stale) node,
    creates our own from the major:minor the kernel reports in sysfs.
    """
    wanted = os.makedev(*devnum)
    path = os.path.join('/dev', name)
    try:
        st = os.stat(path)
        usable = stat.S_ISCHR(st.st_mode) and st.st_rdev == wanted
    except OSError:
        usable = False

    if not usable:
        os.makedirs(NODE_DIR, exist_ok=True)
        path = os.path.join(NODE_DIR, name)
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass
        os.mknod(path, 0o600 | stat.S_IFCHR, wanted)

    return os.open(path, os.O_RDONLY | os.O_NONBLOCK)


def read_latest(fd, timeout):
    """Wait up to `timeout` seconds; return the newest queued report, or None.

    The kernel queues reports, so drain the queue and keep only the last one
    to avoid acting on stale readings. Raises OSError if the device has gone.
    """
    ready, _, _ = select.select([fd], [], [], timeout)
    if not ready:
        return None
    latest = None
    while True:
        try:
            chunk = os.read(fd, 64)
        except BlockingIOError:
            break
        if not chunk:
            raise OSError("hidraw device closed")
        latest = chunk
    return latest


# --- MQTT ---

class Bridge:
    """MQTT wrapper that remembers the last value of every state topic and
    republishes all of it whenever the broker (re)connects, so messages
    dropped during a Wi-Fi/broker outage can't leave Home Assistant stale."""

    def __init__(self):
        self.uuid = os.getenv('BALENA_DEVICE_UUID', 'local')
        self.state = {}
        try:
            self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2,
                                      client_id=f"dymo_{self.uuid[:7]}")
        except AttributeError:  # paho-mqtt 1.x
            self.client = mqtt.Client(client_id=f"dymo_{self.uuid[:7]}")
        if MQTT_USER:
            self.client.username_pw_set(MQTT_USER, MQTT_PASS)
        self.client.will_set(TOPIC_BRIDGE_STATUS, "offline", qos=1, retain=True)
        self.client.reconnect_delay_set(min_delay=1, max_delay=30)
        self.client.on_connect = self.on_connect
        self.client.on_disconnect = self.on_disconnect
        self.client.on_message = self.on_message

    def start(self):
        # connect_async + loop_start retries forever in the background, so a
        # broker that is down (or Wi-Fi not yet up) at boot is not fatal.
        self.client.connect_async(MQTT_BROKER, MQTT_PORT, 60)
        self.client.loop_start()

    def stop(self):
        try:
            self.set_state(TOPIC_SCALE_STATUS, "offline")
            info = self.client.publish(TOPIC_BRIDGE_STATUS, "offline", qos=1, retain=True)
            info.wait_for_publish(timeout=2)
        except Exception:
            pass
        self.client.disconnect()
        self.client.loop_stop()

    def set_state(self, topic, payload):
        """Publish a retained state value and remember it for reconnects."""
        self.state[topic] = payload
        self.client.publish(topic, payload, qos=1, retain=True)

    def publish_event(self, topic, payload):
        self.client.publish(topic, payload, qos=1, retain=False)

    def on_connect(self, client, userdata, flags, rc, properties=None):
        failed = rc.is_failure if hasattr(rc, 'is_failure') else rc != 0
        if failed:
            log(f"MQTT connection refused: {rc}")
            return
        log(f"Connected to MQTT broker {MQTT_BROKER}:{MQTT_PORT}")
        client.subscribe("homeassistant/status")
        self.resync()

    def on_disconnect(self, client, userdata, *args):
        log("MQTT disconnected - will retry")

    def on_message(self, client, userdata, msg):
        if msg.topic == "homeassistant/status" and msg.payload == b"online":
            log("Home Assistant online - resending discovery")
            self.resync()

    def resync(self):
        self.client.publish(TOPIC_BRIDGE_STATUS, "online", qos=1, retain=True)
        self.publish_discovery()
        for topic, payload in list(self.state.items()):
            self.client.publish(topic, payload, qos=1, retain=True)

    def publish_discovery(self):
        uuid = self.uuid
        device_info = {
            "identifiers": [f"dymo_balena_{uuid}"],
            "name": "Dymo M2 Scale",
            "manufacturer": "Dymo",
            "model": "Balena Bridge",
            "sw_version": "3.0",
        }
        scale_availability = {
            "availability": [{"topic": TOPIC_BRIDGE_STATUS}, {"topic": TOPIC_SCALE_STATUS}],
            "availability_mode": "all",
        }
        configs = {
            f"homeassistant/binary_sensor/dymo_bridge_{uuid}/config": {
                "name": "Dymo Bridge Status",
                "state_topic": TOPIC_BRIDGE_STATUS,
                "unique_id": f"dymo_bridge_{uuid}",
                "device_class": "connectivity",
                "payload_on": "online",
                "payload_off": "offline",
            },
            f"homeassistant/sensor/dymo_weight_{uuid}/config": {
                "name": "Shipping Scale",
                "state_topic": TOPIC_WEIGHT,
                **scale_availability,
                "unit_of_measurement": "g",
                "state_class": "measurement",
                "icon": "mdi:scale-balance",
                "unique_id": f"dymo_scale_{uuid}",
                "value_template": "{{ value_json.weight }}",
                "json_attributes_topic": TOPIC_WEIGHT,
            },
            f"homeassistant/sensor/dymo_unit_text_{uuid}/config": {
                "name": "Unit",
                "state_topic": TOPIC_UNIT,
                **scale_availability,
                "icon": "mdi:ruler-square",
                "unique_id": f"dymo_unit_text_{uuid}",
            },
            f"homeassistant/sensor/dymo_status_text_{uuid}/config": {
                "name": "Status",
                "state_topic": TOPIC_WEIGHT,
                "availability": [{"topic": TOPIC_BRIDGE_STATUS}],
                "availability_mode": "all",
                "icon": "mdi:information-outline",
                "unique_id": f"dymo_status_text_{uuid}",
                "value_template": "{{ value_json.status }}",
            },
        }
        if GPIO_AVAILABLE and ENABLE_BUTTONS:
            for pin, name in BUTTON_MAP.items():
                safe_id = name.lower().replace(" ", "_")
                configs[f"homeassistant/binary_sensor/dymo_btn_{safe_id}_{uuid}/config"] = {
                    "name": f"Dymo {name}",
                    "state_topic": f"dymo/scale/button/{safe_id}",
                    "unique_id": f"dymo_btn_{pin}_{uuid}",
                    "availability_topic": TOPIC_BRIDGE_STATUS,
                    "device_class": "connectivity",
                    "payload_on": "ON",
                    "payload_off": "OFF",
                }
        for topic, payload in configs.items():
            payload["device"] = device_info
            self.client.publish(topic, json.dumps(payload), qos=1, retain=True)


# --- GPIO ---

def setup_buttons(bridge):
    if not GPIO_AVAILABLE or not ENABLE_BUTTONS:
        return
    log("Initializing buttons...")

    def handler(payload):
        def callback(btn):
            name = BUTTON_MAP.get(btn.pin.number, f"Button {btn.pin.number}")
            safe_id = name.lower().replace(" ", "_")
            bridge.publish_event(f"dymo/scale/button/{safe_id}", payload)
        return callback

    for pin in BUTTON_MAP:
        try:
            btn = Button(pin, pull_up=True, bounce_time=BUTTON_DEBOUNCE)
            btn.when_pressed = handler("ON")
            btn.when_released = handler("OFF")
            active_buttons.append(btn)
        except Exception as e:
            log(f"Error setting up GPIO {pin}: {e}")


# --- SCALE STATE MACHINE ---

class ScaleMonitor:
    """Turns a stream of reports (and silences) into MQTT state."""

    def __init__(self, bridge, now=time.monotonic):
        self.bridge = bridge
        self.now = now
        self.online = False
        self.last = None            # (grams, status) last published
        self.last_unit = None
        self.zero_motion_start = None

    def go_offline(self, reason, soft=False):
        if self.online:
            log(f"{reason} - Status: Offline")
        # Published unconditionally the first time so a stale retained
        # "online" from a previous run is always corrected at start-up.
        if self.online or self.last != "offline":
            self.bridge.set_state(TOPIC_WEIGHT, OFFLINE_PAYLOAD)
            self.bridge.set_state(TOPIC_SCALE_STATUS, "offline")
        self.online = False
        self.last = "offline"
        self.last_unit = None
        if not soft:
            # Keep the idle timer through a soft-off, otherwise the next idle
            # report would restart it and flap the scale back online.
            self.zero_motion_start = None

    def handle_report(self, data):
        """Process one raw report. Returns False if it could not be decoded."""
        parsed = parse_report(data)
        if parsed is None:
            return False
        status, unit_code, grams = parsed

        # Soft-off: the scale reports 0 g "In Motion" indefinitely once its
        # display has gone to sleep while the USB side is still alive.
        if grams == 0 and status == 3:
            if self.zero_motion_start is None:
                self.zero_motion_start = self.now()
            if self.now() - self.zero_motion_start > DATA_TIMEOUT:
                self.go_offline(f"Scale soft off (0g In Motion > {DATA_TIMEOUT}s)", soft=True)
                return True
        else:
            self.zero_motion_start = None

        if not self.online:
            log("Scale active - Status: Online")
            self.bridge.set_state(TOPIC_SCALE_STATUS, "online")
            self.online = True

        if (grams, status) != self.last:
            status_text = STATUS_MAP.get(status, f"Unknown ({status})")
            log(f"Weight: {grams}g (Status: {status_text})")
            self.bridge.set_state(TOPIC_WEIGHT, json.dumps({"weight": grams, "status": status_text}))
            self.last = (grams, status)

        if unit_code != self.last_unit:
            self.bridge.set_state(TOPIC_UNIT, UNIT_MAP.get(unit_code, "unknown"))
            self.last_unit = unit_code
        return True


def main():
    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)

    log("Starting Dymo Balena Bridge...")
    bridge = Bridge()
    bridge.start()
    setup_buttons(bridge)

    monitor = ScaleMonitor(bridge)
    monitor.go_offline("Startup")

    fd = None
    last_report = 0.0
    scans = 0
    bad_reports = 0
    announced = False

    def close():
        nonlocal fd
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
            fd = None

    while running:
        try:
            if fd is None:
                found = find_scale()
                if found is None:
                    monitor.go_offline("Scale disconnected")
                    announced = False
                    if scans % 300 == 0:
                        log("Waiting for scale to power on...")
                    scans += 1
                    time.sleep(SCAN_INTERVAL)
                    continue
                fd = open_scale(*found)
                if not announced:
                    log(f"Scale found on {found[0]}")
                    announced = True
                last_report = time.monotonic()
                scans = 0

            data = read_latest(fd, 1.0)
            if data is not None:
                last_report = time.monotonic()
                if not monitor.handle_report(data):
                    bad_reports += 1
                    if bad_reports <= 5:
                        log(f"Unrecognised report: {data.hex()}")
            elif time.monotonic() - last_report > DATA_TIMEOUT:
                # Silent but still enumerated: report offline and keep
                # waiting on the same handle. Do NOT close and reopen here:
                # every close/open stops and restarts the kernel's polling
                # of the scale, and doing that every few seconds for days
                # is needless churn on the Pi's fragile USB host controller.
                monitor.go_offline("Scale data timeout")
        except OSError as e:
            # Normal when the scale powers off: the hidraw node goes away.
            if monitor.online:
                log(f"Scale read failed: {e}")
            monitor.go_offline("Scale disconnected")
            close()
            time.sleep(SCAN_INTERVAL)

    close()
    bridge.stop()


if __name__ == "__main__":
    main()
