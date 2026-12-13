"""Step 1: write wan_config.json and check that everything the demo needs works."""
import argparse
import json
import os
import subprocess

from common import CONFIG_FILE
from realwan import RealWAN, default_gateways, ping_once, run


def ok(msg):
    print(f"  [OK]   {msg}")


def bad(msg, fix=None):
    print(f"  [FAIL] {msg}")
    if fix:
        print(f"         fix: {fix}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--primary", required=True, help="primary WAN interface (Fiber)")
    ap.add_argument("--backup", required=True, help="backup WAN interface (Zain 5G)")
    ap.add_argument("--primary-gw")
    ap.add_argument("--backup-gw")
    ap.add_argument("--primary-label", default="Fiber")
    ap.add_argument("--backup-label", default="Zain 5G")
    ap.add_argument("--ping-target", default="8.8.8.8")
    ap.add_argument("--http-target", default="http://1.1.1.1/cdn-cgi/trace")
    a = ap.parse_args()

    gws = default_gateways()
    cfg = {"primary": {"iface": a.primary, "gateway": a.primary_gw or gws.get(a.primary), "label": a.primary_label},
           "backup": {"iface": a.backup, "gateway": a.backup_gw or gws.get(a.backup), "label": a.backup_label},
           "ping_target": a.ping_target, "http_target": a.http_target}
    print("WAN configuration")
    fails = 0
    for k in ("primary", "backup"):
        l = cfg[k]
        if not os.path.exists(f"/sys/class/net/{l['iface']}"):
            bad(f"{k}: interface {l['iface']} not found", "check names with: ip -br addr")
            fails += 1
        elif not l["gateway"]:
            bad(f"{k}: no default gateway found for {l['iface']}",
                "connect it to its Wi-Fi, or pass --primary-gw / --backup-gw")
            fails += 1
        else:
            ok(f"{k}: {l['label']}  iface={l['iface']}  gateway={l['gateway']}")
    if fails:
        raise SystemExit(1)
    with open(CONFIG_FILE, "w") as f:
        json.dump(cfg, f, indent=2)
    ok(f"saved {CONFIG_FILE}")

    print("\nChecks")
    for k in ("primary", "backup"):
        rtts = [ping_once(cfg[k]["iface"], a.ping_target) for _ in range(3)]
        good = [x for x in rtts if x is not None]
        if good:
            ok(f"ping {a.ping_target} via {cfg[k]['label']} ({cfg[k]['iface']}): {', '.join(f'{x:.0f}' for x in good)} ms")
        else:
            bad(f"ping via {cfg[k]['label']} failed", "is this Wi-Fi connected to the internet?")
            fails += 1

    r = run(["true"])
    if r.returncode == 0:
        ok("root rights for tc/ip (sudo without password)")
    else:
        bad("sudo needs a password", "run ./real_1_setup.sh (it adds /etc/sudoers.d/multiwan)")
        raise SystemExit(1)

    wan = RealWAN(cfg)
    try:
        if os.environ.get("MULTIWAN_TEST_IMPAIR_FILE"):
            ok("test mode: impairments go to a file (no tc netem)")
        else:
            try:
                wan.impair("primary", {"delay_ms": 1})
                ok("tc netem works")
            except Exception as e:
                bad(f"tc netem: {e}",
                    "sudo apt install -y linux-modules-extra-$(uname -r) && sudo modprobe sch_netem")
                fails += 1
        wan.clear_impairments()

        for k in ("backup", "primary"):
            wan.switch(k)
            dev = subprocess.run(["ip", "route", "get", "1.1.1.1"], capture_output=True, text=True).stdout
            if f"dev {cfg[k]['iface']}" in dev:
                http_ok, ms = wan.http_probe(timeout=3)
                ok(f"route switch to {cfg[k]['label']}: traffic uses {cfg[k]['iface']}"
                   + (f", HTTP ok ({ms:.0f} ms)" if http_ok else ", but HTTP failed"))
                fails += 0 if http_ok else 1
            else:
                bad(f"route switch to {k} not effective: {dev.strip()}")
                fails += 1
    finally:
        wan.close()
    ok("routing restored (extra metric-10 route removed)")
    print("\nREADY" if not fails else f"\n{fails} problem(s) - fix them before collecting data")
    raise SystemExit(1 if fails else 0)


if __name__ == "__main__":
    main()
