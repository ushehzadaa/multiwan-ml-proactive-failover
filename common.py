"""Shared settings, paths and feature engineering for the real 2-WAN ML failover demo."""
import json
import math
import os
from collections import deque

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = os.path.join(BASE_DIR, "wan_config.json")
DATA_FILE = os.path.join(BASE_DIR, "data", "telemetry_real.csv")
MODEL_FILE = os.path.join(BASE_DIR, "model", "live_wan_model_real.joblib")
RESULTS_DIR = os.path.join(BASE_DIR, "results_real")

# Timing (seconds)
TICK_SECONDS = 1.0          # one telemetry sample per link per second
HORIZON_SECONDS = 10        # label = "primary outage starts within the next 10 s"
ALERT_CONSECUTIVE = 2       # proactive switch needs 2 consecutive high-risk ticks
REACTIVE_FAILS = 2          # reactive switch after 2 consecutive failed user requests
FAILBACK_SECONDS = 10       # return to primary after 10 s of clean primary pings
HISTORY = 30                # ticks kept for features
WARMUP_TICKS = 15           # no proactive decision until 15 s of history exist

FEATURES = [
    "p_lat_last", "p_lat_mean5", "p_lat_std5", "p_lat_slope10", "p_lat_ratio",
    "p_jitter5", "p_loss5", "p_loss15", "b_lat_mean5", "b_loss5",
]


def load_config():
    if not os.path.exists(CONFIG_FILE):
        raise SystemExit("wan_config.json not found. Run ./real_1_setup.sh first.")
    with open(CONFIG_FILE) as f:
        return json.load(f)


def ensure_dirs():
    for d in (os.path.dirname(DATA_FILE), os.path.dirname(MODEL_FILE), RESULTS_DIR):
        os.makedirs(d, exist_ok=True)


def _mean(v):
    return sum(v) / len(v) if v else 0.0


def _std(v):
    if len(v) < 2:
        return 0.0
    m = _mean(v)
    return math.sqrt(sum((x - m) ** 2 for x in v) / (len(v) - 1))


def _slope(pairs):
    """Least-squares slope (ms per tick) of (index, latency) pairs."""
    if len(pairs) < 3:
        return 0.0
    xs = [p[0] for p in pairs]
    ys = [p[1] for p in pairs]
    mx, my = _mean(xs), _mean(ys)
    den = sum((x - mx) ** 2 for x in xs)
    return 0.0 if den == 0 else sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / den


class LinkHistory:
    """Rolling window of ping results for one WAN link (latency in ms or None if lost)."""

    def __init__(self, size=HISTORY):
        self.lat = deque(maxlen=size)

    def add(self, latency_ms):
        self.lat.append(latency_ms)

    def last(self, n):
        return list(self.lat)[-n:]

    def ok_lats(self, n):
        return [x for x in self.last(n) if x is not None]

    def loss(self, n):
        w = self.last(n)
        return 0.0 if not w else sum(1 for x in w if x is None) / len(w)

    def all_ok(self, n):
        w = self.last(n)
        return len(w) >= n and all(x is not None for x in w)


def compute_features(p: LinkHistory, b: LinkHistory):
    ok5 = p.ok_lats(5)
    ok_all = p.ok_lats(HISTORY)
    last_ok = ok_all[-1] if ok_all else 0.0
    base = sorted(ok_all)[len(ok_all) // 2] if ok_all else 0.0   # rolling median = baseline
    mean5 = _mean(ok5) if ok5 else last_ok
    w10 = p.last(10)
    pairs = [(i, x) for i, x in enumerate(w10) if x is not None]
    diffs = [abs(a - c) for a, c in zip(ok5, ok5[1:])]
    b5 = b.ok_lats(5)
    return {
        "p_lat_last": last_ok,
        "p_lat_mean5": mean5,
        "p_lat_std5": _std(ok5),
        "p_lat_slope10": _slope(pairs),
        "p_lat_ratio": (mean5 / base) if base > 0 else 1.0,
        "p_jitter5": _mean(diffs),
        "p_loss5": p.loss(5),
        "p_loss15": p.loss(15),
        "b_lat_mean5": _mean(b5),
        "b_loss5": b.loss(5),
    }
