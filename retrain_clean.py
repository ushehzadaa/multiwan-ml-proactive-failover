"""Retrain with recent CLEAN healthy data as extra negatives. Dry run by default; --apply to save."""
import os, sys
from datetime import datetime
import joblib
import pandas as pd
from sklearn.ensemble import RandomForestClassifier
from sklearn.metrics import average_precision_score
from common import ALERT_CONSECUTIVE, DATA_FILE, FEATURES, MODEL_FILE
from livecore import CURRENT_MODEL, MODELS_FILE, STREAM_FILE

APPLY = "--apply" in sys.argv
CLEAN_FROM = pd.Timestamp("2026-12-11 00:00")
HOLDOUT_HOURS = 24
SIZES = [1000, 3000, 6000, 10000]

def episodes(risk, thr, k=ALERT_CONSECUTIVE):
    n = run = 0
    for r in risk:
        run = run + 1 if r >= thr else 0
        n += run == k
    return n

bundle = joblib.load(CURRENT_MODEL if os.path.exists(CURRENT_MODEL) else MODEL_FILE)
cur, thr, ver = bundle["model"], bundle["threshold"], int(bundle.get("version", 1))
base = pd.read_csv(DATA_FILE); base = base[base.phase != "outage"]
runs = sorted(base.run_id.unique()); test_runs = runs[int(len(runs) * 0.8):]
base_tr, base_te = base[~base.run_id.isin(test_runs)], base[base.run_id.isin(test_runs)]
s = pd.read_csv(STREAM_FILE, low_memory=False)
s["t"] = pd.to_datetime(s.ts, unit="s") + pd.Timedelta(hours=3)
live_faults = s[s.fault_id.notna() & (s.phase != "outage")]
clean = s[s.fault_id.isna() & (s.phase == "healthy") & (s.t >= CLEAN_FROM)
          & (s.p_loss15 == 0) & (s.b_loss5 == 0)].dropna(subset=FEATURES).sort_values("ts")
cut = s.t.max() - pd.Timedelta(hours=HOLDOUT_HOURS)
clean_tr, clean_ho = clean[clean.t < cut], clean[clean.t >= cut]
y = base_te.label.astype(int)
lf = s[s.fault_id.notna() & (s.label == 1)]
print(f"current v{ver}, thr {thr}; clean train pool {len(clean_tr)}, holdout {len(clean_ho)} rows")
print(f"sanity: alarms in holdout from LOGGED live risk = {episodes(clean_ho.risk, thr)}")

def evaluate(m):
    return (average_precision_score(y, m.predict_proba(base_te[FEATURES])[:, 1]),
            episodes(m.predict_proba(clean_ho[FEATURES])[:, 1], thr),
            (m.predict_proba(lf[FEATURES])[:, 1] >= thr).mean())

ap0, fa0, w0 = evaluate(cur)
print(f"\n{'model':>12} {'PR-AUC':>7} {'false alarms 24h':>17} {'pre-outage warn':>16}")
print(f"{'current':>12} {ap0:7.3f} {fa0:17d} {w0:16.2f}")
best = None
for n in SIZES:
    ct = clean_tr.sample(min(n, len(clean_tr)), random_state=42)
    data = pd.concat([base_tr[FEATURES + ["label"]], live_faults[FEATURES + ["label"]],
                      ct[FEATURES].assign(label=0)], ignore_index=True).dropna()
    m = RandomForestClassifier(n_estimators=300, min_samples_leaf=3, class_weight="balanced",
                               random_state=42, n_jobs=2).fit(data[FEATURES], data.label.astype(int))
    ap, fa, w = evaluate(m)
    ok = ap >= ap0 - 0.02 and fa < fa0 and w >= 0.9
    print(f"{'clean '+str(n):>12} {ap:7.3f} {fa:17d} {w:16.2f}   {'OK' if ok else '-'}")
    if ok and (best is None or fa < best[2]):
        best = (n, m, fa, ap, len(data))
print("\nresult:", f"BEST = clean {best[0]} rows - can be applied" if best else "no candidate is better - keep current")
if APPLY and best:
    n, m, fa, ap, rows = best; v = ver + 1
    nb = dict(bundle, model=m, version=v, name=f"RandomForest (+{n} clean healthy rows)",
              trained=datetime.now().strftime("%Y-%m-%d %H:%M:%S"), rows=rows)
    joblib.dump(nb, CURRENT_MODEL)
    pd.DataFrame([{"version": v, "trained": nb["trained"], "reason": f"clean healthy data ({n} rows) after Wi-Fi fixes",
                   "base_rows": len(base_tr), "live_rows": len(live_faults) + n,
                   "live_faults": int(live_faults.fault_id.nunique()), "ap_new": round(ap, 3),
                   "ap_current": round(ap0, 3), "accepted": 1}]).to_csv(
        MODELS_FILE, mode="a", header=not os.path.exists(MODELS_FILE), index=False)
    print(f"saved as v{v}. Now run: sudo systemctl restart multiwan")
