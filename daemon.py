"""Continuous live mode for the real 2-WAN testbed.

Runs forever (until Ctrl+C / SIGTERM):
  * every second: ping both WANs, one user request, features, ML risk, failover decision
  * faults are injected on demand from the dashboard (type, degradation time, outage time,
    optional start delay) and the Fiber link is restored automatically when the outage ends
  * every fault is recorded in live/live_faults.csv (switch type, lead time, failed requests)
  * after each fault the model is retrained on the 30 base runs + all live faults; the new
    model replaces the current one only if it is not worse on the held-out base test runs
"""
import csv
import glob
import os
import signal
import sys
import threading
import time
from collections import deque
from datetime import datetime

import joblib
import pandas as pd

from common import (ALERT_CONSECUTIVE, DATA_FILE, FAILBACK_SECONDS, FEATURES, HORIZON_SECONDS,
                    MODEL_FILE, REACTIVE_FAILS, TICK_SECONDS, WARMUP_TICKS, LinkHistory,
                    compute_features, ensure_dirs)
from livecore import (ALARMS_FILE, NATURAL_FILE, SHADOW_FILE, CMD_DIR, CURRENT_MODEL, EVENTS_FILE, FAULT_KINDS, FAULTS_FILE, GRACE_SECONDS,
                      MODELS_FILE, PID_FILE, SETTINGS_FILE, STATUS_FILE, STREAM_FILE, ensure_live_dirs,
                      read_json, write_json_atomic)
from realwan import RealWAN, iface_exists, wait_for_links

STREAM_COLS = ["ts", "fault_id", "kind", "mode", "phase", "label", "active", "risk", "p_lat", "b_lat",
               "req_n", "req_fail", "model_version"] + FEATURES
FAULT_COLS = ["fault_id", "started", "kind", "mode", "degrade_s", "outage_s", "requests", "failed",
              "downtime_s", "outcome", "switch_at_s", "outage_at_s", "lead_s", "false_switch", "model_version",
              "switching"]
NATURAL_COLS = ["started", "duration_s", "cause", "mode", "active_at_start", "failed_requests",
                "ml_alarm_before", "lead_s", "switched_before", "max_risk_before", "model_version", "switching"]
ALARM_COLS = ["time", "risk", "mode", "followed_by_outage"]
NAT_MIN_FAIL = 5          # natural outage = primary ping lost continuously for >= 5 s (by clock, not ticks)
NAT_RECOVER = 3           # ...and over after 3 good pings in a row
ALARM_WINDOW = 30         # an ML alarm counts as a warning if it came <= 30 s before the outage
MODEL_COLS = ["version", "trained", "reason", "base_rows", "live_rows", "live_faults", "ap_new", "ap_current",
              "accepted"]


def now_str(ts=None):
    return datetime.fromtimestamp(ts or time.time()).strftime("%Y-%m-%d %H:%M:%S")


def append_csv(path, cols, row):
    """Append a row; if an older file lacks new columns, rewrite it once with the new header."""
    if os.path.exists(path):
        with open(path) as f:
            header = f.readline().strip().split(",")
        if header != cols:
            old = pd.read_csv(path)
            for c in cols:
                if c not in old.columns:
                    old[c] = None
            old[cols].to_csv(path, index=False)
    new = not os.path.exists(path)
    with open(path, "a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
        if new:
            w.writeheader()
        w.writerow(row)


class Fault:
    """A fault on the primary WAN that starts at an absolute time and restores itself."""

    def __init__(self, fid, kind, start, degrade_s=20, outage_s=15, peak_delay=250, peak_jitter=40, peak_loss=0.12):
        if kind not in FAULT_KINDS:
            raise ValueError(kind)
        self.fid, self.kind, self.start = fid, kind, start
        self.degrade_s, self.outage_s = float(degrade_s), float(outage_s)
        self.peak = dict(delay_ms=peak_delay, jitter_ms=peak_jitter, loss=peak_loss)
        self.outage_start = None
        self.aborted = False
        if kind == "gradual_outage":
            self.outage_start = start + self.degrade_s
            self.end = self.outage_start + self.outage_s
        elif kind == "sudden_outage":
            self.degrade_s = 0.0
            self.outage_start = start
            self.end = start + self.outage_s
        else:  # temp_degradation: ramp up, hold 5 s, ramp down, no outage
            self.outage_s = 0.0
            self.end = start + self.degrade_s + 5 + self.degrade_s / 2

    def state(self, now):
        if self.outage_start is not None and self.outage_start <= now < self.end:
            return {"phase": "outage", "down": True}
        e = now - self.start
        if self.kind == "temp_degradation":
            if e < self.degrade_s:
                f = e / self.degrade_s
            elif e < self.degrade_s + 5:
                f = 1.0
            else:
                f = 1 - (e - self.degrade_s - 5) / (self.degrade_s / 2)
        else:
            f = e / self.degrade_s if self.degrade_s else 1.0
        f = max(0.0, min(1.0, f))
        return {"phase": "degrading", "delay_ms": round(self.peak["delay_ms"] * f),
                "jitter_ms": round(self.peak["jitter_ms"] * f), "loss": round(self.peak["loss"] * f, 3)}

    def label(self, now):
        return int(self.outage_start is not None and 0 < self.outage_start - now <= HORIZON_SECONDS)

    def abort(self, now):
        self.end = min(self.end, now)
        if self.outage_start is not None and self.outage_start > now:
            self.outage_start = None          # restored before any outage happened


class Daemon:
    def __init__(self):
        ensure_dirs()
        ensure_live_dirs()
        self.wan = RealWAN()
        self.settings = {"mode": "proactive", "auto_retrain": True, "source_routing": True}
        self.settings.update(read_json(SETTINGS_FILE, {}) or {})
        self.wan.source_routing = bool(self.settings["source_routing"])
        self.bundle, self.model_version = self._load_model()
        self.ph, self.bh = LinkHistory(), LinkHistory()
        self.active = "primary"
        self.consec_risk = self.consec_fail = self.clean_primary = 0
        self.fault = None             # current or scheduled fault
        self.records = []             # open fault records (until end + grace)
        self.recent = deque(maxlen=240)
        self.events = deque(maxlen=60)
        self.pending = deque()
        self.requests = self.failed = 0
        self.ticks = 0
        self.last_imp = None
        self.phase = "healthy"
        self.training = False
        self.stop = False
        self.started = time.time()
        # ---- shadow mode (natural outages, no injection) ----
        self.shadow_s = float((read_json(SHADOW_FILE, {}) or {}).get("seconds", 0))
        self.fail_streak = self.ok_streak = 0
        self.fail_since = self.ok_since = None
        self.nat = None
        self.nat_starts = deque(maxlen=200)
        self.alarm_consec = self.alarm_calm = 0
        self.alarm_active = False
        self.alarm_times = deque(maxlen=500)
        self.pending_alarms = []
        self.tick_hist = deque(maxlen=300)        # (ts, requests, failed, risk, b_ok, iface_ok)
        self.switch_log = deque(maxlen=200)       # (ts, to, reason)
        self.next_fid = 1
        if os.path.exists(FAULTS_FILE):
            try:
                self.next_fid = int(pd.read_csv(FAULTS_FILE).fault_id.max()) + 1
            except Exception:
                pass

    # ---------------------------------------------------------------- model
    def _load_model(self):
        path = CURRENT_MODEL if os.path.exists(CURRENT_MODEL) else MODEL_FILE
        bundle = joblib.load(path)
        return bundle, int(bundle.get("version", 1))

    def retrain(self, reason):
        if self.training:
            return
        self.training = True
        threading.Thread(target=self._retrain, args=(reason,), daemon=True).start()

    def _retrain(self, reason):
        from sklearn.ensemble import RandomForestClassifier
        from sklearn.metrics import average_precision_score
        try:
            self.event("training", f"retraining model ({reason})")
            base = pd.read_csv(DATA_FILE)
            base = base[base.phase != "outage"]
            runs = sorted(base.run_id.unique())
            test_runs = runs[int(len(runs) * 0.8):]                  # same held-out runs as train.py
            base_tr, base_te = base[~base.run_id.isin(test_runs)], base[base.run_id.isin(test_runs)]
            live = pd.DataFrame(columns=STREAM_COLS)
            if os.path.exists(STREAM_FILE):
                s = pd.read_csv(STREAM_FILE)
                live = s[s.fault_id.notna() & (s.phase != "outage")]
            n_faults = live.fault_id.nunique()
            if n_faults == 0:
                self.event("training", "no live faults yet - nothing new to learn")
                return
            data = pd.concat([base_tr[FEATURES + ["label"]], live[FEATURES + ["label"]]], ignore_index=True)
            data = data.dropna()
            model = RandomForestClassifier(n_estimators=300, min_samples_leaf=3, class_weight="balanced",
                                           random_state=42, n_jobs=2)
            model.fit(data[FEATURES], data.label.astype(int))
            y = base_te.label.astype(int)
            ap_new = average_precision_score(y, model.predict_proba(base_te[FEATURES])[:, 1])
            ap_cur = average_precision_score(y, self.bundle["model"].predict_proba(base_te[FEATURES])[:, 1])
            accepted = ap_new >= ap_cur - 0.02
            version = self.model_version + 1
            if accepted:
                bundle = dict(self.bundle, model=model, version=version, name="RandomForest (live retrained)",
                              trained=now_str(), live_faults=int(n_faults), rows=len(data))
                joblib.dump(bundle, CURRENT_MODEL)
                self.bundle, self.model_version = bundle, version
            append_csv(MODELS_FILE, MODEL_COLS, {
                "version": version if accepted else f"{version} (rejected)", "trained": now_str(), "reason": reason,
                "base_rows": len(base_tr), "live_rows": len(live), "live_faults": int(n_faults),
                "ap_new": round(ap_new, 3), "ap_current": round(ap_cur, 3), "accepted": int(accepted)})
            self.event("training", (f"model v{version} ACCEPTED" if accepted else "new model REJECTED (worse)")
                       + f" - {len(live)} live rows from {n_faults} faults, test AP {ap_new:.3f} vs {ap_cur:.3f}")
        except Exception as e:
            self.event("training", f"training failed: {e}")
        finally:
            self.training = False

    # ---------------------------------------------------------------- events / switching
    def event(self, kind, detail):
        row = {"time": now_str(), "event": kind, "detail": detail}
        self.events.appendleft(row)
        append_csv(EVENTS_FILE, ["time", "event", "detail"], row)
        print(f"{row['time']}  {kind:<14} {detail}", flush=True)

    def switch(self, to, reason, now):
        self.wan.switch(to)
        self.active = to
        self.switch_log.append((now, to, reason))
        self.event(f"switch->{to}", reason)
        for r in self.records:
            if r["fault"].start <= now <= r["fault"].end + GRACE_SECONDS:
                r["switches"].append({"t": now, "to": to, "reason": reason})
                return
        if to == "backup" and "proactive" in reason:      # ML switch with no fault at all
            append_csv(FAULTS_FILE, FAULT_COLS, {
                "fault_id": "-", "started": now_str(now), "kind": "no fault", "mode": self.settings["mode"],
                "outcome": "false alarm (no fault)", "false_switch": 1, "model_version": self.model_version,
                "switching": self.switching()})

    def switching(self):
        return "connection-preserving" if self.settings.get("source_routing") else "basic"

    def ready(self):
        """A new fault may start only from a clean state: no open fault record, traffic on primary."""
        return self.fault is None and not self.records and self.active == "primary" and self.nat is None

    # ---------------------------------------------------------------- commands
    def handle_commands(self, now):
        for path in sorted(glob.glob(os.path.join(CMD_DIR, "*.json"))):
            cmd = read_json(path, {}) or {}
            try:
                os.remove(path)
            except OSError:
                pass
            c = cmd.get("cmd")
            if c == "inject":
                if not self.ready():
                    self.event("ignored", "not ready: wait until the previous fault is recorded and traffic "
                                          "is back on the primary WAN")
                    continue
                f = Fault(self.next_fid, cmd.get("kind", "gradual_outage"), now + float(cmd.get("delay_s", 0)),
                          cmd.get("degrade_s", 20), cmd.get("outage_s", 15))
                self.next_fid += 1
                self.fault = f
                self.records.append({"fault": f, "mode": self.settings["mode"], "requests": 0, "failed": 0,
                                     "switches": [], "model_version": self.model_version,
                                     "switching": self.switching()})
                when = "now" if f.start <= now + 0.5 else f"in {f.start - now:.0f} s"
                self.event("fault scheduled", f"#{f.fid} {f.kind} {when} (degrade {f.degrade_s:.0f} s, "
                                              f"outage {f.outage_s:.0f} s, restore after {f.end - f.start:.0f} s)")
            elif c == "restore":
                if self.fault is not None:
                    self.fault.aborted = True
                    self.fault.abort(now)
                    self.event("restore", f"fault #{self.fault.fid} stopped manually")
            elif c == "mode" and cmd.get("value") in ("proactive", "reactive"):
                self.settings["mode"] = cmd["value"]
                write_json_atomic(SETTINGS_FILE, self.settings)
                self.event("mode", f"failover mode = {cmd['value']}")
            elif c == "auto_retrain":
                self.settings["auto_retrain"] = bool(cmd.get("value"))
                write_json_atomic(SETTINGS_FILE, self.settings)
                self.event("setting", f"auto-retrain = {self.settings['auto_retrain']}")
            elif c == "source_routing":
                if not self.ready():
                    self.event("ignored", "change the switching type only when the system is ready")
                    continue
                self.settings["source_routing"] = bool(cmd.get("value"))
                write_json_atomic(SETTINGS_FILE, self.settings)
                self.wan.set_source_routing(self.settings["source_routing"])
                self.event("setting", f"switching = {self.switching()}")
            elif c == "retrain":
                self.retrain("manual")

    # ---------------------------------------------------------------- fault records
    def finalize(self, rec):
        f = rec["fault"]
        if f.end <= f.start:                       # cancelled before it started: nothing to record
            self.event("cancelled", f"fault #{f.fid} was cancelled before it started (not recorded)")
            return
        sw = rec["switches"]
        first = next((s for s in sw if s["to"] == "backup"), None)
        pro = first if first and "proactive" in first["reason"] else None
        lead, false_switch = None, 0
        if pro and f.outage_start is not None and f.outage_start - pro["t"] >= 1.0:   # >= 1 s warning
            lead = round(f.outage_start - pro["t"], 1)
        if pro and lead is None and (f.outage_start is None or pro["t"] < f.outage_start):
            false_switch = 1
        if first is None:
            outcome = "no switch (stayed on Fiber)"
        elif lead is not None:
            outcome = "ML switched BEFORE outage"
        elif pro and f.outage_start is not None and pro["t"] >= f.outage_start - 1.0:
            outcome = "ML switched at outage start (no warning)"
        elif pro:
            outcome = "ML switched (no outage followed)"
        else:
            outcome = "reactive switch after failures"
        if f.aborted:
            outcome += " (stopped manually)"
        append_csv(FAULTS_FILE, FAULT_COLS, {
            "fault_id": f.fid, "started": now_str(f.start), "kind": f.kind, "mode": rec["mode"],
            "degrade_s": f.degrade_s, "outage_s": f.outage_s, "requests": rec["requests"], "failed": rec["failed"],
            "downtime_s": rec["failed"] * TICK_SECONDS, "outcome": outcome,
            "switch_at_s": round(first["t"] - f.start, 1) if first else None,
            "outage_at_s": round(f.outage_start - f.start, 1) if f.outage_start is not None else None,
            "lead_s": lead, "false_switch": false_switch, "model_version": rec["model_version"],
            "switching": rec["switching"]})
        self.event("fault recorded", f"#{f.fid} {f.kind}: {outcome}, {rec['failed']} failed requests"
                                     + (f", lead {lead} s" if lead is not None else ""))
        if self.settings.get("auto_retrain"):
            self.retrain(f"after fault #{f.fid}")

    # ---------------------------------------------------------------- shadow mode
    def shadow(self, now, in_fault, p_lat, b_lat, n, fails, risk, thr, mode):
        """Real-world evaluation: watch for NATURAL primary outages while no fault is injected,
        and check whether the ML alarm came before them. Used for evaluation only, never for training."""
        p_iface = self.wan.links["primary"]["iface"]
        self.tick_hist.append((now, n, fails, risk, b_lat is not None, iface_exists(p_iface)))
        if in_fault:
            self.fail_streak = self.ok_streak = self.alarm_consec = 0
            self.alarm_active = False
            if self.nat is not None:            # cannot happen (inject needs ready), but be safe
                self.nat = None
            return
        self.shadow_s += TICK_SECONDS
        if self.ticks % 30 == 0:
            write_json_atomic(SHADOW_FILE, {"seconds": self.shadow_s})
        # ML alarm episodes (same rule as a proactive switch: 2 consecutive ticks >= threshold)
        if risk >= thr:
            self.alarm_consec += 1
            self.alarm_calm = 0
        else:
            self.alarm_consec = 0
            self.alarm_calm += 1
        if self.ticks >= WARMUP_TICKS and not self.alarm_active and self.alarm_consec >= ALERT_CONSECUTIVE:
            self.alarm_active = True
            self.alarm_times.append(now)
            self.pending_alarms.append({"time": now, "risk": round(risk, 3), "mode": mode})
        if self.alarm_active and self.alarm_calm >= 5:
            self.alarm_active = False
        # natural outage detection on the primary (timestamps, because lost pings make ticks longer)
        if p_lat is None:
            if self.fail_streak == 0:
                self.fail_since, self.active_at_fail = now, self.active
            self.fail_streak += 1
            self.ok_streak = 0
        else:
            if self.ok_streak == 0:
                self.ok_since = now
            self.ok_streak += 1
            self.fail_streak = 0
        if self.nat is None and self.fail_streak and now - self.fail_since >= NAT_MIN_FAIL:
            self.nat = {"start": self.fail_since, "mode": mode, "active": self.active_at_fail}
            self.nat_starts.append(self.fail_since)
            self.event("natural outage", f"primary lost for {now - self.fail_since:.0f} s (no fault injected)")
        elif self.nat is not None and self.ok_streak >= NAT_RECOVER:
            self.finish_natural(now)
        # finalize alarms 40 s later: was an outage started within 30 s after the alarm?
        for a in [a for a in self.pending_alarms if now - a["time"] > ALARM_WINDOW + 10]:
            self.pending_alarms.remove(a)
            followed = any(a["time"] <= s0 <= a["time"] + ALARM_WINDOW for s0 in self.nat_starts)
            append_csv(ALARMS_FILE, ALARM_COLS, {"time": now_str(a["time"]), "risk": a["risk"], "mode": a["mode"],
                                                 "followed_by_outage": int(followed)})

    def finish_natural(self, now):
        nat, start = self.nat, self.nat["start"]
        end = self.ok_since
        win = [h for h in self.tick_hist if start - 1 <= h[0] <= now]
        before = [h for h in self.tick_hist if start - ALARM_WINDOW <= h[0] < start]
        alarms = [t for t in self.alarm_times if start - ALARM_WINDOW <= t <= start]
        switched = any(to == "backup" and start - ALARM_WINDOW <= t <= start for t, to, _ in self.switch_log)
        if not all(h[5] for h in win):
            cause = "adapter dropped (local hardware)"
        elif sum(1 for h in win if not h[4]) > len(win) / 2:
            cause = "both links down (local/upstream)"
        else:
            cause = "primary WAN outage"
        append_csv(NATURAL_FILE, NATURAL_COLS, {
            "started": now_str(start), "duration_s": round(end - start, 1), "cause": cause, "mode": nat["mode"],
            "active_at_start": nat["active"], "failed_requests": sum(h[2] for h in win),
            "ml_alarm_before": int(bool(alarms)), "lead_s": round(start - alarms[0], 1) if alarms else None,
            "switched_before": int(switched),
            "max_risk_before": round(max((h[3] for h in before), default=0), 3), "model_version": self.model_version,
            "switching": self.switching()})
        self.event("natural outage", f"over after {end - start:.0f} s ({cause}); ML warned before: "
                                     f"{'yes, ' + format(start - alarms[0], '.0f') + ' s' if alarms else 'no'}")
        self.nat = None

    # ---------------------------------------------------------------- main loop
    def tick(self, now):
        wan = self.wan
        self.handle_commands(now)
        f = self.fault
        st, label, fid, kind = {"phase": "healthy"}, 0, None, ""
        if f is not None:
            if now >= f.end:
                self.event("restored", f"fault #{f.fid} finished - Fiber restored")
                self.fault = None
            elif now >= f.start:
                st, label, fid, kind = f.state(now), f.label(now), f.fid, f.kind
        for r in self.records:
            if r["fault"].start <= now <= r["fault"].end + GRACE_SECONDS and fid is None:
                fid, kind = r["fault"].fid, r["fault"].kind
                if st["phase"] == "healthy":
                    st = {"phase": "recovered"}
        imp = {x: st.get(x) for x in ("down", "delay_ms", "jitter_ms", "loss") if st.get(x)}
        if imp != self.last_imp:
            wan.impair("primary", imp)
            self.last_imp = imp
        if st["phase"] != self.phase:
            if st["phase"] in ("degrading", "outage"):
                self.event(f"fault:{st['phase']}", f"#{fid} {kind}")
            self.phase = st["phase"]

        self.pending.append(wan.submit_probe())
        p_lat, b_lat = wan.measure_pings()
        n = fails = 0
        while self.pending and self.pending[0].done():
            ok, _ = self.pending.popleft().result()
            n += 1
            fails += 0 if ok else 1
            self.consec_fail = 0 if ok else self.consec_fail + 1
        self.requests += n
        self.failed += fails
        for r in self.records:
            if r["fault"].start <= now <= r["fault"].end + GRACE_SECONDS:
                r["requests"] += n
                r["failed"] += fails
        self.ph.add(p_lat)
        self.bh.add(b_lat)
        feats = compute_features(self.ph, self.bh)
        bundle = self.bundle
        thr = bundle["threshold"]
        risk = float(bundle["model"].predict_proba(pd.DataFrame([feats])[FEATURES])[0, 1])

        mode = self.settings["mode"]
        self.clean_primary = self.clean_primary + 1 if p_lat is not None else 0
        if self.active == "primary":
            if mode == "proactive" and self.ticks >= WARMUP_TICKS:
                self.consec_risk = self.consec_risk + 1 if risk >= thr else 0
                if self.consec_risk >= ALERT_CONSECUTIVE and self.bh.all_ok(3):
                    self.switch("backup", f"ML risk {risk:.2f} >= {thr:.2f} (proactive)", now)
                    self.consec_risk = self.clean_primary = 0
            if self.active == "primary" and self.consec_fail >= REACTIVE_FAILS:
                self.switch("backup", f"{self.consec_fail} failed user requests (reactive)", now)
                self.clean_primary = 0
        elif (self.clean_primary >= FAILBACK_SECONDS / TICK_SECONDS and risk < thr
              and feats["p_lat_ratio"] < 1.3):
            self.switch("primary", f"primary clean for {FAILBACK_SECONDS}s (failback)", now)

        self.shadow(now, fid is not None, p_lat, b_lat, n, fails, risk, thr, mode)

        row = {"ts": round(now, 2), "fault_id": fid, "kind": kind, "mode": mode, "phase": st["phase"],
               "label": label, "active": self.active, "risk": round(risk, 4), "p_lat": p_lat, "b_lat": b_lat,
               "req_n": n, "req_fail": fails, "model_version": self.model_version, **feats}
        append_csv(STREAM_FILE, STREAM_COLS, row)
        self.recent.append({k: row[k] for k in ("ts", "p_lat", "b_lat", "risk", "active", "phase")})

        for r in [r for r in self.records if now > r["fault"].end + GRACE_SECONDS]:
            self.records.remove(r)
            self.finalize(r)

        fs = None
        if self.fault is not None:
            fs = {"id": self.fault.fid, "kind": self.fault.kind, "phase": st["phase"] if now >= self.fault.start
                  else "scheduled", "starts_in": max(0, round(self.fault.start - now)),
                  "outage_in": (round(self.fault.outage_start - now) if self.fault.outage_start
                                and self.fault.outage_start > now else None),
                  "restore_in": max(0, round(self.fault.end - now))}
        write_json_atomic(STATUS_FILE, {
            "ts": now, "uptime_s": round(now - self.started), "mode": mode,
            "auto_retrain": self.settings.get("auto_retrain"), "active": self.active,
            "switching": self.switching(),
            "labels": {"primary": self.wan.links["primary"].get("label", "Primary"),
                       "backup": self.wan.links["backup"].get("label", "Backup")},
            "phase": st["phase"], "p_lat": p_lat, "b_lat": b_lat, "risk": risk, "threshold": thr,
            "model_version": self.model_version, "model_name": bundle.get("name", ""),
            "training": self.training, "fault": fs, "requests": self.requests, "failed": self.failed,
            "warming_up": self.ticks < WARMUP_TICKS, "ready": self.ready(), "route": self.wan.route_now(),
            "shadow_hours": round(self.shadow_s / 3600, 2), "natural_active": self.nat is not None,
            "recent": list(self.recent), "events": list(self.events)[:25]})
        self.ticks += 1

    def run(self):
        signal.signal(signal.SIGTERM, lambda *_: setattr(self, "stop", True))
        signal.signal(signal.SIGINT, lambda *_: setattr(self, "stop", True))
        while not self.stop and not wait_for_links(self.wan.cfg, timeout=20):
            self.event("waiting", "a WAN link is down or has no gateway - reconnect Fiber/Zain Wi-Fi "
                                  "(checking again every 20 s)")
        while not self.stop:
            try:
                self.wan.reset()
                break
            except Exception as e:                       # e.g. Wi-Fi adapter re-associating right now
                self.event("waiting", f"could not set the primary route yet ({e}) - retrying in 5 s")
                time.sleep(5)
        if self.stop:
            return
        self.event("started", f"continuous mode, model v{self.model_version}, mode={self.settings['mode']}, "
                              f"switching={self.switching()}")
        t0 = time.monotonic()
        k = 0
        try:
            while not self.stop:
                target = t0 + k * TICK_SECONDS
                delay = target - time.monotonic()
                if delay > 0:
                    time.sleep(delay)
                try:
                    self.tick(time.time())
                except Exception as e:                      # keep running whatever happens
                    self.event("error", str(e))
                    time.sleep(1)
                k = max(k + 1, int((time.monotonic() - t0) / TICK_SECONDS))
        finally:
            self.event("stopped", "daemon stopped - restoring network")
            self.wan.close()


def main():
    ensure_live_dirs()
    if os.path.exists(PID_FILE):
        try:
            old = int(open(PID_FILE).read())
            os.kill(old, 0)
            sys.exit(f"daemon already running (pid {old})")
        except (ValueError, ProcessLookupError, PermissionError):
            pass
    with open(PID_FILE, "w") as f:
        f.write(str(os.getpid()))
    try:
        Daemon().run()
    finally:
        try:
            os.remove(PID_FILE)
        except OSError:
            pass


if __name__ == "__main__":
    main()
