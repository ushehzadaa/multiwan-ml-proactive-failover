"""Fault scenarios and the live control loop (collect / reactive / proactive)."""
import random
import time

import joblib
import pandas as pd

from collections import deque

from common import (ALERT_CONSECUTIVE, FAILBACK_SECONDS, FEATURES, HORIZON_SECONDS,
                    REACTIVE_FAILS, TICK_SECONDS, WARMUP_TICKS, LinkHistory, compute_features)

SCENARIOS = ("gradual_outage", "sudden_outage", "temp_degradation", "healthy")
MODES = ("collect", "reactive", "proactive")


class Scenario:
    """Time-based fault plan for the PRIMARY WAN. Ground truth for labels."""

    def __init__(self, kind, seed):
        if kind not in SCENARIOS:
            raise ValueError(kind)
        self.kind, self.seed = kind, seed
        r = random.Random(seed)
        self.outage_start = None
        self.outage_end = None
        self.deg_start = self.deg_peak = self.deg_end = None
        self.peak = {}
        if kind == "gradual_outage":
            self.deg_start = r.uniform(15, 22)
            self.deg_peak = self.deg_start + r.uniform(15, 25)
            self.outage_start = self.deg_peak
            self.outage_end = self.outage_start + r.uniform(12, 18)
            self.peak = dict(delay_ms=r.uniform(150, 350), jitter_ms=r.uniform(20, 60), loss=r.uniform(0.05, 0.20))
            self.duration = self.outage_end + 15
        elif kind == "sudden_outage":
            self.outage_start = r.uniform(20, 30)
            self.outage_end = self.outage_start + r.uniform(12, 18)
            self.duration = self.outage_end + 15
        elif kind == "temp_degradation":
            self.deg_start = r.uniform(15, 22)
            self.deg_peak = self.deg_start + r.uniform(10, 15)
            self.deg_end = self.deg_peak + 5 + r.uniform(8, 12)
            self.peak = dict(delay_ms=r.uniform(100, 250), jitter_ms=r.uniform(15, 40), loss=r.uniform(0.0, 0.08))
            self.duration = self.deg_end + 12
        else:
            self.duration = 45.0

    def state_at(self, t):
        """Impairment on the primary at time t (seconds since run start)."""
        if self.outage_start is not None and self.outage_start <= t < self.outage_end:
            return {"phase": "outage", "down": True}
        if self.deg_start is not None and t >= self.deg_start:
            if self.kind == "gradual_outage" and t < self.outage_start:
                f = (t - self.deg_start) / (self.deg_peak - self.deg_start)
            elif self.kind == "temp_degradation" and t < self.deg_end:
                if t < self.deg_peak:
                    f = (t - self.deg_start) / (self.deg_peak - self.deg_start)
                elif t < self.deg_peak + 5:
                    f = 1.0
                else:
                    f = 1 - (t - self.deg_peak - 5) / (self.deg_end - self.deg_peak - 5)
            else:
                return {"phase": "recovered"}
            f = max(0.0, min(1.0, f))
            return {"phase": "degrading", "delay_ms": round(self.peak["delay_ms"] * f),
                    "jitter_ms": round(self.peak["jitter_ms"] * f), "loss": round(self.peak["loss"] * f, 3)}
        if self.outage_end is not None and t >= self.outage_end:
            return {"phase": "recovered"}
        return {"phase": "healthy"}

    def label_at(self, t):
        """1 if a primary outage starts within the next HORIZON_SECONDS."""
        return int(self.outage_start is not None and 0 < self.outage_start - t <= HORIZON_SECONDS)


def load_bundle(path):
    try:
        return joblib.load(path)
    except Exception as e:  # missing file or sklearn version mismatch -> retrain
        print(f"[model] could not load {path}: {e}")
        return None


class LiveRun:
    def __init__(self, wan, mode, scenario, seed, bundle=None, on_tick=None, log=print, run_id=0):
        if mode not in MODES:
            raise ValueError(mode)
        if mode == "proactive" and bundle is None:
            raise ValueError("proactive mode needs a trained model (run train.py)")
        self.wan, self.mode, self.bundle = wan, mode, bundle
        self.sc = Scenario(scenario, seed)
        self.on_tick, self.log, self.run_id = on_tick, log, run_id
        self.rows, self.events = [], []
        self.requests = self.failed = 0

    def _event(self, t, kind, msg):
        self.events.append({"t": round(t, 1), "event": kind, "detail": msg})
        self.log(f"  t={t:5.1f}s  {kind:<16} {msg}")

    def _switch(self, t, to, reason):
        self.wan.switch(to)
        self._event(t, f"switch->{to}", reason)

    def run(self):
        wan, sc = self.wan, self.sc
        ph, bh = LinkHistory(), LinkHistory()
        thr = self.bundle["threshold"] if self.bundle else None
        model = self.bundle["model"] if self.bundle else None
        wan.reset()
        active = "primary"
        consec_risk = consec_fail = clean_primary = 0
        last_state = None
        pending = deque()          # user requests in flight (one started every tick)
        t0 = time.monotonic()
        k = 0
        try:
            while True:
                tick_start = t0 + k * TICK_SECONDS
                now = time.monotonic()
                if tick_start > now:
                    time.sleep(tick_start - now)
                t = time.monotonic() - t0
                if t >= sc.duration:
                    break
                st = sc.state_at(t)
                imp = {x: st.get(x) for x in ("down", "delay_ms", "jitter_ms", "loss") if st.get(x)}
                if imp != last_state:
                    wan.impair("primary", imp)
                    if last_state is None or st["phase"] != getattr(self, "_phase", None):
                        self._event(t, "fault:" + st["phase"], str(imp) if imp else "primary clean")
                    self._phase = st["phase"]
                    last_state = imp
                pending.append(wan.submit_probe())
                p_lat, b_lat = wan.measure_pings()
                done = []
                while pending and pending[0].done():
                    done.append(pending.popleft().result())
                for ok, _ in done:
                    self.requests += 1
                    self.failed += 0 if ok else 1
                    consec_fail = 0 if ok else consec_fail + 1
                http_ok = int(all(ok for ok, _ in done)) if done else None
                http_ms = max((ms for ok, ms in done if ok), default=None)
                ph.add(p_lat)
                bh.add(b_lat)
                feats = compute_features(ph, bh)
                risk = None
                if model is not None:
                    risk = float(model.predict_proba(pd.DataFrame([feats])[FEATURES])[0, 1])

                # ---- decisions -------------------------------------------------
                clean_primary = clean_primary + 1 if p_lat is not None else 0
                if self.mode != "collect":
                    if active == "primary":
                        if self.mode == "proactive" and len(self.rows) >= WARMUP_TICKS:
                            consec_risk = consec_risk + 1 if risk >= thr else 0
                            if consec_risk >= ALERT_CONSECUTIVE and bh.all_ok(3):
                                self._switch(t, "backup", f"ML risk {risk:.2f} >= {thr:.2f} (proactive)")
                                active, consec_risk, clean_primary = "backup", 0, 0
                        if active == "primary" and consec_fail >= REACTIVE_FAILS:
                            self._switch(t, "backup", f"{consec_fail} failed user requests (reactive)")
                            active, clean_primary = "backup", 0
                    elif active == "backup":
                        calm = (risk is None or risk < thr) and feats["p_lat_ratio"] < 1.3
                        if clean_primary >= FAILBACK_SECONDS / TICK_SECONDS and calm:
                            self._switch(t, "primary", f"primary clean for {FAILBACK_SECONDS}s (failback)")
                            active = "primary"

                row = {"run_id": self.run_id, "mode": self.mode, "scenario": sc.kind, "seed": sc.seed,
                       "t": round(t, 2), "phase": st["phase"], "label": sc.label_at(t),
                       "p_lat": p_lat, "b_lat": b_lat, "http_ok": http_ok, "http_ms": http_ms,
                       "active": active, "risk": risk, **feats}
                self.rows.append(row)
                if self.on_tick:
                    self.on_tick(row, self)
                k += 1
                # skip ticks we already missed (slow ping) instead of bursting
                k = max(k, int((time.monotonic() - t0) / TICK_SECONDS))
            for f in pending:                      # finish requests still in flight
                ok, _ = f.result()
                self.requests += 1
                self.failed += 0 if ok else 1
        finally:
            wan.clear_impairments()
        return self.summary()

    def summary(self):
        sc = self.sc
        sw = [e for e in self.events if e["event"].startswith("switch->")]
        first = next((e for e in sw if e["event"] == "switch->backup"), None)
        pro = next((e for e in sw if "proactive" in e["detail"]), None)
        lead, false_switch = None, 0
        if pro is not None:
            ts = pro["t"]
            if sc.outage_start is not None and ts <= sc.outage_start:
                back_before = any(e["event"] == "switch->primary" and ts < e["t"] < sc.outage_start for e in sw)
                if not back_before and ts >= sc.outage_start - 2 * HORIZON_SECONDS:
                    lead = round(sc.outage_start - ts, 1)
            if lead is None and (sc.outage_start is None or ts < sc.outage_start):
                false_switch = 1          # switched although no outage followed soon
        return {"run_id": self.run_id, "mode": self.mode, "scenario": sc.kind, "seed": sc.seed,
                "duration_s": round(sc.duration, 1), "ticks": len(self.rows),
                "requests": self.requests, "failed_requests": self.failed,
                "downtime_s": round(self.failed * TICK_SECONDS, 1),
                "availability": round(1 - self.failed / max(self.requests, 1), 4),
                "first_switch_t": first["t"] if first else None,
                "outage_start": round(sc.outage_start, 1) if sc.outage_start else None,
                "proactive_switch": int(lead is not None), "lead_time_s": lead,
                "false_switch": false_switch, "switches": len(sw)}
