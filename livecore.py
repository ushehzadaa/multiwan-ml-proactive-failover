"""Shared paths and helpers for the continuous live mode (daemon + dashboard)."""
import json
import os
import time

from common import BASE_DIR

LIVE_DIR = os.path.join(BASE_DIR, "live")
CMD_DIR = os.path.join(LIVE_DIR, "cmd")
STATUS_FILE = os.path.join(LIVE_DIR, "status.json")
STREAM_FILE = os.path.join(LIVE_DIR, "live_stream.csv")      # one row per second, forever
FAULTS_FILE = os.path.join(LIVE_DIR, "live_faults.csv")      # one row per injected fault (the "record")
EVENTS_FILE = os.path.join(LIVE_DIR, "live_events.csv")
MODELS_FILE = os.path.join(LIVE_DIR, "model_versions.csv")
SETTINGS_FILE = os.path.join(LIVE_DIR, "settings.json")
PID_FILE = os.path.join(LIVE_DIR, "daemon.pid")
NATURAL_FILE = os.path.join(LIVE_DIR, "natural_outages.csv")   # real outages seen without injection
ALARMS_FILE = os.path.join(LIVE_DIR, "natural_alarms.csv")      # ML alarms outside injected faults
SHADOW_FILE = os.path.join(LIVE_DIR, "shadow_stats.json")       # monitoring time without injection
CURRENT_MODEL = os.path.join(BASE_DIR, "model", "live_current.joblib")

FAULT_KINDS = ("gradual_outage", "sudden_outage", "temp_degradation")
GRACE_SECONDS = 15        # a fault's record also covers 15 s after restore (failback, late failures)


def ensure_live_dirs():
    os.makedirs(CMD_DIR, exist_ok=True)


def write_json_atomic(path, data):
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, default=str)
    os.replace(tmp, path)


def send_command(cmd):
    """Used by the dashboard: drop a command file for the daemon."""
    ensure_live_dirs()
    name = f"{time.time():.6f}_{os.getpid()}.json"
    write_json_atomic(os.path.join(CMD_DIR, name), cmd)


def read_json(path, default=None):
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return default
