"""Step 3: train the failure-prediction model on the collected real-WAN telemetry.

Chronological split by run: first 60% of runs = train, next 20% = validation
(model + threshold choice), last 20% = test (reported). Outage ticks are removed
because the task is to predict an outage BEFORE it starts.
"""
import argparse
import json
import os

import joblib
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
from sklearn.base import clone
from sklearn.ensemble import RandomForestClassifier
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import (average_precision_score, f1_score, precision_recall_curve,
                             precision_score, recall_score)
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler

from common import (ALERT_CONSECUTIVE, DATA_FILE, FEATURES, HORIZON_SECONDS, MODEL_FILE,
                    RESULTS_DIR, ensure_dirs)

try:
    from xgboost import XGBClassifier
except Exception:
    XGBClassifier = None


MIN_THRESHOLD = 0.2


def rule_predict(X):
    """Simple threshold baseline: latency 1.5x above its baseline OR any recent loss."""
    return ((X.p_lat_ratio > 1.5) | (X.p_loss5 > 0)).astype(int).values


def metrics(y, pred, score=None):
    m = {"precision": precision_score(y, pred, zero_division=0),
         "recall": recall_score(y, pred, zero_division=0),
         "f1": f1_score(y, pred, zero_division=0)}
    m["pr_auc"] = average_precision_score(y, score) if score is not None and y.sum() else float("nan")
    return {k: round(float(v), 3) for k, v in m.items()}


def lead_times(df, risk, thr):
    """Seconds between the first sustained alert and the outage, per outage run."""
    out = []
    df = df.assign(risk=risk)
    for _, g in df.groupby("run_id"):
        pos = g[g.label == 1]
        if pos.empty:
            continue
        outage_t = pos.t.max() + (g.t.diff().median() or 1)
        hit = (g.risk >= thr).astype(int).rolling(ALERT_CONSECUTIVE).sum() >= ALERT_CONSECUTIVE
        early = g[hit & (g.t <= outage_t) & (g.t >= outage_t - 3 * HORIZON_SECONDS)]
        out.append(round(outage_t - early.t.iloc[0], 1) if len(early) else None)
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.parse_args()
    ensure_dirs()
    if not os.path.exists(DATA_FILE):
        raise SystemExit("No data. Run ./real_2_collect.sh first.")
    df = pd.read_csv(DATA_FILE)
    df = df[df.phase != "outage"].copy()
    runs = sorted(df.run_id.unique())
    n = len(runs)
    tr, va = runs[: int(n * 0.6)], runs[int(n * 0.6): int(n * 0.8)]
    te = runs[int(n * 0.8):]
    D = {k: df[df.run_id.isin(v)] for k, v in (("train", tr), ("val", va), ("test", te))}
    for k, d in D.items():
        print(f"[train] {k:<5} runs={d.run_id.nunique():>2}  rows={len(d):>5}  positives={int(d.label.sum())}")
    if D["train"].label.sum() == 0 or D["val"].label.sum() == 0:
        raise SystemExit("Not enough outage runs in train/val. Collect more runs.")

    cands = {
        "LogisticRegression": make_pipeline(StandardScaler(), LogisticRegression(max_iter=2000, class_weight="balanced")),
        "RandomForest": RandomForestClassifier(n_estimators=300, min_samples_leaf=3, class_weight="balanced",
                                               random_state=42, n_jobs=-1),
    }
    if XGBClassifier is not None:
        spw = (D["train"].label == 0).sum() / max(D["train"].label.sum(), 1)
        cands["XGBoost"] = XGBClassifier(n_estimators=300, max_depth=4, learning_rate=0.05,
                                         scale_pos_weight=spw, eval_metric="logloss", random_state=42)
    rows, fitted = [], {}
    Xtr, ytr = D["train"][FEATURES], D["train"].label
    Xva, yva = D["val"][FEATURES], D["val"].label
    Xte, yte = D["test"][FEATURES], D["test"].label
    for name, m in cands.items():
        m.fit(Xtr, ytr)
        fitted[name] = m
        pv = m.predict_proba(Xva)[:, 1]
        p, r, t = precision_recall_curve(yva, pv)
        f = 2 * p * r / np.maximum(p + r, 1e-9)
        f, t = f[:-1], np.asarray(t)
        ok = t >= MIN_THRESHOLD           # avoid a hair-trigger threshold from a small validation set
        thr = float(t[ok][np.nanargmax(f[ok])]) if ok.any() else 0.5
        pt = m.predict_proba(Xte)[:, 1]
        res = {"model": name, "val_pr_auc": round(average_precision_score(yva, pv), 3), "threshold": round(thr, 3)}
        res.update({f"test_{k}": v for k, v in metrics(yte, (pt >= thr).astype(int), pt).items()})
        rows.append(res)
    rows.append({"model": "ThresholdRule (lat>1.5x or loss)", "val_pr_auc": None, "threshold": None,
                 **{f"test_{k}": v for k, v in metrics(yte, rule_predict(Xte)).items()}})
    comp = pd.DataFrame(rows)
    best = max((r for r in rows if r["val_pr_auc"] is not None), key=lambda r: r["val_pr_auc"])
    model, thr = fitted[best["model"]], best["threshold"]
    pt = model.predict_proba(Xte)[:, 1]
    leads = lead_times(D["test"], pt, thr)
    got = [x for x in leads if x is not None]

    # final model: refit on train+val with the chosen threshold
    final = clone(cands[best["model"]])
    trva = pd.concat([D["train"], D["val"]])
    final.fit(trva[FEATURES], trva.label)
    bundle = {"model": final, "features": FEATURES, "threshold": thr, "name": best["model"],
              "horizon_s": HORIZON_SECONDS, "test": {k: best[k] for k in best if k.startswith("test_")}}
    joblib.dump(bundle, MODEL_FILE)
    comp.to_csv(os.path.join(RESULTS_DIR, "model_comparison.csv"), index=False)

    # PR curve figure
    fig, ax = plt.subplots(figsize=(6, 4.5))
    for name, m in fitted.items():
        p, r, _ = precision_recall_curve(yte, m.predict_proba(Xte)[:, 1])
        ax.plot(r, p, label=f"{name} (AP={average_precision_score(yte, m.predict_proba(Xte)[:, 1]):.2f})")
    rm = metrics(yte, rule_predict(Xte))
    ax.scatter([rm["recall"]], [rm["precision"]], marker="x", s=80, color="k", label="Threshold rule", zorder=5)
    ax.set_xlabel("Recall")
    ax.set_ylabel("Precision")
    ax.set_title(f"Real 2-WAN: predict outage within {HORIZON_SECONDS}s (test runs)")
    ax.legend(fontsize=8)
    ax.grid(alpha=0.3)
    fig.tight_layout()
    fig.savefig(os.path.join(RESULTS_DIR, "pr_curve_real.png"), dpi=150)

    report = [
        "REAL 2-WAN MODEL TRAINING REPORT",
        f"data: {DATA_FILE}",
        f"runs train/val/test = {len(tr)}/{len(va)}/{len(te)} (chronological)",
        "",
        comp.to_string(index=False),
        "",
        f"Selected model: {best['model']} (best validation PR-AUC), threshold={thr}",
        f"Test lead time (outage runs where an alert came before the outage): "
        f"{len(got)}/{len(leads)} runs, median {np.median(got) if got else float('nan'):.1f}s",
        f"Model saved: {MODEL_FILE}",
    ]
    text = "\n".join(report)
    print(text)
    with open(os.path.join(RESULTS_DIR, "train_report.txt"), "w") as f:
        f.write(text + "\n")
    with open(os.path.join(RESULTS_DIR, "train_report.json"), "w") as f:
        json.dump({"selected": best, "lead_times": leads}, f, indent=2, default=str)


if __name__ == "__main__":
    main()
