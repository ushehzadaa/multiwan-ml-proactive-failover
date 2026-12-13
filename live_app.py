"""Step 5: live dashboard. Real WAN telemetry -> ML risk score -> automatic switch.

Run with ./real_5_dashboard.sh  (http://<laptop-ip>:8503 from the second laptop)
"""
import os

import pandas as pd
import streamlit as st

from common import MODEL_FILE, RESULTS_DIR, load_config
from engine import SCENARIOS, LiveRun, load_bundle
from realwan import RealWAN

st.set_page_config(page_title="Real 2-WAN ML Failover", layout="wide")
cfg = load_config()
P, B = cfg["primary"], cfg["backup"]
NAME = {"primary": f"{P['label']} ({P['iface']})", "backup": f"{B['label']} ({B['iface']})"}

st.title("ML proactive failover on a real 2-WAN laptop")
st.caption(f"Primary: {NAME['primary']}  |  Backup: {NAME['backup']}  |  "
           "live WAN telemetry → ML risk score → switch default route before the outage")

bundle = load_bundle(MODEL_FILE)
with st.sidebar:
    st.header("Controls")
    if bundle:
        st.success(f"Model: {bundle['name']}  threshold {bundle['threshold']:.2f}  "
                   f"horizon {bundle['horizon_s']}s")
    else:
        st.warning("No trained model yet - only reactive mode. Run real_2 and real_3 first.")
    modes = ["proactive", "reactive"] if bundle else ["reactive"]
    mode = st.radio("Failover mode", modes,
                    format_func=lambda m: {"proactive": "ML proactive (+ reactive fallback)",
                                           "reactive": "Reactive only (baseline)"}[m])
    scenario = st.selectbox("Fault on primary WAN", SCENARIOS)
    if "seed" not in st.session_state:
        st.session_state.seed = 777
    if "next_seed" in st.session_state:
        st.session_state.seed = st.session_state.pop("next_seed")
    seed = st.number_input("Seed", step=1, key="seed")
    start = st.button("▶ Start live run", type="primary")
    if st.button("Restore network now"):
        RealWAN(cfg).close()
        st.info("netem removed, extra route removed")
    st.caption("A run takes ~60-75 s. The fault is injected with tc netem on the primary "
               "interface; switching changes the laptop's default route.")

top = st.empty()
c1, c2 = st.columns(2)
lat_box, risk_box = c1.empty(), c2.empty()
route_box = st.empty()
ev_box = st.empty()
end_box = st.empty()


def show(rows, run, final=False):
    df = pd.DataFrame(rows)
    last = df.iloc[-1]
    with top.container():
        k = st.columns(6)
        k[0].metric("Active WAN", NAME[last.active].split(" (")[0])
        k[1].metric("Fault phase", last.phase)
        k[2].metric("Primary latency", "LOST" if pd.isna(last.p_lat) else f"{last.p_lat:.0f} ms")
        k[3].metric("Backup latency", "LOST" if pd.isna(last.b_lat) else f"{last.b_lat:.0f} ms")
        k[4].metric("ML risk", "-" if pd.isna(last.risk) else f"{last.risk:.2f}",
                    None if not bundle else f"threshold {bundle['threshold']:.2f}", delta_color="off")
        ok_pct = "-" if not run.requests else f"{1 - run.failed / run.requests:.0%}"
        k[5].metric("User requests OK", ok_pct, f"{run.failed} failed",
                    delta_color="off")
    d = df.set_index("t")
    lat_box.line_chart(d[["p_lat", "b_lat"]].rename(columns={"p_lat": NAME["primary"], "b_lat": NAME["backup"]}),
                       y_label="ping RTT (ms)", x_label="seconds")
    if d.risk.notna().any():
        rk = d[["risk"]].rename(columns={"risk": "ML risk"})
        rk["threshold"] = bundle["threshold"]
        risk_box.line_chart(rk, y_label="risk", x_label="seconds")
    else:
        risk_box.line_chart(d[["http_ok"]].astype(float).rename(columns={"http_ok": "user request OK (1/0)"}),
                            x_label="seconds")
    route_box.code("$ ip route show default\n" + run.wan.route_now(), language="text")
    if run.events:
        ev_box.dataframe(pd.DataFrame(run.events), hide_index=True, width="stretch")


if start:
    wan = RealWAN(cfg)
    try:
        run = LiveRun(wan, mode, scenario, int(seed), bundle=bundle if mode == "proactive" else None,
                      on_tick=lambda row, r: show(r.rows, r), log=lambda m: None)
        s = run.run()
    finally:
        wan.close()
    show(run.rows, run, final=True)
    with end_box.container():
        st.subheader("Run result")
        txt = (f"Failed user requests: **{s['failed_requests']}**  ·  downtime ≈ **{s['downtime_s']} s**  ·  "
               f"switches: {s['switches']}")
        if s["lead_time_s"] is not None:
            txt += f"  ·  ML switched **{s['lead_time_s']} s before** the outage"
        elif s["outage_start"] and mode == "proactive":
            txt += "  ·  ML did not predict this outage, reactive fallback handled it"
        if s["false_switch"]:
            txt += "  ·  ⚠ false proactive switch (no outage followed)"
        st.markdown(txt)
        st.caption("Routing restored to normal after the run.")
    st.session_state.next_seed = int(seed) + 1

with st.expander("Offline results (training + reactive vs proactive experiment)"):
    for f in ("train_report.txt", "experiment_summary.txt"):
        p = os.path.join(RESULTS_DIR, f)
        if os.path.exists(p):
            st.code(open(p).read(), language="text")
    for f in ("reactive_vs_proactive_real.png", "timeline_real.png", "pr_curve_real.png"):
        p = os.path.join(RESULTS_DIR, f)
        if os.path.exists(p):
            st.image(p)
