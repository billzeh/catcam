#!/usr/bin/env python3
"""CatCam: watch the cats' food dish and report visits to Home Assistant over MQTT.

A visit starts on the first PIR trigger and ends after VISIT_TIMEOUT seconds with
no motion. A snapshot is taken when a visit starts and every SNAPSHOT_INTERVAL
seconds during it. When it ends, the best frame and a summary of the visit are
published as separate images, so they stay put until the next visit. Entities are
created in Home Assistant via MQTT discovery.

All settings come from environment variables (see catcam.env.example).
"""

import io
import json
import logging
import os
import signal
import threading
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path

import paho.mqtt.client as mqtt
from gpiozero import MotionSensor

from frames import VisitBuffer, contact_sheet, thumbnail

log = logging.getLogger("catcam")


# --- Configuration ----------------------------------------------------------

def env(name, default=None, cast=str):
    value = os.environ.get(name)
    if value is None or value == "":
        if default is None:
            raise SystemExit(f"Missing required setting {name} (see catcam.env.example)")
        return default
    return cast(value)


MQTT_HOST = env("MQTT_HOST")
MQTT_PORT = env("MQTT_PORT", 1883, int)
MQTT_USER = env("MQTT_USER", "")
MQTT_PASSWORD = env("MQTT_PASSWORD", "")
DISCOVERY_PREFIX = env("DISCOVERY_PREFIX", "homeassistant")
DEVICE_ID = env("DEVICE_ID", "catcam")

PIR_GPIO = env("PIR_GPIO", 17, int)
VISIT_TIMEOUT = env("VISIT_TIMEOUT", 30, float)      # s without motion that ends a visit
WARMUP = env("WARMUP", 60, float)                    # s after boot to ignore the PIR
SNAPSHOT_INTERVAL = env("SNAPSHOT_INTERVAL", 3, float)  # s between snapshots in a visit; 0 = first only
IDLE_INTERVAL = env("IDLE_INTERVAL", 60, float)      # s between empty-dish reference frames
VISIT_FRAMES = env("VISIT_FRAMES", 60, int)          # max frames held in memory per visit
SNAPSHOT_SIZE = tuple(int(x) for x in env("SNAPSHOT_SIZE", "1296x972").lower().split("x"))
SNAPSHOT_DIR = env("SNAPSHOT_DIR", "")               # also save JPEGs here; empty = don't
SNAPSHOT_KEEP = env("SNAPSHOT_KEEP", 500, int)       # max JPEGs kept in SNAPSHOT_DIR

BASE = DEVICE_ID
T_STATUS = f"{BASE}/status"
T_VISIT = f"{BASE}/visit"
T_SNAPSHOT = f"{BASE}/snapshot"
T_VISITOR = f"{BASE}/visitor"
T_SUMMARY = f"{BASE}/summary"
T_LAST_VISIT = f"{BASE}/last_visit"
T_HA_STATUS = f"{DISCOVERY_PREFIX}/status"


# --- Camera -----------------------------------------------------------------

class Camera:
    """Keeps the camera running so a snapshot is quick and correctly exposed.

    If no camera is found, the script keeps running without snapshots.
    """

    def __init__(self):
        self.cam = None
        try:
            from picamera2 import Picamera2
            self.cam = Picamera2()
            self.cam.configure(self.cam.create_still_configuration(main={"size": SNAPSHOT_SIZE}))
            self.cam.start()
            log.info("Camera started at %dx%d", *SNAPSHOT_SIZE)
        except Exception:
            log.exception("Camera unavailable; continuing without snapshots")
            self.cam = None

    def jpeg(self):
        if self.cam is None:
            return None
        try:
            buf = io.BytesIO()
            self.cam.capture_file(buf, format="jpeg")
            return buf.getvalue()
        except Exception:
            log.exception("Snapshot failed")
            return None

    def close(self):
        if self.cam is not None:
            self.cam.close()


class SnapshotStore:
    """Optionally keeps JPEGs in SNAPSHOT_DIR, pruned to the newest SNAPSHOT_KEEP.

    Disk errors are logged and never stop the service.
    """

    def __init__(self):
        self.folder = None
        if not SNAPSHOT_DIR:
            return
        try:
            folder = Path(SNAPSHOT_DIR)
            folder.mkdir(parents=True, exist_ok=True)
            # UTC names sort in time order, even across the DST fall-back hour.
            self.files = deque(sorted(folder.glob("*.jpg")))
            self.folder = folder
            log.info("Saving snapshots to %s", folder)
        except OSError:
            log.exception("Can't use SNAPSHOT_DIR %s; not saving snapshots", SNAPSHOT_DIR)

    def save(self, data):
        if self.folder is None:
            return
        name = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ.jpg")
        try:
            path = self.folder / name
            path.write_bytes(data)
            self.files.append(path)
            while SNAPSHOT_KEEP > 0 and len(self.files) > SNAPSHOT_KEEP:
                self.files.popleft().unlink(missing_ok=True)
        except OSError:
            log.exception("Failed to save snapshot %s", name)


# --- MQTT / Home Assistant --------------------------------------------------

DEVICE = {
    "identifiers": [DEVICE_ID],
    "name": "CatCam",
    "model": "Raspberry Pi 3 B+ food dish monitor",
    "manufacturer": "DIY",
}


def discovery_configs():
    common = {"availability_topic": T_STATUS, "device": DEVICE}
    return {
        f"{DISCOVERY_PREFIX}/binary_sensor/{DEVICE_ID}/visit/config": {
            **common,
            "name": "Cat at dish",
            "unique_id": f"{DEVICE_ID}_visit",
            "state_topic": T_VISIT,
            "device_class": "occupancy",
        },
        f"{DISCOVERY_PREFIX}/camera/{DEVICE_ID}/snapshot/config": {
            **common,
            "name": "Snapshot",
            "unique_id": f"{DEVICE_ID}_snapshot",
            "topic": T_SNAPSHOT,
        },
        f"{DISCOVERY_PREFIX}/camera/{DEVICE_ID}/visitor/config": {
            **common,
            "name": "Last visitor",
            "unique_id": f"{DEVICE_ID}_visitor",
            "topic": T_VISITOR,
        },
        f"{DISCOVERY_PREFIX}/camera/{DEVICE_ID}/summary/config": {
            **common,
            "name": "Last visit summary",
            "unique_id": f"{DEVICE_ID}_summary",
            "topic": T_SUMMARY,
        },
        f"{DISCOVERY_PREFIX}/sensor/{DEVICE_ID}/last_visit_start/config": {
            **common,
            "name": "Last visit",
            "unique_id": f"{DEVICE_ID}_last_visit_start",
            "state_topic": T_LAST_VISIT,
            "value_template": "{{ value_json.start }}",
            "device_class": "timestamp",
        },
        f"{DISCOVERY_PREFIX}/sensor/{DEVICE_ID}/last_visit_duration/config": {
            **common,
            "name": "Last visit duration",
            "unique_id": f"{DEVICE_ID}_last_visit_duration",
            "state_topic": T_LAST_VISIT,
            "value_template": "{{ value_json.duration_s }}",
            "device_class": "duration",
            "unit_of_measurement": "s",
            "state_class": "measurement",
        },
    }


class Publisher:
    def __init__(self):
        # announce() runs on paho's network thread; the lock keeps it from
        # interleaving with the main thread's state and snapshot publishes.
        self.lock = threading.Lock()
        self.visit_on = False
        self.unsent = {}  # topic -> newest payload, while offline
        self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=DEVICE_ID)
        if MQTT_USER:
            self.client.username_pw_set(MQTT_USER, MQTT_PASSWORD)
        self.client.will_set(T_STATUS, "offline", qos=1, retain=True)
        self.client.reconnect_delay_set(min_delay=1, max_delay=60)
        self.client.on_connect = self.on_connect
        self.client.on_disconnect = self.on_disconnect
        self.client.on_message = self.on_message

    def start(self):
        # connect_async + loop_start keeps retrying until the broker is reachable.
        self.client.connect_async(MQTT_HOST, MQTT_PORT, keepalive=60)
        self.client.loop_start()

    def on_connect(self, client, userdata, flags, reason_code, properties):
        if reason_code.is_failure:
            log.error("MQTT connect refused: %s", reason_code)
            return
        log.info("Connected to MQTT broker %s:%d", MQTT_HOST, MQTT_PORT)
        client.subscribe(T_HA_STATUS)
        self.announce()

    def on_disconnect(self, client, userdata, flags, reason_code, properties):
        log.warning("MQTT disconnected: %s", reason_code)

    def on_message(self, client, userdata, msg):
        # Home Assistant restarted: re-send discovery and current state.
        if msg.topic == T_HA_STATUS and msg.payload == b"online":
            log.info("Home Assistant came online; re-announcing")
            self.announce()

    def announce(self):
        for topic, config in discovery_configs().items():
            self.client.publish(topic, json.dumps(config), qos=1, retain=True)
        self.client.publish(T_STATUS, "online", qos=1, retain=True)
        with self.lock:
            self.client.publish(T_VISIT, "ON" if self.visit_on else "OFF", qos=1, retain=True)
            if self.unsent:
                log.info("Sending updates from while offline")
            for topic, payload in self.unsent.items():
                self.client.publish(topic, payload, qos=1, retain=True)
            self.unsent.clear()

    def visit(self, on):
        with self.lock:
            self.visit_on = on
            self.client.publish(T_VISIT, "ON" if on else "OFF", qos=1, retain=True)

    def latest(self, topic, payload):
        # Only the newest value matters, so while offline keep just the latest
        # one per topic and send it on reconnect, rather than queueing them all.
        with self.lock:
            if self.client.is_connected():
                self.unsent.pop(topic, None)  # superseded
                self.client.publish(topic, payload, qos=1, retain=True)
            else:
                if not self.unsent:
                    log.warning("MQTT offline; will send the latest updates on reconnect")
                # Re-insert at the end, so last_visit still follows its images.
                self.unsent.pop(topic, None)
                self.unsent[topic] = payload

    def last_visit(self, start, duration_s, has_images):
        payload = {
            "start": start.isoformat(timespec="seconds"),
            "duration_s": duration_s,
            "has_images": has_images,
        }
        self.latest(T_LAST_VISIT, json.dumps(payload))

    def stop(self):
        # If we can't say goodbye, the broker's last-will message sets "offline" anyway.
        if self.client.is_connected():
            try:
                self.client.publish(T_STATUS, "offline", qos=1, retain=True).wait_for_publish(5)
            except (RuntimeError, ValueError):
                pass
        self.client.disconnect()
        self.client.loop_stop()


# --- Main loop --------------------------------------------------------------

def seconds_since_boot():
    with open("/proc/uptime") as f:
        return float(f.read().split()[0])


TIMESYNC_FLAG = Path("/run/systemd/timesync/synchronized")
TIMESYNC_MAX_WAIT = 120


def wait_for_clock(stop):
    """The Pi has no RTC: after a power cut the clock is wrong until NTP syncs.

    Wait (up to TIMESYNC_MAX_WAIT s) so visit timestamps are right, but carry on
    without sync so the service still works when the internet is down.
    systemd-timesyncd creates TIMESYNC_FLAG once the clock is synchronized.
    """
    if TIMESYNC_FLAG.exists() or not TIMESYNC_FLAG.parent.exists():
        return
    log.info("Waiting up to %d s for the clock to sync", TIMESYNC_MAX_WAIT)
    deadline = time.monotonic() + TIMESYNC_MAX_WAIT
    while not TIMESYNC_FLAG.exists() and time.monotonic() < deadline:
        if stop.wait(1):
            return
    if TIMESYNC_FLAG.exists():
        log.info("Clock synchronized")
    else:
        log.warning("Clock not synchronized; visit times may be wrong until it is")


def main():
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())

    pub = Publisher()
    pub.start()
    camera = Camera()
    store = SnapshotStore()
    pir = MotionSensor(PIR_GPIO)

    # Runs during the PIR warm-up, so it usually adds no delay.
    wait_for_clock(stop)

    # Only wait out the PIR warm-up if we're starting soon after boot.
    warmup_left = WARMUP - seconds_since_boot()
    if warmup_left > 0:
        log.info("Waiting %.0f s for the PIR to settle", warmup_left)
        stop.wait(warmup_left)
    log.info("Watching GPIO%d", PIR_GPIO)

    visit_start = None        # wall-clock time the visit started
    visit_start_mono = 0.0
    last_motion = 0.0
    last_snap = 0.0
    last_idle = float("-inf")
    idle_thumb = None         # the scene before the visit, normally an empty dish
    frames = None

    def take_snapshot():
        nonlocal last_snap
        last_snap = time.monotonic()
        data = camera.jpeg()
        if data:
            pub.latest(T_SNAPSHOT, data)
            store.save(data)
            try:
                frames.add(last_snap, datetime.now().astimezone(), data)
            except Exception:
                log.exception("Failed to buffer frame")

    def update_idle_thumb():
        nonlocal last_idle, idle_thumb
        last_idle = time.monotonic()
        data = camera.jpeg()
        if data:
            try:
                idle_thumb = thumbnail(data)
            except Exception:
                log.exception("Failed to process idle frame")

    def publish_visit_images():
        try:
            best, summary = frames.choose(last_motion, idle_thumb)
            if best is None:
                return False
            sheet = contact_sheet(summary)
        except Exception:
            log.exception("Failed to choose visit images")
            return False
        pub.latest(T_VISITOR, best.jpeg)
        pub.latest(T_SUMMARY, sheet)
        return True

    def end_visit():
        nonlocal visit_start, frames, last_idle
        duration = round(last_motion - visit_start_mono)
        log.info("Visit ended after %d s", duration)
        pub.visit(False)
        # Images first: Home Assistant archives them when last_visit arrives.
        has_images = publish_visit_images()
        pub.last_visit(visit_start, duration, has_images)
        visit_start = None
        frames = None
        last_idle = float("-inf")  # refresh the reference straight away

    try:
        while not stop.is_set():
            now = time.monotonic()
            if pir.motion_detected:
                last_motion = now
                if visit_start is None:
                    visit_start = datetime.now().astimezone()
                    visit_start_mono = now
                    frames = VisitBuffer(VISIT_FRAMES)
                    log.info("Visit started")
                    pub.visit(True)
                    take_snapshot()
            if visit_start is not None:
                if now - last_motion >= VISIT_TIMEOUT:
                    end_visit()
                elif SNAPSHOT_INTERVAL > 0 and now - last_snap >= SNAPSHOT_INTERVAL:
                    take_snapshot()
            elif now - last_idle >= IDLE_INTERVAL:
                update_idle_thumb()
            stop.wait(0.25)
    finally:
        log.info("Shutting down")
        if visit_start is not None:
            end_visit()
        pub.stop()
        camera.close()
        pir.close()


if __name__ == "__main__":
    main()
