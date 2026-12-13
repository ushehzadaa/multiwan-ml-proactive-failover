"""Step 4: experiment - run the SAME fault scenarios in reactive and in ML-proactive
mode on the real WANs, then compare failed user requests, downtime and lead time."""
import argparse
import os

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import pandas as pd

from common import MODEL_FILE, RESULTS_DIR, ensure_dirs
from engine import LiveRun, load_bundle
from realwan import RealWAN

PLAN = ["gradual_outage", "gradual_outage", "sudden_outage", "gradual_outage", "temp_degradation", "gradual_outage"]


def make_figures(runs, ticks):
    s = runs.groupby("mode")[["failed_requests", "downtime_s"]].mean().reindex(["reactive", "proactive"])
    fig, axes = plt.subplots(1, 2, figsize=(9, 3.8))
    for ax, col, title in zip(axes, s.columns, ("Failed user requests per run", "User downtime per run (s)")):
        bars = ax.bar(s.index, s[col], color=["#c0504d", "#2e75b6"])
        ax.bar_label(bars, fmt="%.2f")
        ax.set_title(title)
        ax.grid(axis="y", alpha=0.3)
    fig.suptitle("Real 2-WAN: reactive vs ML-proactive failover (mean of paired runs)")
    fig.tight_layout()
    fig.savefig(os.path.join(RESULTS_DIR, "reactive_vs_proactive_real.png"), dpi=150)
    plt.close(fig)

    g = runs[runs.scenario == "gradual_outage"]
    if g.empty:
        return
    seed = g.seed.iloc[0]
    fig, axes = plt.subplots(3, 1, figsize=(10, 7.5), sharex=True)
    for mode, color in (("reactive", "#c0504d"), ("proactive", "#2e75b6")):
        d = ticks[(ticks.seed == seed) & (ticks["mode"] == mode)]
        axes[0].plot(d.t, d.p_lat, color=color, label=f"primary latency ({mode})")
        bad = d[d.http_ok == 0]
        axes[2].scatter(bad.t, [1 if mode == "reactive" else 0] * len(bad), color=color, marker="x",
                        label=f"failed user request ({mode})")
        if mode == "proactive":
            axes[1].plot(d.t, d.risk, color=color, label="ML risk")
            axes[1].axhline(load_bundle(MODEL_FILE)["threshold"], ls="--", color="k", label="threshold")
            sw = d[(d.active == "backup") & (d.active.shift() == "primary")]
            for x in sw.t:
                for ax in axes:
                    ax.axvline(x, color=color, ls=":")
    out = ticks[(ticks.seed == seed) & (ticks.phase == "outage")]
    for ax in axes:
        if len(out):
            ax.axvspan(out.t.min(), out.t.max(), color="grey", alpha=0.2)
    axes[0].set_ylabel("ms")
    axes[0].legend(fontsize=8)
    axes[1].set_ylabel("risk")
    axes[1].legend(fontsize=8)
    axes[2].set_yticks([0, 1], ["proactive", "reactive"])
    axes[2].set_ylim(-0.5, 1.5)
    axes[2].set_xlabel("seconds (grey = primary outage, dotted = ML switch)")
    axes[0].set_title(f"Gradual outage, seed {seed}: same fault, reactive vs ML-proactive")
    fig.tight_layout()
    fig.savefig(os.path.join(RESULTS_DIR, "timeline_real.png"), dpi=150)
    plt.close(fig)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--runs", type=int, default=12, help="number of scenarios (each run in both modes)")
    ap.add_argument("--seed", type=int, default=5000)
    ap.add_argument("--plots-only", action="store_true")
    a = ap.parse_args()
    ensure_dirs()
    rp, tp = os.path.join(RESULTS_DIR, "experiment_runs.csv"), os.path.join(RESULTS_DIR, "experiment_ticks.csv")
    if a.plots_only:
        make_figures(pd.read_csv(rp), pd.read_csv(tp))
        return
    bundle = load_bundle(MODEL_FILE)
    if bundle is None:
        raise SystemExit("No model. Run ./real_3_train.sh first.")
    wan = RealWAN()
    summaries, ticks = [], []
    try:
        for i in range(a.runs):
            kind, seed = PLAN[i % len(PLAN)], a.seed + i
            for mode in ("reactive", "proactive"):
                print(f"[experiment] scenario {i + 1}/{a.runs} {kind} seed={seed} mode={mode}")
                r = LiveRun(wan, mode, kind, seed, bundle=bundle if mode == "proactive" else None, run_id=i)
                s = r.run()
                print(f"          failed={s['failed_requests']} downtime={s['downtime_s']}s "
                      f"proactive={s['proactive_switch']} lead={s['lead_time_s']} false={s['false_switch']}")
                summaries.append(s)
                ticks.extend(r.rows)
    finally:
        wan.close()
    runs, tk = pd.DataFrame(summaries), pd.DataFrame(ticks)
    runs.to_csv(rp, index=False)
    tk.to_csv(tp, index=False)

    out = runs[runs.outage_start.notna()]
    lines = ["REAL 2-WAN EXPERIMENT: reactive vs ML-proactive (same seeds)", ""]
    for mode in ("reactive", "proactive"):
        m, o = runs[runs["mode"] == mode], out[out["mode"] == mode]
        lines.append(f"{mode:>9}: mean failed requests {m.failed_requests.mean():.2f}, "
                     f"mean downtime {m.downtime_s.mean():.2f}s (outage runs: {o.downtime_s.mean():.2f}s), "
                     f"availability {m.availability.mean():.4f}")
    p = runs[runs["mode"] == "proactive"]
    po = p[p.outage_start.notna()]
    lines.append(f"proactive switches before outage: {int(po.lead_time_s.notna().sum())}/{len(po)} outage runs, "
                 f"median lead {po.lead_time_s.median():.1f}s")
    lines.append(f"false proactive switches: {int(p.false_switch.sum())}/{len(p)} runs")
    lines += ["", "Per scenario (mean failed user requests = seconds of user downtime):"]
    tab = runs.pivot_table(index="scenario", columns="mode", values="failed_requests", aggfunc="mean")
    lines.append(tab.reindex(columns=["reactive", "proactive"]).round(2).to_string())
    try:
        from scipy.stats import wilcoxon
        for name, sub in (("all runs", runs), ("gradual_outage runs", runs[runs.scenario == "gradual_outage"])):
            a_ = sub[sub["mode"] == "reactive"].sort_values("run_id").failed_requests.values
            b_ = sub[sub["mode"] == "proactive"].sort_values("run_id").failed_requests.values
            if len(a_) == len(b_) and (a_ != b_).any():
                lines.append(f"Wilcoxon paired test, {name} (n={len(a_)}): p = {wilcoxon(a_, b_).pvalue:.3f}")
    except Exception as e:
        lines.append(f"(Wilcoxon not computed: {e})")
    text = "\n".join(lines)
    print("\n" + text)
    with open(os.path.join(RESULTS_DIR, "experiment_summary.txt"), "w") as f:
        f.write(text + "\n")
    make_figures(runs, tk)
    print(f"[experiment] results in {RESULTS_DIR}")


if __name__ == "__main__":
    main()
