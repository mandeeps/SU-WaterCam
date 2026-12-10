#!/home/pi/SU-WaterCam/venv/bin/python
"""Cellular MTU check for field setup: which link MTU the unit's cellular path
carries for Tailscale's relay connection, measured the way a deployed unit runs.

Why: on cellular, units reach other tailnet peers (the operator's laptop, the
API) through a Tailscale relay (DERP): WireGuard packets inside one TLS/TCP
connection. TCP fills its segments up to the MSS, which comes from the link MTU,
and the cellular path carries less than the 1500 the modem reports (TCP stalls
from 1440 on one unit). A link MTU above the path's makes full-size segments
vanish: the relay connection stalls, and with it SSH, while small packets pass.

How (decided 2026-12-09; documentation CELLULAR_MTU.md):
1. Cold start with Wi-Fi down: the job takes Wi-Fi off, power-cycles the modem
   as a scheduled wake does, and brings Tailscale up over wwan0. A separate
   system timer brings Wi-Fi back (and cellular down) whatever happens.
2. The sweep: for each size in MTU_CHECK_SIZES, smallest first, set wwan0's MTU,
   restart tailscaled so the relay connection is opened again at that size (a TCP
   connection keeps the MSS it announced when it opened; `tailscale debug rebind`
   keeps the old one), check with `ss` that it announced the size's MSS, check
   the path to the server is relayed, then send and fetch MTU_CHECK_BYTES through
   the API (POST/GET /ip/devices/{id}/mtu-check). A size passes only if both
   transfers finish. A failing size gets one more try; a second failure stops the
   sweep, so the result is the largest size of an unbroken run of passes.
3. The confirm: at the chosen size, the operator's laptop runs a printed command
   (`... cellular_mtu_check.py confirm NONCE`) over SSH through the relay; it sends
   and receives MTU_CHECK_BYTES and leaves a marker the job checks.
Field setup (tools/field_setup_steps.py) starts the job, prints the command and
applies the result to the cellular profile: the largest size that passed and was
confirmed, never above MTU_CAP.

Run as: `cellular_mtu_check.py job DIR` (root, from field setup), `status` and
`confirm NONCE` (pi, from the operator's laptop over SSH), `restore CONN SETUP`
(root, the safety timer).
"""
from __future__ import annotations

import os as _os, sys as _sys  # noqa: E401
_REPO = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
if _REPO not in _sys.path:
    _sys.path.insert(0, _REPO)   # so ./tools/cellular_mtu_check.py can import the tools package

import hashlib
import ipaddress
import json
import os
import re
import signal
import subprocess
import sys
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

#: Link MTUs tried, smallest first. Floor 1360: Tailscale's direct-path packets are up
#: to 1360 bytes. Cap 1460: never more (user, 2026-12-09); 1500 is never tried.
MTU_CHECK_SIZES = (1360, 1380, 1400, 1420, 1430, 1440, 1460)
MTU_FLOOR, MTU_CAP = MTU_CHECK_SIZES[0], MTU_CHECK_SIZES[-1]
#: Sent and fetched at each size, and by the confirm (256 KiB: many full-size segments)
MTU_CHECK_BYTES = 262144
#: What `ss` shows as advmss is the link MTU less the IPv4 (20) and TCP (20) headers and
#: the TCP timestamp option (12): link 1500 shows 1448, 1400 shows 1348 (005, 2026-12-10)
SS_MSS_OVERHEAD = {4: 52, 6: 72}
#: A transfer that gets no bytes for this long has stalled
TRANSFER_STALL_S = 20
#: A transfer that takes longer than this in all has stalled too
TRANSFER_MAX_S = 120
#: How long the job waits for the server after Tailscale (re)starts
SERVER_WAIT_S = 60
#: How long the job waits for the operator's confirm at the chosen size
CONFIRM_WINDOW_S = 300
#: Wi-Fi comes back by itself this long after the job starts (the safety timer) ...
WINDOW_S = 18 * 60
#: ... and systemd stops the job after this long
JOB_KILL_S = 20 * 60
#: The sweep stops starting new sizes this long before the window ends (room for the confirm)
SWEEP_DEADLINE_S = WINDOW_S - CONFIRM_WINDOW_S - 120
#: Where the confirm finds the running job (root writes it; /run is cleared at boot)
POINTER_DIR = "/run/field-setup-mtu"
POINTER = os.path.join(POINTER_DIR, "current")
CELLULAR_IFACE = "wwan0"
WIFI_IFACE = "wlan0"

# Outcomes of one size
PASS, FAIL, UNTESTED, ERROR = "pass", "fail", "untested", "error"


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def _write_json(path: str, data: Dict[str, Any]) -> None:
    """Written whole or not at all (a reader never sees half a file)."""
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, path)


def _read_json(path: str) -> Optional[Dict[str, Any]]:
    try:
        with open(path) as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def nonce_hash(nonce: str) -> str:
    return hashlib.sha256(nonce.encode()).hexdigest()


# ── reading Tailscale and the kernel ─────────────────────────────────────────

def peer_path(status: Dict[str, Any], match: Callable[[Dict[str, Any]], bool]) -> Optional[Dict[str, Any]]:
    """How this unit reaches the first peer `match` accepts, from `tailscale status --json`:
    relayed (through a DERP relay: CurAddr empty, Relay set, no peer relay), the relay's
    region code, and the direct address if any. None if no peer matches."""
    for p in (status.get("Peer") or {}).values():
        if not isinstance(p, dict) or not match(p):
            continue
        cur, relay, peer_relay = p.get("CurAddr") or "", p.get("Relay") or "", p.get("PeerRelay") or ""
        return {"host": p.get("HostName") or "", "relayed": not cur and not peer_relay and bool(relay),
                "relay": relay, "cur_addr": cur, "peer_relay": peer_relay}
    return None


def server_matcher(server_host: str) -> Callable[[Dict[str, Any]], bool]:
    """Matches the peer that is the API server, by its tailnet name or host name."""
    host = (server_host or "").lower().rstrip(".")
    label = host.split(".")[0]

    def match(p: Dict[str, Any]) -> bool:
        dns = (p.get("DNSName") or "").lower().rstrip(".")
        return bool(host) and (dns == host or (p.get("HostName") or "").lower() == label)
    return match


def ip_matcher(ip: str) -> Callable[[Dict[str, Any]], bool]:
    """Matches the peer with this tailnet address."""
    return lambda p: ip in (p.get("TailscaleIPs") or [])


def derp_addresses(derp_map: Dict[str, Any], region_code: str) -> List[str]:
    """The addresses of a relay region's nodes, from `tailscale debug derp-map`."""
    out: List[str] = []
    for reg in (derp_map.get("Regions") or {}).values():
        if not isinstance(reg, dict) or reg.get("RegionCode") != region_code:
            continue
        for node in reg.get("Nodes") or []:
            if node.get("STUNOnly"):
                continue
            for key in ("IPv4", "IPv6"):
                try:
                    out.append(str(ipaddress.ip_address(node.get(key) or "")))
                except ValueError:          # missing, or "none" (that family switched off)
                    pass
    return out


_SS_ADDR = re.compile(r"(\S+):(\d+)\s+(\S+):(\d+)")


def _host(addr: str) -> str:
    return addr.strip("[]").split("%")[0]


def parse_ss(text: str) -> List[Dict[str, Any]]:
    """Established TCP connections from `ss -tin state established ...`: local and
    remote address, and the segment sizes the kernel reports (advmss: what this end
    announced, without the timestamp option; rcvmss: the largest segment received;
    mss: what this end sends; pmtu: the path MTU it uses)."""
    conns: List[Dict[str, Any]] = []
    for line in text.splitlines():
        if not line.strip():
            continue
        if not line[0].isspace():
            m = _SS_ADDR.search(line)
            conns.append({"local": _host(m.group(1)), "local_port": int(m.group(2)),
                          "remote": _host(m.group(3)), "remote_port": int(m.group(4))} if m else {})
            continue
        if conns and conns[-1]:
            for key in ("advmss", "rcvmss", "mss", "pmtu"):
                m = re.search(rf"(?<![a-z_]){key}:(\d+)", line)
                if m:
                    conns[-1][key] = int(m.group(1))
    return [c for c in conns if c]


def relay_connection(conns: List[Dict[str, Any]], local_addrs: List[str], relay_addrs: List[str]
                     ) -> Optional[Dict[str, Any]]:
    """The relay connection Tailscale uses over the cellular link: from one of the
    link's own addresses (ss doesn't show the interface) to one of the relay
    region's nodes, on port 443."""
    for c in conns:
        if c.get("remote_port") == 443 and c.get("local") in local_addrs and c.get("remote") in relay_addrs:
            return c
    return None


def expected_advmss(size: int, addr: str) -> int:
    try:
        version = ipaddress.ip_address(addr).version
    except ValueError:
        version = 4
    return size - SS_MSS_OVERHEAD[version]


# ── the bulk transfer through the API ────────────────────────────────────────

@dataclass
class Transfer:
    ok: bool
    reason: str = ""
    http_error: bool = False        # the server refused (429, 401, 5xx): not a stall
    up_s: Optional[float] = None
    down_s: Optional[float] = None


def bulk_transfer(session, base_url: str, device_id: str, headers: Dict[str, str],
                  nbytes: int = MTU_CHECK_BYTES, stall_s: float = TRANSFER_STALL_S,
                  max_s: float = TRANSFER_MAX_S, clock: Callable[[], float] = time.monotonic) -> Transfer:
    """Send nbytes to the API, then fetch nbytes from it. Passes only if the server
    got every byte (its length and SHA-256 match) and every byte came back. A
    connection error or no bytes for stall_s is a stall; an HTTP error status is
    the server's refusal, reported as such (http_error), never as a stall."""
    import requests
    url = f"{base_url.rstrip('/')}/ip/devices/{device_id}/mtu-check"
    body = os.urandom(nbytes)
    start = clock()
    try:
        r = session.post(url, data=body, timeout=(15, stall_s),
                         headers={**headers, "Content-Type": "application/octet-stream"})
    except requests.RequestException as e:
        return Transfer(False, f"upload stalled ({type(e).__name__})")
    if r.status_code != 200:
        return Transfer(False, f"upload refused: HTTP {r.status_code}", http_error=True)
    try:
        got = r.json()
    except ValueError:
        return Transfer(False, "upload: the server's answer couldn't be read", http_error=True)
    if got.get("bytes") != nbytes or got.get("sha256") != hashlib.sha256(body).hexdigest():
        return Transfer(False, f"upload arrived incomplete ({got.get('bytes')} of {nbytes} bytes)")
    up_s = clock() - start
    start = clock()
    n = 0
    try:
        with session.get(url, params={"bytes": nbytes}, headers=headers, stream=True,
                         timeout=(15, stall_s)) as r:
            if r.status_code != 200:
                return Transfer(False, f"download refused: HTTP {r.status_code}", http_error=True, up_s=up_s)
            for chunk in r.iter_content(16384):
                n += len(chunk)
                if clock() - start > max_s:
                    return Transfer(False, f"download too slow ({n} of {nbytes} bytes in {max_s} s)", up_s=up_s)
    except requests.RequestException as e:
        return Transfer(False, f"download stalled after {n} bytes ({type(e).__name__})", up_s=up_s)
    if n != nbytes:
        return Transfer(False, f"download incomplete ({n} of {nbytes} bytes)", up_s=up_s)
    return Transfer(True, up_s=up_s, down_s=clock() - start)


# ── the sweep ────────────────────────────────────────────────────────────────

class Probe:
    """What the sweep does on the unit. Tests replace it; SystemProbe is the real one."""

    def set_mtu(self, size: int) -> bool: raise NotImplementedError
    def reconnect(self) -> bool: raise NotImplementedError
    def wait_server(self, timeout_s: float) -> bool: raise NotImplementedError
    def default_iface(self) -> str: raise NotImplementedError
    def server_path(self) -> Optional[Dict[str, Any]]: raise NotImplementedError
    def relay_conn(self, relay: str) -> Optional[Dict[str, Any]]: raise NotImplementedError
    def transfer(self) -> Transfer: raise NotImplementedError


def check_size(probe: Probe, size: int) -> Dict[str, Any]:
    """One try at one size: its record, with outcome PASS, FAIL (the transfer stalled
    or the server didn't answer: the path didn't carry this size), UNTESTED (the
    size wasn't what was tested: a direct path, Wi-Fi took the route, or the relay
    connection didn't announce the size) or ERROR (the check itself couldn't run)."""
    rec: Dict[str, Any] = {"size": size, "at": _now()}
    if not probe.set_mtu(size):
        return {**rec, "outcome": ERROR, "reason": f"could not set the link's MTU to {size}"}
    if not probe.reconnect():
        return {**rec, "outcome": ERROR, "reason": "could not restart Tailscale"}
    if not probe.wait_server(SERVER_WAIT_S):
        return {**rec, "outcome": FAIL, "reason": "the server didn't answer over Tailscale"}
    iface = probe.default_iface()
    rec["iface"] = iface
    if iface != CELLULAR_IFACE:
        return {**rec, "outcome": UNTESTED, "reason": f"the default route is {iface or 'unknown'}, not cellular"}
    path = probe.server_path()
    rec["path"] = path
    if not path or not path["relayed"]:
        return {**rec, "outcome": UNTESTED, "reason": "the path to the server is direct, not through a relay"
                if path else "the server isn't in Tailscale's peer list", "direct": bool(path)}
    conn = probe.relay_conn(path["relay"])
    rec["conn"] = conn
    want = expected_advmss(size, (conn or {}).get("local", ""))
    if not conn or conn.get("advmss") != want:
        return {**rec, "outcome": UNTESTED,
                "reason": f"the relay connection didn't announce this size (advmss "
                          f"{(conn or {}).get('advmss', 'not found')}, expected {want})"}
    t = probe.transfer()
    rec["transfer"] = {"ok": t.ok, "reason": t.reason, "up_s": t.up_s, "down_s": t.down_s}
    if t.http_error:
        return {**rec, "outcome": ERROR, "reason": t.reason}
    return {**rec, "outcome": PASS if t.ok else FAIL, "reason": t.reason}


@dataclass
class Sweep:
    best: Optional[int] = None
    #: True when best is the largest size of the run: the sweep ended at a size that
    #: failed twice, or passed every size. False: it stopped for another reason and
    #: best is only a lower bound.
    complete: bool = False
    stop: str = ""
    direct: bool = False            # stopped because the path was direct
    records: List[Dict[str, Any]] = field(default_factory=list)


def sweep(probe: Probe, deadline: Optional[float] = None,
          clock: Callable[[], float] = time.monotonic) -> Sweep:
    """Try each size, smallest first, until one fails twice (see the module doc)."""
    s = Sweep()
    for size in MTU_CHECK_SIZES:
        if deadline is not None and clock() > deadline:
            s.stop = f"out of time before trying {size}"
            return s
        for attempt in (1, 2):
            rec = check_size(probe, size)
            rec["attempt"] = attempt
            s.records.append(rec)
            if rec["outcome"] != FAIL:
                break
        if rec["outcome"] == PASS:
            s.best = size
            continue
        if rec["outcome"] == FAIL:
            s.complete = True
            s.stop = f"{rec['reason']} at {size}, twice"
        else:
            s.stop = f"{rec['reason']} (at {size})"
            s.direct = bool(rec.get("direct"))
        return s
    s.complete = True
    s.stop = "every size passed"
    return s


# ── what field setup does with a result ──────────────────────────────────────

def decide(result: Optional[Dict[str, Any]], current: str) -> Tuple[str, Optional[int], str]:
    """(status, size to save or None, message) for the job's result, given the
    profile's current gsm.mtu ("auto", "0" or a number). status: pass | warn | fail.

    - Saved only when the sweep was complete, a size passed, and the operator's
      confirm passed through a relay at that size: that size (never above MTU_CAP or
      below MTU_FLOOR, whatever the file says).
    - A direct path (during the sweep or the confirm) means the size wasn't tested
      over a relay: the current value stays if it is at most MTU_CAP, else MTU_CAP
      is saved (user, 2026-12-10). warn.
    - Anything else keeps the current value and fails the step, saying why."""
    if not result:
        return "fail", None, "the check left no result"
    if result.get("error"):
        return "fail", None, result["error"]
    sw = result.get("sweep") or {}
    best = sw.get("best")
    conf = result.get("confirm") or {}
    cur = int(current) if str(current).isdigit() and int(current) > 0 else None

    def direct_rule(why: str) -> Tuple[str, Optional[int], str]:
        if cur is not None and cur <= MTU_CAP:
            return "warn", None, f"{why}, so the size wasn't tested; the profile keeps {cur}"
        return "warn", MTU_CAP, f"{why}, so the size wasn't tested; the profile was above {MTU_CAP} " \
                                f"or automatic and is set to {MTU_CAP}"

    if sw.get("direct"):
        return direct_rule("the path to the server was direct, not through a relay")
    if not sw.get("complete"):
        return "fail", None, f"the check didn't finish: {sw.get('stop') or 'unknown'}; the profile is unchanged"
    if not best:
        return "fail", None, f"no size passed ({sw.get('stop')}); the profile is unchanged"
    if not isinstance(best, int) or not MTU_FLOOR <= best <= MTU_CAP:
        return "fail", None, f"the result names an impossible size ({best!r}); the profile is unchanged"
    if conf.get("direct"):
        return direct_rule("your SSH session went direct, not through a relay")
    if not conf.get("ok"):
        return "fail", None, (conf.get("reason") or "the confirm from your laptop wasn't done") \
            + f"; {best} passed the unit's own check but isn't saved without it"
    return "pass", best, f"{best} passed the unit's check and your SSH session"


# ── the confirm (runs as pi, over SSH from the operator's laptop) ────────────

def _job_dir() -> Optional[str]:
    try:
        with open(POINTER) as f:
            d = f.read().strip()
    except OSError:
        return None
    return d if d and os.path.isdir(d) else None


def job_phase(job: Optional[str]) -> str:
    st = _read_json(os.path.join(job, "state.json")) if job else None
    return (st or {}).get("phase", "")


def cmd_status(out=None) -> int:
    """'ready' (0), 'not ready yet' (2) or 'no check running' (3); reads no input."""
    out = out or sys.stdout
    job = _job_dir()
    phase = job_phase(job)
    if phase == "confirm":
        print("ready", file=out)
        return 0
    if job and phase in ("starting", "sweep"):
        print("not ready yet: the unit is still checking sizes; run it again in a minute", file=out)
        return 2
    print("no check running", file=out)
    return 3


def cmd_confirm(nonce: str, stdin=None, stdout=None, stderr=None,
                status_json: Optional[Callable[[], Dict[str, Any]]] = None) -> int:
    """Read MTU_CHECK_BYTES, write the marker, send MTU_CHECK_BYTES back. stdout
    carries only the data (the laptop counts it)."""
    stdin = stdin or sys.stdin.buffer
    stdout = stdout or sys.stdout.buffer
    stderr = stderr or sys.stderr
    job = _job_dir()
    if job_phase(job) != "confirm":
        print("not ready: run the status command first", file=stderr)
        return 2
    n = 0
    while n < MTU_CHECK_BYTES:
        chunk = stdin.read(min(65536, MTU_CHECK_BYTES - n))
        if not chunk:
            break
        n += len(chunk)
    if n != MTU_CHECK_BYTES:
        print(f"only {n} of {MTU_CHECK_BYTES} bytes arrived", file=stderr)
        return 4
    ssh = os.environ.get("SSH_CONNECTION", "")
    client = ssh.split()[0] if ssh else ""
    try:
        status = status_json() if status_json else _tailscale_status()
    except Exception:   # noqa: BLE001 - recorded as unknown
        status = {}
    marker = {"nonce": nonce, "at": _now(), "bytes": n, "ssh_connection": ssh, "client": client,
              "path": peer_path(status, ip_matcher(client)) if client else None}
    _write_json(os.path.join(job, "confirm", "marker.json"), marker)
    stdout.write(os.urandom(MTU_CHECK_BYTES))
    stdout.flush()
    return 0


def check_marker(marker: Optional[Dict[str, Any]], want_hash: str) -> Dict[str, Any]:
    """The confirm's verdict from its marker: ok only with the right nonce, every
    byte, and a session through a relay."""
    if not marker:
        return {"ok": False, "reason": "the confirm from your laptop wasn't done in time"}
    if nonce_hash(str(marker.get("nonce", ""))) != want_hash:
        return {"ok": False, "reason": "the confirm used a different code (an old command?)"}
    if marker.get("bytes") != MTU_CHECK_BYTES:
        return {"ok": False, "reason": "the confirm's data didn't all arrive"}
    path = marker.get("path")
    if not path:
        return {"ok": False, "reason": "couldn't tell how your laptop reached the unit"}
    if not path.get("relayed"):
        return {"ok": False, "direct": True, "reason": "your SSH session went direct, not through a relay"}
    return {"ok": True, "client": marker.get("client"), "path": path}


# ── the job (runs as root, detached, started by field setup) ─────────────────

def _run(argv: List[str], timeout: float = 60) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as e:
        return subprocess.CompletedProcess(argv, 1, "", str(e))


def _tailscale_status() -> Dict[str, Any]:
    return json.loads(_run(["tailscale", "status", "--json"], timeout=20).stdout or "{}")


def link_addresses(iface: str) -> List[str]:
    out = _run(["ip", "-o", "addr", "show", "dev", iface], timeout=10).stdout or ""
    return [_host(a.split("/")[0]) for a in re.findall(r"\binet6? (\S+)", out)]


class SystemProbe(Probe):
    """The real thing, on the unit, as root."""

    def __init__(self, tx, iface: str = CELLULAR_IFACE):
        self.tx, self.iface = tx, iface
        from urllib.parse import urlparse
        self.server_host = urlparse(tx.server_url).hostname or ""

    def set_mtu(self, size: int) -> bool:
        from tools.transmit_ip import set_link_mtu, link_mtu
        return set_link_mtu(self.iface, size) and link_mtu(self.iface) == size

    def reconnect(self) -> bool:
        if _run(["sudo", "-n", "systemctl", "restart", "tailscaled"], timeout=60).returncode != 0:
            return False
        end = time.monotonic() + 30
        while time.monotonic() < end:
            try:
                if _tailscale_status().get("BackendState") == "Running":
                    return True
            except ValueError:
                pass
            time.sleep(2)
        return False

    def wait_server(self, timeout_s: float) -> bool:
        return self.tx.wait_reachable(timeout_s)

    def default_iface(self) -> str:
        from tools.transmit_ip import default_route_iface
        return default_route_iface()

    def server_path(self) -> Optional[Dict[str, Any]]:
        try:
            return peer_path(_tailscale_status(), server_matcher(self.server_host))
        except ValueError:
            return None

    def relay_conn(self, relay: str) -> Optional[Dict[str, Any]]:
        try:
            derp = json.loads(_run(["tailscale", "debug", "derp-map"], timeout=20).stdout or "{}")
        except ValueError:
            return None
        ss = _run(["sudo", "-n", "ss", "-tin", "state", "established", "( dport = :443 )"], timeout=15).stdout
        return relay_connection(parse_ss(ss or ""), link_addresses(self.iface), derp_addresses(derp, relay))

    def transfer(self) -> Transfer:
        return bulk_transfer(self.tx._session, self.tx.server_url, self.tx.device_id, self.tx._auth_headers())


def _systemctl_active(unit: str) -> bool:
    return _run(["systemctl", "is-active", "--quiet", unit], timeout=15).returncode == 0


def cellular_busy() -> bool:
    """Another upload is using cellular now (it holds tools/lock_utils.py's users lock)."""
    import fcntl
    from tools.lock_utils import CELLULAR_USERS_LOCK
    try:
        fd = os.open(CELLULAR_USERS_LOCK, os.O_RDONLY)
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    except OSError:
        return True
    finally:
        os.close(fd)


def safety_timer_argv(unit: str, conn: str, setup: str, python: str, script: str) -> List[str]:
    """The system timer that, WINDOW_S after the job starts, takes cellular down and
    brings Wi-Fi back, whatever happened to the job (killed, hung, the unit's clock)."""
    return ["systemd-run", f"--unit={unit}", f"--on-active={WINDOW_S}", "--collect",
            python, script, "restore", conn, setup]


def restore(conn: str, setup: str, nm: Callable[..., subprocess.CompletedProcess] = None,
            take_down: bool = True) -> Dict[str, Any]:
    """Cellular down (USB released) unless take_down is False (the job's own cleanup has
    already left it to CellularUsers), and Wi-Fi back on the setup connection. Used by
    the job's cleanup and by the safety timer; harmless when already restored."""
    nm = nm or (lambda *a, timeout=60: _run(["nmcli", *a], timeout=timeout))
    out: Dict[str, Any] = {}
    if take_down:
        try:
            from tools.transmit_ip import cellular_down
            cellular_down(conn)
            out["cellular_down"] = True
        except Exception as e:  # noqa: BLE001 - reported; Wi-Fi still comes back
            out["cellular_down"] = f"failed: {e}"
    nm("device", "connect", WIFI_IFACE, timeout=60)
    restored = False
    for _ in range(3):
        if not setup or nm("--wait", "45", "connection", "up", setup, timeout=60).returncode == 0:
            restored = True
            break
        time.sleep(5)
    out["setup_restored"] = restored
    return out


class _Stop(Exception):
    """SIGTERM or SIGHUP: run the cleanup and stop."""


def _raise_stop(signum, _frame):
    raise _Stop(signal.Signals(signum).name)


def run_job(job: str, probe_factory: Callable[[Any], Probe] = SystemProbe) -> int:
    """The detached job (see the module doc). Writes state.json as it goes and
    result.json at the end, always restoring Wi-Fi and taking cellular down."""
    spec = _read_json(os.path.join(job, "job.json")) or {}
    conn, setup = spec.get("conn") or "Quectel", spec.get("setup") or ""
    res: Dict[str, Any] = {"started": _now(), "conn": conn, "setup": setup}
    state = os.path.join(job, "state.json")

    def phase(p: str) -> None:
        _write_json(state, {"phase": p, "at": _now()})

    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, _raise_stop)
    timer = f"field-setup-mtu-restore-{os.path.basename(job.rstrip('/'))}"
    users = None
    try:
        phase("starting")
        time.sleep(3)                       # let the interactive session print its notice
        if _systemctl_active("ticktalk"):
            res["error"] = "the app (ticktalk) is running: put the unit on hold first"
            return 1
        if cellular_busy():
            res["error"] = "an upload is using cellular right now: try again in a few minutes"
            return 1
        os.makedirs(POINTER_DIR, exist_ok=True)
        os.makedirs(os.path.join(job, "confirm"), exist_ok=True)
        try:
            os.remove(os.path.join(job, "confirm", "marker.json"))     # a rerun's old confirm doesn't count
        except FileNotFoundError:
            pass
        _give_to_pi(os.path.join(job, "confirm"))
        with open(POINTER, "w") as f:
            f.write(job)
        t = _run(safety_timer_argv(timer, conn, setup, sys.executable, os.path.abspath(__file__)))
        if t.returncode != 0:
            res["error"] = f"couldn't start the safety timer: {(t.stderr or t.stdout).strip()[-200:]}"
            return 1
        _run(["nmcli", "device", "disconnect", WIFI_IFACE], timeout=30)
        from tools import usb_power
        from tools.lock_utils import CellularUsers
        from tools.transmit_ip import IPTransmitter, cellular_down, cellular_up, power_on_modem
        try:
            cellular_down(conn)
        except Exception as e:  # noqa: BLE001 - it may simply have been down
            res["cellular_down_before"] = str(e)
        others = usb_power.holders()
        res["cold_start"] = not others
        if others:
            res["usb_holders"] = others
        time.sleep(10)
        power_on_modem()
        users = CellularUsers()
        users.join()
        if not cellular_up(conn, 90):
            res["error"] = "cellular didn't come up"
            return 1
        tx = IPTransmitter()
        probe = probe_factory(tx)
        # Start at the floor, so a profile above the path's (1500) can't stop Tailscale connecting
        probe.set_mtu(MTU_FLOOR)
        probe.reconnect()
        res["server_ok"] = probe.wait_server(SERVER_WAIT_S)
        phase("sweep")
        sw = sweep(probe, deadline=time.monotonic() + SWEEP_DEADLINE_S)
        res["sweep"] = {"best": sw.best, "complete": sw.complete, "stop": sw.stop, "direct": sw.direct,
                        "records": sw.records}
        if sw.best and sw.complete:
            rec = check_size_setup_only(probe, sw.best)
            res["confirm_setup"] = rec
            if rec.get("outcome") != PASS:
                res["confirm"] = {"ok": False, "reason": f"couldn't set up the confirm at {sw.best}: "
                                                         f"{rec.get('reason')}"}
            else:
                phase("confirm")
                res["confirm"] = wait_confirm(job, spec.get("nonce_hash", ""))
        return 0
    except _Stop as e:
        res["error"] = f"stopped ({e})"
        return 1
    except Exception as e:  # noqa: BLE001 - recorded; the cleanup still runs
        res["error"] = f"the check failed: {e}"
        return 1
    finally:
        phase("done")
        try:
            os.remove(POINTER)
        except OSError:
            pass
        left = False
        if users is not None:
            # As an upload does: cellular goes down now unless another upload joined meanwhile
            from tools.transmit_ip import cellular_down
            try:
                res["cellular_down"] = users.leave(True, teardown=lambda: cellular_down(conn))
                left = True
            except Exception as e:  # noqa: BLE001 - restore() takes it down instead
                res["cellular_down"] = f"failed: {e}"
        res["restore"] = restore(conn, setup, take_down=not left)
        _run(["systemctl", "stop", f"{timer}.timer"], timeout=15)
        res["finished"] = _now()
        _write_json(os.path.join(job, "result.json"), res)
        _give_to_pi(job)


def check_size_setup_only(probe: Probe, size: int) -> Dict[str, Any]:
    """Put the link back at the chosen size for the confirm: set it, reopen the
    relay connection, and check it announced the size. No transfer."""
    if not probe.set_mtu(size) or not probe.reconnect():
        return {"outcome": ERROR, "reason": f"couldn't set {size}"}
    if not probe.wait_server(SERVER_WAIT_S):
        return {"outcome": FAIL, "reason": "the server didn't answer"}
    path = probe.server_path()
    conn = probe.relay_conn(path["relay"]) if path and path.get("relay") else None
    want = expected_advmss(size, (conn or {}).get("local", ""))
    if not conn or conn.get("advmss") != want:
        return {"outcome": UNTESTED, "reason": "the relay connection didn't announce the size"}
    return {"outcome": PASS, "conn": conn}


def wait_confirm(job: str, want_hash: str, window_s: float = CONFIRM_WINDOW_S,
                 clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep
                 ) -> Dict[str, Any]:
    marker_path = os.path.join(job, "confirm", "marker.json")
    end = clock() + window_s
    while clock() < end:
        marker = _read_json(marker_path)
        if marker:
            return check_marker(marker, want_hash)
        sleep(3)
    return check_marker(None, want_hash)


def _give_to_pi(path: str) -> None:
    """Under root, pi owns the job's files: field setup reads them as pi, and the
    confirm, as pi, writes its marker into confirm/ (mode 0700, so no one else can)."""
    if os.geteuid() != 0:
        return
    try:
        import pwd
        pi = pwd.getpwnam("pi")
    except (ImportError, KeyError):
        return
    for root, dirs, files in os.walk(path):
        for name in [root] + [os.path.join(root, n) for n in dirs + files]:
            try:
                os.chown(name, pi.pw_uid, pi.pw_gid)
            except OSError:
                pass
            if os.path.basename(name) == "confirm" and os.path.isdir(name):
                try:
                    os.chmod(name, 0o700)
                except OSError:
                    pass


def main(argv: Optional[List[str]] = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    cmd = args.pop(0) if args else ""
    if cmd == "status":
        return cmd_status()
    if cmd == "confirm" and len(args) == 1:
        return cmd_confirm(args[0])
    if cmd == "job" and len(args) == 1:
        return run_job(args[0])
    if cmd == "restore" and len(args) == 2:
        print(json.dumps(restore(args[0], args[1])))
        return 0
    print("usage: cellular_mtu_check.py status | confirm NONCE | job DIR | restore CONN SETUP", file=sys.stderr)
    return 64


if __name__ == "__main__":
    sys.exit(main())
