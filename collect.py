"""Step 2: collect labelled live telemetry from the two real WANs (no switching)."""
import argparse
import os
import random

import pandas as pd

from common import DATA_FILE, ensure_dirs
from engine import LiveRun
from realwan import RealWAN, wait_for_links

PLAN = ["gradual_outage"] * 14 + ["sudden_outage"] * 6 + ["temp_degradation"] * 6 + ["healthy"] * 4


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--runs", type=int, default=30, help="total number of runs wanted")
    ap.add_argument("--seed", type=int, default=100)
    ap.add_argument("--fresh", action="store_true", help="delete old data and start from run 1")
    a = ap.parse_args()
    ensure_dirs()
    plan = (PLAN * (a.runs // len(PLAN) + 1))[: a.runs]
    random.Random(a.seed).shuffle(plan)
    if a.fresh and os.path.exists(DATA_FILE):
        os.remove(DATA_FILE)
    done = pd.read_csv(DATA_FILE).run_id.nunique() if os.path.exists(DATA_FILE) else 0
    if done:
        print(f"[collect] {done} runs already saved - continuing (use --fresh to start again)")
    wan = RealWAN()
    rid = done
    try:
        while rid < a.runs:
            kind = plan[rid]
            for attempt in (1, 2, 3):
                print(f"[collect] run {rid + 1}/{a.runs}  scenario={kind}  seed={a.seed + rid}")
                r = LiveRun(wan, "collect", kind, a.seed + rid, run_id=rid)
                try:
                    s = r.run()
                    break
                except Exception as e:
                    print(f"[collect] run aborted: {e}")
                    try:
                        wan.close()
                    except Exception:
                        pass
                    wan.impairer = type(wan.impairer)() if not hasattr(wan.impairer, "path") else wan.impairer
                    print("[collect] waiting for both WAN links to come back (max 3 min)...")
                    if not wait_for_links(wan.cfg):
                        raise SystemExit("[collect] a WAN link did not come back. Reconnect it, then run "
                                         "./real_2_collect.sh again - it continues where it stopped.")
                    print(f"[collect] links back - repeating run {rid + 1} (attempt {attempt + 1})")
            else:
                raise SystemExit("[collect] run failed 3 times - check the adapters, then run again.")
            df = pd.DataFrame(r.rows)
            df.to_csv(DATA_FILE, mode="a", header=not os.path.exists(DATA_FILE), index=False)
            ok = df.p_lat.dropna()
            print(f"          ticks={s['ticks']}  primary median={ok.median():.0f} ms  "
                  f"primary loss={df.p_lat.isna().mean():.0%}  backup median={df.b_lat.median():.0f} ms  "
                  f"positives={int(df.label.sum())}")
            rid += 1
    finally:
        wan.close()
    print(f"[collect] saved {DATA_FILE}  ({rid} runs)")


if __name__ == "__main__":
    main()
