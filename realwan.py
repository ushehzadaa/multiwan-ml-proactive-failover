"""Real 2-WAN backend for Ubuntu: per-interface ping telemetry, tc netem fault
injection on the primary WAN, and default-route switching between the two WANs.

Nothing here changes NetworkManager. Switching adds ONE extra default route with
metric 10 (lower than NetworkManager's 600/601), so it wins. close()/reset remove
it again and the laptop goes back to its normal routing.
"""
import json
import os
import re
import subprocess
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor

from common import load_config

SWITCH_METRIC = 10
SRC_TABLES = {"primary": (101, 1001), "backup": (102, 1002)}   # (routing table, rule priority)
HTTP_TIMEOUT = 1.5   # a user request slower than 1.5 s counts as failed
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def root_cmd(args):
    return args if os.geteuid() == 0 else ["sudo", "-n"] + args


def run(args, check=False):
    r = subprocess.run(root_cmd(args), capture_output=True, text=True)
    if check and r.returncode != 0:
        raise RuntimeError(f"{' '.join(args)} failed: {r.stderr.strip()}")
    return r


def iface_exists(iface):
    return os.path.exists(f"/sys/class/net/{iface}")


def wait_for_links(cfg, timeout=180):
    """After an adapter dropped: wait until both WANs exist and ping again."""
    t_end = time.monotonic() + timeout
    while time.monotonic() < t_end:
        if all(iface_exists(cfg[k]["iface"]) for k in ("primary", "backup")):
            if all(ping_once(cfg[k]["iface"], cfg.get("ping_target", "8.8.8.8")) for k in ("primary", "backup")):
                return True
        time.sleep(3)
    return False


def default_gateways():
    """{iface: gateway} from 'ip route show default' (NetworkManager routes)."""
    out = subprocess.run(["ip", "-4", "route", "show", "default"],
                         capture_output=True, text=True).stdout
    gws = {}
    for line in out.splitlines():
        m = re.search(r"default via (\S+) dev (\S+)", line)
        if m and m.group(2) not in gws:
            gws[m.group(2)] = m.group(1)
    return gws


def ping_once(iface, target, timeout=0.8):
    """One ICMP echo bound to the interface. Returns RTT in ms, or None if lost."""
    try:
        out = subprocess.run(
            ["ping", "-n", "-c", "1", "-W", str(max(1, round(timeout))), "-w", "2", "-I", iface, target],
            capture_output=True, text=True, timeout=timeout + 1.5).stdout
    except subprocess.TimeoutExpired:
        return None
    m = re.search(r"time[=<]([\d.]+)\s*ms", out)
    if not m:
        return None
    rtt = float(m.group(1))
    return rtt if rtt <= timeout * 1000 else None


class NetemImpairer:
    """Fault injection with Linux tc netem on the egress of an interface.

    Only IPv4 packets go through netem (prio qdisc + u32 filter). ARP and the
    Wi-Fi WPA/EAPOL frames bypass it, so the Wi-Fi association stays up even at
    100% loss (applying netem to everything can make a Wi-Fi adapter drop)."""

    PRIOMAP = ["1"] * 16

    def __init__(self):
        self.ready = set()

    @staticmethod
    def _netem_args(s):
        if s.get("down"):
            return ["loss", "100%"]
        d = max(int(s.get("delay_ms", 0)), 1)
        j = max(int(s.get("jitter_ms", 0)), 0)
        return ["delay", f"{d}ms", f"{j}ms", "loss", f"{100 * s.get('loss', 0):.1f}%"]

    def _setup(self, iface, netem):
        run(["tc", "qdisc", "del", "dev", iface, "root"])
        run(["tc", "qdisc", "replace", "dev", iface, "root", "handle", "1:", "prio", "bands", "3",
             "priomap", *self.PRIOMAP], check=True)
        run(["tc", "qdisc", "replace", "dev", iface, "parent", "1:3", "handle", "30:", "netem", *netem], check=True)
        run(["tc", "filter", "add", "dev", iface, "parent", "1:", "protocol", "ip", "prio", "1",
             "u32", "match", "u32", "0", "0", "flowid", "1:3"], check=True)
        self.ready.add(iface)

    def apply(self, iface, s):
        if not (s.get("down") or s.get("delay_ms", 0) > 0 or s.get("loss", 0) > 0):
            self.clear(iface)
            return
        netem = self._netem_args(s)
        if iface in self.ready:
            r = run(["tc", "qdisc", "change", "dev", iface, "parent", "1:3", "handle", "30:", "netem", *netem])
            if r.returncode == 0:
                return
        self._setup(iface, netem)

    def clear(self, iface):
        run(["tc", "qdisc", "del", "dev", iface, "root"])
        self.ready.discard(iface)


class FileImpairer:
    """TEST ONLY (no tc netem in containers): writes the impairment to a JSON file
    that a simulated internet reads. Enabled with MULTIWAN_TEST_IMPAIR_FILE."""

    def __init__(self, path):
        self.path = path

    def _write(self, iface, s):
        try:
            with open(self.path) as f:
                cur = json.load(f)
        except Exception:
            cur = {}
        cur[iface] = s
        tmp = self.path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(cur, f)
        os.replace(tmp, self.path)

    def apply(self, iface, s):
        self._write(iface, s)

    def clear(self, iface):
        self._write(iface, {})


class RealWAN:
    def __init__(self, cfg=None):
        cfg = cfg or load_config()
        self.cfg = cfg
        self.links = {"primary": cfg["primary"], "backup": cfg["backup"]}   # {iface, gateway, label}
        self.ping_target = cfg.get("ping_target", "8.8.8.8")
        self.http_target = cfg.get("http_target", "http://1.1.1.1/cdn-cgi/trace")
        test_file = os.environ.get("MULTIWAN_TEST_IMPAIR_FILE")
        self.impairer = FileImpairer(test_file) if test_file else NetemImpairer()
        self.active = None
        self.source_routing = bool(cfg.get("source_routing", True))
        self._src_ips = {}
        self._pool = ThreadPoolExecutor(max_workers=8)

    # ---- telemetry -------------------------------------------------------
    def measure_pings(self):
        """Ping both WANs in parallel (<= ~1 s)."""
        fp = self._pool.submit(ping_once, self.links["primary"]["iface"], self.ping_target)
        fb = self._pool.submit(ping_once, self.links["backup"]["iface"], self.ping_target)
        return fp.result(), fb.result()

    def submit_probe(self):
        """Start one user request in the background (does not block the control loop)."""
        return self._pool.submit(self.http_probe)

    def http_probe(self, timeout=HTTP_TIMEOUT):
        """User traffic: an HTTP GET that follows the laptop's current default route."""
        t = time.monotonic()
        try:
            with _OPENER.open(self.http_target, timeout=timeout) as r:
                r.read(256)
            return True, (time.monotonic() - t) * 1000
        except Exception:
            return False, None

    # ---- fault injection -------------------------------------------------
    def impair(self, which, state):
        self.impairer.apply(self.links[which]["iface"], state)

    def clear_impairments(self):
        for l in self.links.values():
            self.impairer.clear(l["iface"])

    # ---- routing ---------------------------------------------------------
    @staticmethod
    def iface_ip(iface):
        out = subprocess.run(["ip", "-4", "-o", "addr", "show", "dev", iface],
                             capture_output=True, text=True).stdout
        m = re.search(r"inet (\d+\.\d+\.\d+\.\d+)/", out)
        return m.group(1) if m else None

    def ensure_source_routing(self):
        """Connection-preserving switching: a connection that started on one WAN keeps using
        that WAN (rule 'from <its IP> lookup <its table>'); only NEW connections follow the
        default route. Re-applied when an interface IP changes (DHCP, adapter reconnect)."""
        if not self.source_routing:
            return
        for k, l in self.links.items():
            table, prio = SRC_TABLES[k]
            ip = self.iface_ip(l["iface"])
            if not ip:
                continue
            run(["ip", "route", "replace", "default", "via", l["gateway"], "dev", l["iface"], "table", str(table)])
            if self._src_ips.get(k) != ip:
                while run(["ip", "rule", "del", "priority", str(prio)]).returncode == 0:
                    pass
                run(["ip", "rule", "add", "from", f"{ip}/32", "lookup", str(table), "priority", str(prio)])
                self._src_ips[k] = ip

    def remove_source_routing(self):
        for table, prio in SRC_TABLES.values():
            while run(["ip", "rule", "del", "priority", str(prio)]).returncode == 0:
                pass
            run(["ip", "route", "flush", "table", str(table)])
        self._src_ips = {}

    def set_source_routing(self, on):
        self.source_routing = bool(on)
        if on:
            self.ensure_source_routing()
        else:
            self.remove_source_routing()

    def switch(self, which):
        self.ensure_source_routing()
        l = self.links[which]
        other = self.links["backup" if which == "primary" else "primary"]
        run(["ip", "route", "del", "default", "via", other["gateway"], "dev", other["iface"],
             "metric", str(SWITCH_METRIC)])
        run(["ip", "route", "replace", "default", "via", l["gateway"], "dev", l["iface"],
             "metric", str(SWITCH_METRIC)], check=True)
        self.active = which

    def remove_switch_routes(self):
        for l in self.links.values():
            run(["ip", "route", "del", "default", "via", l["gateway"], "dev", l["iface"],
                 "metric", str(SWITCH_METRIC)])
        self.active = None

    def reset(self):
        self.clear_impairments()
        self.remove_source_routing()
        self.switch("primary")

    def close(self):
        """Restore the laptop: no netem, no extra routes."""
        try:
            self.clear_impairments()
        finally:
            self.remove_switch_routes()
            self.remove_source_routing()

    def route_now(self):
        out = subprocess.run(["ip", "-4", "route", "show", "default"], capture_output=True, text=True).stdout.strip()
        if self.source_routing and self._src_ips:
            rules = subprocess.run(["ip", "rule", "show"], capture_output=True, text=True).stdout
            out += "\n$ ip rule (connection-preserving)\n" + "\n".join(
                l for l in rules.splitlines() if l.split(":")[0].strip() in ("1001", "1002"))
        return out
