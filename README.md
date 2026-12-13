# Real 2-WAN ML Proactive Failover (Ubuntu laptop: Fiber + Zain 5G)

This folder is **separate** from the developer's `MultiWAN_Project` and `docker_proactive_failover`.
It does not read or change their files. Keep it in its own folder, for example `~/Downloads/MultiWAN_Live`.

| Role | Link | Interface (default in `real_1_setup.sh`) |
|---|---|---|
| Primary WAN | Fiber Wi-Fi (USB adapter) | `wlx502b73b9001c` |
| Backup WAN | Zain 5G Wi-Fi (built-in) | `wlp0s20f3` |

## How it works

1. **Telemetry:** every 1 s the laptop pings `8.8.8.8` through each interface (`ping -I <iface>`).
2. **Fault injection:** `tc netem` on the Fiber interface adds rising delay, jitter and loss (gradual degradation), then 100% loss (outage). Scenarios: `gradual_outage`, `sudden_outage`, `temp_degradation` (no outage, a false-alarm test) and `healthy`.
3. **ML:** features from the last 5–30 s (latency mean/std/slope/ratio to baseline, jitter, loss, backup health) are used to predict "outage within the next 10 s".
4. **Switching:** the code adds one default route with **metric 10** (lower than NetworkManager's 600/601), so all traffic moves to Zain:
   `ip route replace default via <zain-gw> dev wlp0s20f3 metric 10`
5. **User traffic:** every second a new HTTP GET to `http://1.1.1.1/cdn-cgi/trace` is started in the background through the default route. A request that fails or takes longer than 1.5 s counts as failed (= 1 s of user downtime).
6. **Modes:**
   - **Reactive (baseline):** switch after 2 failed user requests.
   - **ML proactive:** after a 15 s warm-up, switch after 2 ticks in a row with risk ≥ threshold, and only if Zain is healthy. Reactive fallback stays on for outages the model misses.
   - **Failback:** both modes return to Fiber after 10 s of clean pings.
7. **Restore:** after every run, netem and the metric-10 route are removed. NetworkManager settings are never changed.

## Steps (terminal in this folder)

```bash
chmod +x *.sh
./real_0_install.sh        # once: apt + Python venv (~/mwvenv)
./real_1_setup.sh          # sudo rule for tc/ip, wan_config.json, all checks -> must print READY
./real_2_collect.sh        # ~35 min: 30 labelled runs on the real WANs  -> data/telemetry_real.csv
./real_3_train.sh          # model comparison + threshold          -> model/, results_real/train_report.txt
./real_4_experiment.sh     # ~28 min: 12 scenarios, same faults reactive vs ML   -> results_real/experiment_summary.txt + PNGs
./real_5_dashboard.sh      # live dashboard on port 8503
```

`real_2_collect.sh` **resumes** where it stopped (Ctrl+C, adapter drop, crash). If a Wi-Fi adapter drops during a run, it waits up to 3 min for it and repeats that run. Use `./real_2_collect.sh --fresh` to delete the data and start again.
netem is applied to IPv4 traffic only (prio qdisc + filter), so ARP and Wi-Fi WPA frames are not delayed and the Wi-Fi stays associated. `real_wifi_stable.sh` (called automatically) turns off Wi-Fi power saving and USB autosuspend until the next reboot.

If your interface names differ, run `PRIMARY=<fiber-if> BACKUP=<zain-if> ./real_1_setup.sh`.
During steps 2 and 4, avoid heavy downloads or video calls on this laptop, because they distort the measurements.

## Mock-presentation demo (second laptop)

1. Connect both laptops to the same Wi-Fi (for example the Fiber router).
2. On the Ubuntu laptop, run `./real_5_dashboard.sh`. It prints `http://<ip>:8503`; open that address on the second laptop.
3. Optional proof terminal on Ubuntu, side by side with the dashboard:
   `watch -n1 "ip route show default; curl -s -m1 http://1.1.1.1/cdn-cgi/trace | grep ip="`
   The `ip=` line changes from the Fiber public IP to the Zain public IP when the switch happens.
4. Choose **Reactive only** + `gradual_outage` and click Start. The outage hits, user requests fail, and only then does it switch.
5. Choose **ML proactive** + the same scenario and seed. The risk crosses the threshold, it switches to Zain **before** the outage, and there are 0–1 failed requests.
6. Show `sudden_outage` honestly: ML cannot predict it, so the reactive fallback handles it.
7. The "Offline results" section shows the training report, the PR curve and the reactive-vs-proactive figures.

Note: if the second laptop reaches the dashboard through the Fiber Wi-Fi, the page may freeze for a few seconds during the Fiber outage, because netem drops the dashboard traffic too. Connect the second laptop to the Zain hotspot instead, or use a phone hotspot or a LAN cable to the Ubuntu laptop.

## Continuous live mode (mock presentation)

```bash
./real_6_continuous.sh      # starts the daemon + dashboard on port 8503; Ctrl+C stops both and restores the network
```

- The system **runs continuously**: telemetry, ML risk and failover every second, with no fixed run length.
- **Inject a fault whenever you want** from the sidebar. Choose the type (gradual / sudden / temporary degradation), the degradation time, the outage time and an optional start delay. The Fiber link **restores itself** when the outage time ends.
- A new fault can be injected only when the system is **ready**: the previous fault has been recorded and traffic is back on Fiber.
- **Every fault is recorded** in `live/live_faults.csv`: mode, outcome (ML before the outage / reactive / no switch), lead time and failed requests. The record keeps growing across restarts, and the dashboard shows the totals.
- **Continuous learning:** after each fault, the model is retrained on the 30 base runs plus all live faults (`live/live_stream.csv`). The new model is used only if it is not worse on the held-out base test runs. Versions are listed in `live/model_versions.csv`, and the current model is `model/live_current.joblib`.
- Switch between ML proactive and reactive at any time to compare the two live.
- Any number of viewers can open the dashboard (for example the second laptop). Only the daemon controls the network.
- Do not run `real_4_experiment.sh` or `real_5_dashboard.sh` at the same time as the continuous mode.
- **Connection-preserving switching (v6, ON by default):** each WAN gets its own routing table and a source rule (`ip rule from <WAN IP> lookup 101/102`). A connection that started on one WAN keeps using it until it ends, and only new connections follow the new default route. Without it (basic switching), requests in flight during a switch or failback leave through the other WAN with the wrong source IP and are dropped. Toggle it in the sidebar (only when Ready). The record table compares both switching types (ablation).
- **Shadow mode (real-world check):** whenever no fault is injected, the system watches for **natural** primary outages (ping lost for 5 s or more) and records whether the ML alarm came first (`live/natural_outages.csv`). It also records every ML alarm and whether an outage followed within 30 s (`live/natural_alarms.csv`), and the monitoring time (`live/shadow_stats.json`). Adapter drops and "both links down" are recorded but excluded from the WAN statistics. Natural events are used **only for evaluation, never for training**.
- To start the record again from zero: stop it, then `rm -rf live model/live_current.joblib`.

## Safety

- If anything stops halfway (Ctrl+C, crash), run `./real_restore_network.sh`.
- Check the routes with `ip route show default`: only the NetworkManager routes (metric 600/601) should remain.
- Check netem with `tc qdisc show dev wlx502b73b9001c`: no `prio`/`netem` should be listed.
- A reboot also clears everything (netem and routes are not persistent).
- To remove the sudo rule later: `sudo rm /etc/sudoers.d/multiwan`.

## Limitations (write these in the thesis)

- Faults are **injected** with netem on real links, not natural ISP failures. The real part is the links, the latency, the routing and the traffic.
- The model is trained on this laptop's own collected data (primary data). The SOFI dataset (secondary data) answers RQ1/RQ2, and the developer's Docker testbed is the controlled baseline.
- `sudden_outage` has no warning signs, so proactive prediction is not possible there, only reactive failover.
- Wi-Fi and 5G latency changes during the day, so results vary between sessions. Report the mean and the paired test, not one run.
- Existing TCP sessions on Fiber may break at the switch. New connections use Zain immediately.

## Files

| File | Purpose |
|---|---|
| `realwan.py` | ping per interface, tc netem, route switching, HTTP probe, restore |
| `engine.py` | fault scenarios, labels, live control loop (collect / reactive / proactive) |
| `common.py` | timings, paths, features |
| `setup_wan.py` | writes `wan_config.json` and checks everything |
| `collect.py`, `train.py`, `compare.py` | data collection, model training, experiment |
| `live_app.py` | Streamlit dashboard (single runs) |
| `daemon.py`, `live_dashboard.py`, `livecore.py` | continuous live mode (daemon + dashboard) |
