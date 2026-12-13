# Predictive Network Failure Detection in Enterprise Multi-WAN Networks Using Machine Learning

MSc Cloud & Network Security project (COM7303). A live dual-WAN gateway on Ubuntu that predicts a primary-WAN outage with a Random Forest and switches to the backup **before** the outage, with a reactive fallback for sudden failures.

## Key results (live testbed, gradual outages: 30 s degradation + 15 s outage)
| | Reactive | ML-proactive |
|---|---|---|
| Basic route switching | 3.75 s | 3.14 s (n.s.) |
| Connection-preserving switching | 3.93 s | **1.61 s (-59%, p < 0.001)** |

- ML switched before the outage in 25/25 gradual outages (median lead 9 s).
- Replication after hardware fixes: 0.4 vs 2.6 failed requests per outage.
- Retraining with clean healthy data reduced false alarms on an offline 24 h holdout from 139 to 10 (live gain smaller; see the dissertation).

## How it works
1. Telemetry every second: ping through each WAN interface + one HTTP user request.
2. Ten features (latency mean/std/slope/ratio, jitter, loss, backup health).
3. Random Forest risk = P(primary outage within 10 s); switch when risk >= 0.53 for 2 s and the backup is healthy.
4. Reactive fallback after 2 failed user requests; failback after 10 s of clean primary.
5. Connection-preserving switching: per-WAN routing tables (101/102) + source rules.
6. Faults injected with `tc netem` on the primary interface only; every fault is recorded and the model is retrained with an acceptance check.

## Repository structure
| File | Purpose |
|---|---|
| `common.py` | Settings, feature definitions |
| `realwan.py` | WAN measurement, fault injection (netem), route and source-rule switching |
| `collect.py`, `train.py` | Data collection and model training/evaluation (LR vs RF, chronological split) |
| `compare.py`, `engine.py` | Paired reactive vs proactive experiment |
| `daemon.py`, `livecore.py` | Continuous control daemon: prediction, failover, records, continuous learning, shadow mode |
| `live_dashboard.py` | Streamlit live dashboard |
| `retrain_clean.py` | Retraining with clean healthy data (distribution-shift fix) |
| `data/`, `model/`, `results_real/` | Training data, trained models, results and figures |
| `real_*.sh` | Setup and run scripts |

## Requirements
Ubuntu, Python 3, scikit-learn, pandas, streamlit, iproute2 (`tc`, `ip`), two WAN interfaces. Interface names and gateways are set in `wan_config.json`.

## Ethics
Own laptop and links used with permission; low-rate probes to public test endpoints; no personal data or user traffic is captured.
