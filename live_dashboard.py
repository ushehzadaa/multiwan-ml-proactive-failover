"""Continuous live dashboard (port 8503). The control loop runs in daemon.py;
this page only shows its status and sends commands (inject fault, restore, mode, retrain).
Any number of viewers (e.g. a second laptop) can open it at the same time."""
import os
import time
from datetime import datetime

import pandas as pd
import streamlit as st

from livecore import (ALARMS_FILE, FAULT_KINDS, FAULTS_FILE, MODELS_FILE, NATURAL_FILE, STATUS_FILE, read_json,
                      send_command)

st.set_page_config(page_title="Live 2-WAN ML Failover", layout="wide")


def status():
    s = read_json(STATUS_FILE)
    if not s or time.time() - s.get("ts", 0) > 5:
        return None
    return s


def read_csv(path):
    if not os.path.exists(path):
        return pd.DataFrame()
    try:
        return pd.read_csv(path)
    except Exception:
        return pd.DataFrame()


def faults():
    return read_csv(FAULTS_FILE)


s0 = status()
with st.sidebar:
    st.header("Controls")
    if s0 is None:
        st.error("Daemon is not running. Start it with ./real_6_continuous.sh")
    mode = (s0 or {}).get("mode", "proactive")
    new_mode = st.radio("Failover mode", ["proactive", "reactive"], index=0 if mode == "proactive" else 1,
                        format_func=lambda m: {"proactive": "ML proactive (+ reactive fallback)",
                                               "reactive": "Reactive only (baseline)"}[m])
    if s0 is not None and new_mode != mode:
        send_command({"cmd": "mode", "value": new_mode})
        st.toast(f"mode -> {new_mode}")

    st.subheader("Inject a fault on the Fiber link")
    kind = st.selectbox("Fault type", FAULT_KINDS)
    degrade_s = st.slider("Degradation time (s)", 10, 60, 20, disabled=kind == "sudden_outage")
    outage_s = st.slider("Outage time, then auto-restore (s)", 5, 120, 15, disabled=kind == "temp_degradation")
    delay_s = st.number_input("Start after (s), 0 = now", 0, 600, 0, step=5)
    if s0 is not None and not s0.get("ready", True):
        st.caption("⏳ Not ready yet: the previous fault is still being recorded or traffic is on the backup.")
    if st.button("⚡ Inject fault", type="primary", width="stretch", disabled=s0 is None):
        send_command({"cmd": "inject", "kind": kind, "degrade_s": degrade_s, "outage_s": outage_s,
                      "delay_s": delay_s})
        st.toast("fault sent")
    if st.button("Restore Fiber now", width="stretch", disabled=s0 is None):
        send_command({"cmd": "restore"})

    st.subheader("Switching")
    sr = bool((s0 or {}).get("switching", "connection-preserving") == "connection-preserving")
    new_sr = st.toggle("Connection-preserving (source routing)", value=sr,
                       help="ON: running connections stay on their WAN, only new ones move. OFF: basic default-route "
                            "switch. Change only when the system is Ready.")
    if s0 is not None and new_sr != sr:
        send_command({"cmd": "source_routing", "value": new_sr})

    st.subheader("Learning")
    auto = st.toggle("Retrain after every fault", value=bool((s0 or {}).get("auto_retrain", True)))
    if s0 is not None and auto != bool(s0.get("auto_retrain")):
        send_command({"cmd": "auto_retrain", "value": auto})
    if st.button("Retrain now", width="stretch", disabled=s0 is None):
        send_command({"cmd": "retrain"})
    st.caption("The system runs continuously. A fault restores itself when its outage time ends; "
               "every fault is added to the record below.")


def fmt_lat(v):
    return "LOST" if v is None or pd.isna(v) else f"{v:.0f} ms"


@st.fragment(run_every="1s")
def live():
    s = status()
    st.title("Live ML proactive failover: real 2-WAN (continuous)")
    if s is None:
        st.warning("Waiting for the daemon (status older than 5 s)...")
        return
    lab = s["labels"]
    up = s["uptime_s"]
    st.caption(f"Primary: {lab['primary']} · Backup: {lab['backup']} · switching: {s.get('switching', '-')} · running for {up // 3600} h "
               f"{up % 3600 // 60} min · model v{s['model_version']} ({s['model_name']})"
               + (" · training..." if s.get("training") else "")
               + (" · warming up (first 15 s)" if s.get("warming_up") else ""))
    f = s.get("fault")
    if f is None and s.get("ready"):
        st.success("Ready - no fault active, traffic on the primary WAN. Inject a fault from the sidebar.")
    elif f is None:
        st.info("Fault finished - recording the result and waiting for failback to the primary WAN...")
    elif f["phase"] == "scheduled":
        st.info(f"Fault #{f['id']} ({f['kind']}) starts in {f['starts_in']} s")
    else:
        msg = f"Fault #{f['id']} ({f['kind']}) - phase: **{f['phase']}**"
        if f.get("outage_in") is not None:
            msg += f" · outage in {f['outage_in']} s"
        msg += f" · auto-restore in {f['restore_in']} s"
        st.error(msg)

    k = st.columns(6)
    k[0].metric("Active WAN", lab[s["active"]])
    k[1].metric("Fault phase", s["phase"])
    k[2].metric("Primary latency", fmt_lat(s["p_lat"]))
    k[3].metric("Backup latency", fmt_lat(s["b_lat"]))
    k[4].metric("ML risk" if s["mode"] == "proactive" else "ML risk (not used)", f"{s['risk']:.2f}",
                f"threshold {s['threshold']:.2f}", delta_color="off")
    ok = 1 - s["failed"] / s["requests"] if s["requests"] else 1
    k[5].metric("User requests OK (session)", f"{ok:.1%}", f"{s['failed']} failed", delta_color="off")

    r = pd.DataFrame(s["recent"])
    if len(r):
        r["time"] = pd.to_datetime(r.ts, unit="s").dt.tz_localize("UTC").dt.tz_convert(
            datetime.now().astimezone().tzinfo).dt.tz_localize(None)
        r = r.set_index("time")
        c1, c2 = st.columns(2)
        c1.line_chart(r[["p_lat", "b_lat"]].rename(columns={"p_lat": lab["primary"], "b_lat": lab["backup"]}),
                      y_label="ping RTT (ms)", height=260)
        rk = r[["risk"]].rename(columns={"risk": "ML risk"})
        rk["threshold"] = s["threshold"]
        c2.line_chart(rk, y_label="risk", height=260)
    a, b = st.columns([1, 1])
    a.code("$ ip route show default\n" + s["route"], language="text")
    b.dataframe(pd.DataFrame(s["events"]), hide_index=True, width="stretch", height=220)

    st.subheader("Live record (all faults since the first start)")
    df = faults()
    if df.empty:
        st.caption("No faults recorded yet.")
    if not df.empty:
        real = df[df.kind != "no fault"]
        outage = real[real.kind != "temp_degradation"]
        pro = outage[outage["mode"] == "proactive"]
        rea = outage[outage["mode"] == "reactive"]
        before = pro.lead_s.notna().sum()
        m = st.columns(6)
        m[0].metric("Faults injected", len(real))
        m[1].metric("ML switched before outage", f"{before} / {len(pro)}" if len(pro) else "-")
        m[2].metric("Median lead time", f"{pro.lead_s.median():.1f} s" if before else "-")
        m[3].metric("Downtime per outage: ML", f"{pro.downtime_s.mean():.1f} s" if len(pro) else "-")
        m[4].metric("Downtime per outage: reactive", f"{rea.downtime_s.mean():.1f} s" if len(rea) else "-")
        m[5].metric("False ML switches", int(df.false_switch.fillna(0).sum()))
        if "switching" in df.columns and len(outage):
            comp = outage.assign(switching=outage["switching"].fillna("basic")).groupby(["switching", "mode"]).agg(
                faults=("kind", "size"), mean_failed=("failed", "mean"),
                ml_before=("lead_s", lambda x: int(x.notna().sum())), median_lead_s=("lead_s", "median"))
            st.caption("Outage faults by switching type and mode (ablation):")
            st.dataframe(comp.round(2).reset_index(), hide_index=True, width="stretch")
        st.dataframe(df.iloc[::-1], hide_index=True, width="stretch")

    with st.expander("Model versions (continuous learning)"):
        if os.path.exists(MODELS_FILE):
            st.dataframe(pd.read_csv(MODELS_FILE).iloc[::-1], hide_index=True, width="stretch")
            st.caption("A new model is used only if its PR-AUC on the held-out base test runs is not lower "
                       "than the current model's (tolerance 0.02).")
        else:
            st.caption("No retraining yet. The model retrains after each recorded fault.")

    natural_section(s)


def natural_section(s):
    st.subheader("Natural outages: real world, no fault injected (shadow mode)")
    hours = s.get("shadow_hours", 0) or 0
    nat, al = read_csv(NATURAL_FILE), read_csv(ALARMS_FILE)
    wan = nat[nat.cause == "primary WAN outage"] if len(nat) else nat
    local = len(nat) - len(wan)
    warned = int(wan.ml_alarm_before.sum()) if len(wan) else 0
    m = st.columns(6)
    m[0].metric("Monitoring time", f"{hours:.1f} h")
    m[1].metric("Natural WAN outages", len(wan))
    m[2].metric("ML warned before", f"{warned} / {len(wan)}" if len(wan) else "-")
    m[3].metric("Median warning", f"{wan.lead_s.median():.1f} s" if warned else "-")
    m[4].metric("ML alarms per day", f"{len(al) / hours * 24:.1f}" if hours >= 0.5 and len(al) else "0")
    m[5].metric("Alarms followed by outage", f"{int(al.followed_by_outage.sum())} / {len(al)}" if len(al) else "-")
    if s.get("natural_active"):
        st.warning("A natural outage of the primary WAN is happening right now.")
    if len(nat):
        st.dataframe(nat.iloc[::-1], hide_index=True, width="stretch")
    st.caption(f"Local events excluded from the WAN statistics (adapter drops / both links down): {local}. "
               "These events are used only for evaluation, never for training. An ML alarm = risk >= threshold "
               "for 2 consecutive seconds; it counts as a warning if it came at most 30 s before the outage. "
               "A natural outage = the primary ping is lost for at least 5 consecutive seconds.")


live()
