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
   keeps the old one), check with `ss` that it announced the size's MSS (the
   connection to the server's relay region or this unit's home region), check
   the path to the server is relayed, then send and fetch MTU_CHECK_BYTES through
   the API (POST/GET /ip/devices/{id}/mtu-check). A size passes only if both
   transfers finish. A failing size gets one more try (a try that couldn't test
   the size doesn't count as a failure); a second failure stops the sweep, so the
   result is the largest size of an unbroken run of passes.
3. The confirm: at the chosen size, the operator's laptop runs a printed command
   over SSH through the relay: `confirm NONCE` receives MTU_CHECK_BYTES, leaves a
   marker and sends MTU_CHECK_BYTES back; `received NONCE N` then reports how many
   bytes the laptop got. The job needs both, so each direction is checked.
Field setup (tools/field_setup_steps.py) starts the job, prints the command and
applies the result to the cellular profile: the largest size that passed and was
confirmed, never above MTU_CAP.

Run as: `cellular_mtu_check.py job DIR UNIT` (root, from field setup: DIR holds
field setup's job.json, UNIT is the systemd unit's name), `status`, `confirm NONCE`
and `received NONCE N` (pi, from the operator's laptop over SSH), `restore CONN
SETUP` (root, the safety timer).

Files: the job, as root, writes only under STATE_DIR/UNIT (root's, readable by pi:
state.json, result.json) and RUN_DIR (the pointer to the running job); the confirm,
as pi, writes only in RUN_DIR/UNIT-confirm, which root creates for pi. Root never
writes into a folder pi owns, and opens pi's files without following symlinks.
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
#: What `ss` shows as advmss is the link MTU less the IP (IPv4 20, IPv6 40) and TCP (20)
#: headers, and less the TCP timestamp option (12) when the connection uses timestamps:
#: link 1500 shows 1448, 1400 shows 1348, 1360 shows 1308 (005, 2026-12-10). Some `ss`
#: builds print "ts" for such a connection; 005's doesn't, so without "ts" either value
#: counts (sizes are 10 or 20 apart, never 12, so no size can pass for another).
SS_MSS_OVERHEAD = {4: 40, 6: 60}
SS_TS_OPTION = 12
#: A transfer that gets no bytes for this long has stalled
TRANSFER_STALL_S = 20
#: Each direction of a transfer that takes longer than this in all has stalled too
TRANSFER_MAX_S = 60
#: The upload is sent in pieces this size (each must leave within the connect timeout)
UPLOAD_PIECE = 8192
#: How long the job waits for the server after Tailscale (re)starts
SERVER_WAIT_S = 60
#: Tailscale must be running again this soon after its restart, or the size fails: at a
#: size the path can't carry, its own connections stall (005 at 1440 took 42 s,
#: 2026-12-10; at 1430 and below, about 2 s)
RECONNECT_S = 30
#: What Probe.reconnect returns
RECONNECTED, RESTART_FAILED, NOT_RUNNING = "running", "restart failed", "not running"
#: When no relay connection shows in `ss` (or it shows no advmss) after Tailscale is
#: back, look this many times in all, this far apart, before calling the try untested
#: (005, 2026-12-20: "advmss not found" on 4 of ~12 tries; no restart, no data)
RELAY_LOOKUPS, RELAY_LOOKUP_WAIT_S = 3, 2.0
#: Tries at setting up the confirm (the sweep gives an untested or failed size a second
#: try too), and the time one try may take (reconnect, server wait, lookups)
CONFIRM_SETUP_TRIES, CONFIRM_SETUP_S = 2, 120
#: How long the job waits for the operator's confirm at the chosen size
CONFIRM_WINDOW_S = 300
#: Wi-Fi comes back by itself this long after the job starts (the safety timer) ...
WINDOW_S = 18 * 60
#: ... and systemd stops the job after this long (SIGTERM), ...
JOB_KILL_S = 20 * 60
#: ... giving its cleanup this long before SIGKILL (field setup sets TimeoutStopSec;
#: the cleanup's own timeouts add up to about 480 s at worst: cellular_down ~155 s with
#: its locks, restore 250 s, tailscaled 60 s, the timer 15 s)
JOB_STOP_S = 540
#: Time kept free at the end of the window: no try starts after WINDOW_S less this
#: (room for one try, setting up the confirm, the shortest confirm and a margin)
SWEEP_RESERVE_S = 150 + 120 + 120 + 60
#: The shortest confirm window worth opening, and the margin left before the timer
CONFIRM_MIN_S, CONFIRM_MARGIN_S = 120, 60
#: Root's folder for each job's state and result (pi reads them)
STATE_DIR = "/var/lib/field-setup-mtu"
#: The running job's name, and the confirm's folders (/run is cleared at boot)
RUN_DIR = "/run/field-setup-mtu"
POINTER = os.path.join(RUN_DIR, "current")
#: Names field setup gives the job's systemd unit
UNIT_RE = re.compile(r"^field-setup-mtu-[0-9a-z-]{1,40}$")
CELLULAR_IFACE = "wwan0"
WIFI_IFACE = "wlan0"
#: The remote access session's state (tools/remote_debug.py): no check while one is on, since the
#: cleanup takes cellular down under a session that still counts on it (#430 final review)
REMOTE_STATE = os.path.join(_REPO, "data", "remote_debug.json")
#: remote_debug's lock: held while the pointer is written and the session looked for, so a
#: session start (which decides under it whether to defer) can't slip between the two.
#: Opened read-only; created here only if remote_debug has never run, and then given to pi
#: (root mustn't own the file pi opens read-write)
REMOTE_LOCK = os.path.join(_REPO, "data", "remote_debug.lock")
REMOTE_LOCK_WAIT_S = 20       # a session start holds it for minutes: then refuse, as a session would
#: systemctl is-active answers for a unit still doing something (a job in its cleanup is
#: "deactivating"), as remote_debug.BUSY_STATES and field_setup_steps._mtu_job_running
BUSY_STATES = ("active", "activating", "deactivating", "reloading")

# Outcomes of one size
PASS, FAIL, UNTESTED, ERROR = "pass", "fail", "untested", "error"


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def _write_json(path: str, data: Dict[str, Any]) -> None:
    """Written whole or not at all (a reader never sees half a file), readable by
    all, into a new file that is never a symlink."""
    tmp = f"{path}.{os.getpid()}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, path)


#: The largest JSON file read (root reads pi's files: no huge ones)
JSON_MAX_BYTES = 65536


def _read_json(path: str) -> Optional[Dict[str, Any]]:
    """A JSON object from path, or None. Only a regular file, not through a symlink,
    never blocking (a FIFO), at most JSON_MAX_BYTES: root reads pi's files."""
    import stat
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        raw = os.read(fd, JSON_MAX_BYTES + 1)
        if len(raw) > JSON_MAX_BYTES:
            return None
        data = json.loads(raw.decode("utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None
    finally:
        os.close(fd)


def state_dir(unit: str) -> str:
    return os.path.join(STATE_DIR, unit)


def result_path(unit: str) -> str:
    return os.path.join(state_dir(unit), "result.json")


def confirm_dir(unit: str) -> str:
    return os.path.join(RUN_DIR, f"{unit}-confirm")


def _root_dir(path: str, mode: int = 0o755) -> None:
    """Make path (if missing) and check it is root's own folder, not a symlink."""
    import stat
    try:
        os.mkdir(path, mode)
    except FileExistsError:
        pass
    st = os.lstat(path)
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != 0 or st.st_mode & 0o022:
        raise RuntimeError(f"{path} isn't a folder only root can write")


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
    mss: what this end sends; pmtu: the path MTU it uses; ts: timestamps in use)."""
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
            if re.search(r"(?<![a-z_:])ts(?![a-z_:])", line):
                conns[-1]["ts"] = True
    return [c for c in conns if c]


def home_relay(status: Dict[str, Any]) -> str:
    """This unit's own home relay region code (`tailscale status --json` Self.Relay), or ""."""
    return str((status.get("Self") or {}).get("Relay") or "")


def relay_regions(server_relay: str, home: str) -> List[str]:
    """The relay regions whose connection counts: the server's, and this unit's own home
    region. Tailscale may carry the traffic over either (005, 2026-12-20: server nyc,
    home iad; the connection that announced the size went to iad, so a lookup of nyc
    alone found nothing). Both are opened over the link after the restart at the size."""
    return [r for i, r in enumerate((server_relay, home)) if r and r not in (server_relay, home)[:i]]


def relay_connection(conns: List[Dict[str, Any]], local_addrs: List[str], relay_addrs: List[str]
                     ) -> Optional[Dict[str, Any]]:
    """The relay connection Tailscale uses over the cellular link: from one of the
    link's own addresses (ss doesn't show the interface) to one of the relay
    regions' nodes (relay_regions), on port 443."""
    for c in conns:
        if c.get("remote_port") == 443 and c.get("local") in local_addrs and c.get("remote") in relay_addrs:
            return c
    return None


def expected_advmss(size: int, addr: str, ts: bool = True) -> int:
    try:
        version = ipaddress.ip_address(addr).version
    except ValueError:
        version = 4
    return size - SS_MSS_OVERHEAD[version] - (SS_TS_OPTION if ts else 0)


def announced(conn: Optional[Dict[str, Any]], size: int) -> bool:
    """The relay connection announced the MSS of a link MTU of size: with timestamps
    if `ss` showed "ts", else with or without them (see SS_TS_OPTION)."""
    if not conn:
        return False
    local = conn.get("local", "")
    want = {expected_advmss(size, local, True)}
    if not conn.get("ts"):
        want.add(expected_advmss(size, local, False))
    return conn.get("advmss") in want


# ── the bulk transfer through the API ────────────────────────────────────────

@dataclass
class Transfer:
    ok: bool
    reason: str = ""
    http_error: bool = False        # the server refused (429, 401, 5xx): not a stall
    up_s: Optional[float] = None
    down_s: Optional[float] = None


class _TooSlow(Exception):
    pass


class _Upload:
    """The upload body, read in UPLOAD_PIECE pieces (each piece gets the socket's
    own timeout) and stopped once max_s has passed. Has a length, so it is sent with
    a Content-Length."""

    def __init__(self, body: bytes, max_s: float, clock: Callable[[], float]):
        self.body, self.pos, self.clock = body, 0, clock
        self.end = clock() + max_s

    def __len__(self) -> int:
        return len(self.body) - self.pos

    def read(self, n: int = -1) -> bytes:
        if self.pos and self.clock() > self.end:
            raise _TooSlow()
        n = UPLOAD_PIECE if n is None or n < 0 else min(n, UPLOAD_PIECE)
        piece = self.body[self.pos:self.pos + n]
        self.pos += len(piece)
        return piece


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
        r = session.post(url, data=_Upload(body, max_s, clock), timeout=(15, stall_s),
                         headers={**headers, "Content-Type": "application/octet-stream"})
    except _TooSlow:
        return Transfer(False, f"upload too slow (more than {max_s} s)")
    except requests.RequestException as e:
        if isinstance(e.__context__, _TooSlow) or isinstance(getattr(e, "__cause__", None), _TooSlow):
            return Transfer(False, f"upload too slow (more than {max_s} s)")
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
    def reconnect(self) -> str: raise NotImplementedError     # RECONNECTED, RESTART_FAILED or NOT_RUNNING
    def wait_server(self, timeout_s: float) -> bool: raise NotImplementedError
    def default_iface(self) -> str: raise NotImplementedError
    def server_path(self) -> Optional[Dict[str, Any]]: raise NotImplementedError
    def relay_conn(self, relay: str) -> Optional[Dict[str, Any]]: raise NotImplementedError
    def transfer(self) -> Transfer: raise NotImplementedError

    def relay_lookup(self) -> Optional[Dict[str, Any]]:
        """What the last relay_conn saw (addresses and port-443 connections), or None."""
        return None

    def pause(self, seconds: float) -> None:
        time.sleep(seconds)


def find_relay_conn(probe: Probe, relay: str) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """The relay connection and, when it wasn't found, what the lookups saw. Looks
    again (RELAY_LOOKUPS in all) only while no connection with an advmss shows: a
    connection that announced another size is a verdict, not a slow start."""
    conn: Optional[Dict[str, Any]] = None
    seen: List[Dict[str, Any]] = []
    for n in range(RELAY_LOOKUPS):
        if n:
            probe.pause(RELAY_LOOKUP_WAIT_S)
        conn = probe.relay_conn(relay)
        if conn and conn.get("advmss") is not None:
            break
        look = probe.relay_lookup()
        if look is not None:
            seen.append(look)
    if conn and conn.get("advmss") is not None:
        return conn, ({"misses": len(seen), "lookups": seen} if seen else None)
    return conn, {"misses": RELAY_LOOKUPS, "lookups": seen}


def check_size(probe: Probe, size: int) -> Dict[str, Any]:
    """One try at one size: its record, with outcome PASS, FAIL (the transfer stalled
    or the server didn't answer: the path didn't carry this size), UNTESTED (the
    size wasn't what was tested: a direct path, Wi-Fi took the route, or the relay
    connection didn't announce the size) or ERROR (the check itself couldn't run)."""
    rec: Dict[str, Any] = {"size": size, "at": _now()}
    if not probe.set_mtu(size):
        return {**rec, "outcome": ERROR, "reason": f"could not set the link's MTU to {size}"}
    r = probe.reconnect()
    if r == NOT_RUNNING:
        return {**rec, "outcome": FAIL, "reason": f"Tailscale didn't connect within {RECONNECT_S} s"}
    if r != RECONNECTED:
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
    conn, lookup = find_relay_conn(probe, path["relay"])
    rec["conn"] = conn
    if lookup:
        rec["relay_lookup"] = lookup
    if not announced(conn, size):
        return {**rec, "outcome": UNTESTED, "reason": "Tailscale's relay connection didn't take this size",
                "detail": f"advmss {(conn or {}).get('advmss', 'not found')}, expected "
                          f"{expected_advmss(size, (conn or {}).get('local', ''))}"
                          f"{'' if (conn or {}).get('ts') else ' or ' + str(expected_advmss(size, (conn or {}).get('local', ''), False))}"}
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
          clock: Callable[[], float] = time.monotonic, into: Optional[Sweep] = None) -> Sweep:
    """Try each size, smallest first, until one fails twice (see the module doc). A
    size gets up to three tries: it stops at a pass, an error, a direct path, a
    second failure, or two tries with neither a failure nor a pass. No try starts
    after deadline. Fills `into` as it goes, so a stopped job still has its tries."""
    s = into if into is not None else Sweep()
    for size in MTU_CHECK_SIZES:
        fails = 0
        for attempt in (1, 2, 3):
            if deadline is not None and clock() > deadline:
                s.stop = f"out of time before trying {size}"
                return s
            rec = check_size(probe, size)
            rec["attempt"] = attempt
            s.records.append(rec)
            fails += rec["outcome"] == FAIL
            if rec["outcome"] in (PASS, ERROR) or rec.get("direct") or fails == 2:
                break
            if attempt == 2 and not fails:
                break                   # untested twice: a third try won't change that
        if rec["outcome"] == PASS:
            s.best = size
            continue
        if rec["outcome"] == FAIL:
            s.complete = True
            fails = sum(1 for r in s.records if r["size"] == size and r["outcome"] == FAIL)
            s.stop = f"{rec['reason']} at {size}" + (", twice" if fails > 1 else "")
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

def running_unit() -> Optional[str]:
    """The running job's unit name, from the pointer root wrote, or None."""
    try:
        with open(POINTER) as f:
            unit = f.read().strip()
    except OSError:
        return None
    return unit if UNIT_RE.match(unit) else None


def job_state(unit: Optional[str]) -> Dict[str, Any]:
    return (_read_json(os.path.join(state_dir(unit), "state.json")) if unit else None) or {}


def cmd_status(out=None, clock: Callable[[], float] = time.time) -> int:
    """'ready' (0), 'not ready yet' (2) or 'no check running' (3); reads no input."""
    out = out or sys.stdout
    unit = running_unit()
    st = job_state(unit)
    phase = st.get("phase", "")
    if phase == "confirm":
        left = int(max(0, (st.get("confirm_until") or 0) - clock()) // 60)
        print(f"ready ({left} min left)" if st.get("confirm_until") else "ready", file=out)
        return 0
    if unit and phase in ("starting", "sweep"):
        print("not ready yet: the unit is still checking sizes; run the command again in a minute", file=out)
        return 2
    print("no check running" + (" (it has finished; the unit's Wi-Fi is coming back)" if phase == "done" else ""),
          file=out)
    return 3


def _confirm_gate(nonce: str, stderr) -> Optional[str]:
    """The running job's unit if it is waiting for this code's confirm; else None,
    with the reason on stderr."""
    unit = running_unit()
    if job_state(unit).get("phase") != "confirm":
        print("not ready: run the status command first", file=stderr)
        return None
    spec = _read_json(os.path.join(state_dir(unit), "spec.json")) or {}
    if nonce_hash(nonce) != spec.get("nonce_hash"):
        print("wrong code: this isn't the command field setup printed for the running check", file=stderr)
        return None
    return unit


def cmd_confirm(nonce: str, stdin=None, stdout=None, stderr=None,
                status_json: Optional[Callable[[], Dict[str, Any]]] = None) -> int:
    """Read MTU_CHECK_BYTES, write the marker, send MTU_CHECK_BYTES back. stdout
    carries only the data (the laptop counts it). A wrong code or a short upload
    leaves nothing, so the operator can run the command again."""
    stdin = stdin or sys.stdin.buffer
    stdout = stdout or sys.stdout.buffer
    stderr = stderr or sys.stderr
    unit = _confirm_gate(nonce, stderr)
    if not unit:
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
    folder = confirm_dir(unit)
    try:
        os.remove(os.path.join(folder, "received.json"))     # from an earlier try
    except FileNotFoundError:
        pass
    marker = {"nonce": nonce, "at": _now(), "bytes": n, "ssh_connection": ssh, "client": client,
              "path": peer_path(status, ip_matcher(client)) if client else None}
    _write_json(os.path.join(folder, "marker.json"), marker)
    stdout.write(os.urandom(MTU_CHECK_BYTES))
    stdout.flush()
    return 0


def cmd_received(nonce: str, count: str, out=None, stderr=None) -> int:
    """The laptop's report of how many bytes the confirm sent back: the job finishes
    the confirm when this arrives."""
    out = out or sys.stdout
    stderr = stderr or sys.stderr
    unit = _confirm_gate(nonce, stderr)
    if not unit:
        return 2
    folder = confirm_dir(unit)
    if not _read_json(os.path.join(folder, "marker.json")):
        print("the confirm didn't run: run the whole command again", file=stderr)
        return 4
    try:
        n = int(str(count).strip())
    except ValueError:
        n = -1
    _write_json(os.path.join(folder, "received.json"), {"bytes": n, "at": _now()})
    if n == MTU_CHECK_BYTES:
        print(f"Done: {n} bytes each way. The unit's Wi-Fi comes back within a few minutes; then run "
              "field_setup.py again to see the result.", file=out)
    else:
        print(f"Only {n} of {MTU_CHECK_BYTES} bytes reached your laptop: this size fails. The unit's Wi-Fi "
              "comes back within a few minutes; then run field_setup.py again.", file=out)
    return 0


def check_marker(marker: Optional[Dict[str, Any]], want_hash: str,
                 received: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """The confirm's verdict from its marker and the laptop's report: ok only with
    the right code, every byte both ways, and a session through a relay."""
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
    if not received:
        return {"ok": False, "reason": "your laptop didn't report what it received (the command's last part)"}
    if received.get("bytes") != MTU_CHECK_BYTES:
        return {"ok": False, "reason": f"only {received.get('bytes')} of {MTU_CHECK_BYTES} bytes from the "
                                       "unit reached your laptop"}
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

    def reconnect(self) -> str:
        _run(["ip", "route", "flush", "cache"], timeout=15)     # no path MTU learned at another size
        if _run(["sudo", "-n", "systemctl", "restart", "tailscaled"], timeout=60).returncode != 0:
            return RESTART_FAILED
        end = time.monotonic() + RECONNECT_S
        while time.monotonic() < end:
            try:
                if _tailscale_status().get("BackendState") == "Running":
                    return RECONNECTED
            except ValueError:
                pass
            time.sleep(2)
        return NOT_RUNNING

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
            self._last_lookup = {"at": _now(), "relay": relay, "error": "the relay map couldn't be read"}
            return None
        try:
            home = home_relay(_tailscale_status())
        except ValueError:
            home = ""
        regions = relay_regions(relay, home)
        by_region = {r: derp_addresses(derp, r) for r in regions}
        relays = [a for r in regions for a in by_region[r]]
        ss = _run(["sudo", "-n", "ss", "-tin", "state", "established", "( dport = :443 )"], timeout=15).stdout
        conns, local = parse_ss(ss or ""), link_addresses(self.iface)
        # Kept for the record of a try that finds no relay connection (relay_lookup)
        self._last_lookup = {"at": _now(), "link_addrs": local, "relay": relay, "home_relay": home,
                             "relay_addrs": relays,
                             "port_443": [{k: c.get(k) for k in ("local", "local_port", "remote", "advmss")}
                                          for c in conns][:20]}
        conn = relay_connection(conns, local, relays)
        if conn:
            conn = {**conn, "region": next((r for r in regions if conn.get("remote") in by_region[r]), "")}
        return conn

    def relay_lookup(self) -> Optional[Dict[str, Any]]:
        return getattr(self, "_last_lookup", None)

    def transfer(self) -> Transfer:
        return bulk_transfer(self.tx._session, self.tx.server_url, self.tx.device_id, self.tx._auth_headers())


def _systemctl_active(unit: str) -> bool:
    return _run(["systemctl", "is-active", "--quiet", unit], timeout=15).returncode == 0


def claim_cellular() -> Optional[int]:
    """tools/lock_utils.py's cellular users lock, held exclusively (an fd), or None if
    an upload is using cellular now. Held while the job restarts cellular, so no
    upload starts on it meanwhile (one that tries waits, in CellularUsers.join)."""
    import fcntl
    from tools.lock_utils import CELLULAR_USERS_LOCK
    try:
        fd = os.open(CELLULAR_USERS_LOCK, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o666)
    except OSError:
        try:
            fd = os.open(CELLULAR_USERS_LOCK, os.O_RDONLY | os.O_NOFOLLOW)
        except OSError:
            return -1               # no coordination possible: as CellularUsers does, go ahead
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fd
    except OSError:
        os.close(fd)
        return None


def release_claim(fd: Optional[int]) -> None:
    if fd is not None and fd >= 0:
        os.close(fd)                # closing the only fd releases the lock


def safety_timer_argv(unit: str, conn: str, setup: str, python: str, script: str) -> List[str]:
    """The system timer that, WINDOW_S after the job starts, takes cellular down and
    brings Wi-Fi back, whatever happened to the job (killed, hung, the unit's clock)."""
    return ["systemd-run", f"--unit={unit}", f"--on-active={WINDOW_S}", "--collect",
            python, script, "restore", conn, setup]


def _check_busy(unit: str) -> bool:
    """That check's job, safety timer or restore is still doing something (or systemctl
    gave no answer)."""
    for u in (f"{unit}.service", f"{unit}-restore.service"):
        state = (_run(["systemctl", "is-active", u], timeout=15).stdout or "").strip()
        if not state or state in BUSY_STATES:     # no answer (a timeout) counts as busy
            return True
    # The safety timer only while it hasn't fired (as remote_debug.mtu_check_running)
    sub = (_run(["systemctl", "show", "-p", "SubState", "--value", f"{unit}-restore.timer"],
                timeout=15).stdout or "").strip()
    return not sub or sub == "waiting"


def _take_remote_lock(wait_s: float = None) -> Optional[int]:
    """remote_debug's lock (an fd; -1 if its folder doesn't exist), or None if it stayed busy
    for wait_s."""
    import fcntl
    wait_s = REMOTE_LOCK_WAIT_S if wait_s is None else wait_s
    try:
        fd = os.open(REMOTE_LOCK, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        try:
            # remote_debug has never run here: make the file it would make (0664, pi's)
            fd = os.open(REMOTE_LOCK, os.O_RDONLY | os.O_CREAT | os.O_NOFOLLOW, 0o664)
            _fchown_pi(fd)            # by the open fd: pi can't swap the path meanwhile
        except FileNotFoundError:
            return -1
    end = time.monotonic() + wait_s
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fd
        except OSError:
            if time.monotonic() >= end:
                os.close(fd)
                return None
            time.sleep(0.5)


def _write_pointer(unit: str) -> None:
    """In one step (a new file renamed over), so a reader never sees it empty or half written."""
    tmp = f"{POINTER}.tmp.{os.getpid()}"
    with open(tmp, "w") as f:
        f.write(unit)
    os.replace(tmp, POINTER)


def _remote_session_active() -> bool:
    """A remote access session is on and not past its end (as last_downlink_check reads it)."""
    try:
        from tools.remote_debug import session_in_force
        with open(REMOTE_STATE) as f:
            return session_in_force(json.load(f))
    except (OSError, ValueError):
        return False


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
    # `device disconnect` (the job's start) also turns the device's autoconnect off, and only
    # a connect that succeeds turns it back on: set it, so Wi-Fi rejoins by itself later if no
    # known network is in range now (#430 final review)
    nm("device", "set", WIFI_IFACE, "autoconnect", "yes", timeout=30)
    nm("device", "connect", WIFI_IFACE, timeout=60)
    restored = False
    for _ in range(3):
        if not setup or nm("--wait", "45", "connection", "up", setup, timeout=60).returncode == 0:
            restored = True
            break
        time.sleep(5)
    out["setup_restored"] = restored
    _run(["systemctl", "start", "tailscaled"], timeout=60)     # running, whatever the sweep left
    return out


class _Stop(BaseException):
    """SIGTERM or SIGHUP: run the cleanup and stop. A BaseException, so code that
    catches Exception (power_on_modem, for one) can't swallow it."""


def _raise_stop(signum, _frame):
    raise _Stop(signal.Signals(signum).name)


def run_job(job: str, unit: str, probe_factory: Callable[[Any], Probe] = SystemProbe,
            clock: Callable[[], float] = time.monotonic) -> int:
    """The detached job (see the module doc). Reads field setup's job.json from job;
    writes state.json as it goes and result.json at the end under STATE_DIR/unit.
    Undoes what it changed (Wi-Fi off, cellular up), and nothing if it refused to start."""
    t0 = clock()
    timer_end = t0 + WINDOW_S
    if not UNIT_RE.match(unit or ""):
        print(f"bad unit name {unit!r}", file=sys.stderr)
        return 64
    _root_dir(STATE_DIR)
    _root_dir(RUN_DIR)
    out = state_dir(unit)
    os.mkdir(out, 0o755)                    # a new folder for each run: never an old one
    spec = _read_json(os.path.join(job, "job.json")) or {}
    conn = spec.get("conn") if isinstance(spec.get("conn"), str) and spec.get("conn") else "Quectel"
    setup = spec.get("setup") if isinstance(spec.get("setup"), str) else ""
    want_hash = str(spec.get("nonce_hash") or "")
    _write_json(os.path.join(out, "spec.json"), {"conn": conn, "setup": setup, "nonce_hash": want_hash})
    res: Dict[str, Any] = {"started": _now(), "conn": conn, "setup": setup}
    state = os.path.join(out, "state.json")

    def phase(p: str, **extra: Any) -> None:
        _write_json(state, {"phase": p, "at": _now(), **extra})

    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, _raise_stop)
    timer = f"{unit}-restore"
    users = None
    claim: Optional[int] = None
    changed = False                         # Wi-Fi or cellular touched: the cleanup undoes it
    partial = Sweep()                       # the sweep's tries so far, kept if the job is stopped
    pointed = False                         # this job wrote the pointer (a refused job mustn't remove another's)
    try:
        phase("starting")
        time.sleep(3)                       # let the interactive session print its notice
        if _systemctl_active("ticktalk"):
            res["error"] = "the app (ticktalk) is running: put the unit on hold first"
            return 1
        remote_lock = _take_remote_lock()
        if remote_lock is None:
            res["error"] = ("a remote access session is starting or stopping: wait until it is on "
                            "or over, then repeat")
            return 1
        try:
            other = running_unit()
            if other and other != unit and _check_busy(other):
                res["error"] = f"another cellular check ({other}) is running: wait until it ends"
                return 1
            # The pointer before the session check, both under remote_debug's lock: a session
            # requested from here on is deferred until the cleanup is over
            # (remote_debug.mtu_check_running); one already on refuses the check below
            _write_pointer(unit)
            pointed = True
            session_on = _remote_session_active()
        finally:
            if remote_lock >= 0:
                os.close(remote_lock)
        if session_on:
            # The session's link isn't a cellular user, so the cleanup would take cellular down
            # under it: a cellular-only unit would be unreachable until the session ends
            res["error"] = ("a remote access session is on: end it (tools/remote_debug.py stop, or "
                            "End remote debug on the dashboard) or wait until it ends, then repeat")
            return 1
        claim = claim_cellular()
        if claim is None:
            res["error"] = "an upload is using cellular right now: try again in a few minutes"
            return 1
        folder = confirm_dir(unit)
        os.mkdir(folder, 0o700)             # new, in root's folder: pi writes the confirm here
        _chown_pi(folder)
        t = _run(safety_timer_argv(timer, conn, setup, sys.executable, os.path.abspath(__file__)))
        if t.returncode != 0:
            res["error"] = f"couldn't start the safety timer: {(t.stderr or t.stdout).strip()[-200:]}"
            return 1
        changed = True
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
        up = cellular_up(conn, 90)
        # From here on an upload may share cellular, as with any other upload
        release_claim(claim)
        claim = None
        users = CellularUsers()
        users.join()
        if not up:
            res["error"] = "cellular didn't come up"
            return 1
        tx = IPTransmitter()
        probe = probe_factory(tx)
        # Start at the floor, so a profile above the path's (1500) can't stop Tailscale connecting
        probe.set_mtu(MTU_FLOOR)
        probe.reconnect()
        res["server_ok"] = probe.wait_server(SERVER_WAIT_S)
        phase("sweep")
        sw = sweep(probe, deadline=timer_end - SWEEP_RESERVE_S, clock=clock, into=partial)
        res["sweep"] = {"best": sw.best, "complete": sw.complete, "stop": sw.stop, "direct": sw.direct,
                        "records": sw.records}
        if sw.best and sw.complete:
            rec = check_size_setup_only(probe, sw.best, time_left=lambda: timer_end - clock())
            res["confirm_setup"] = rec
            window = min(CONFIRM_WINDOW_S, timer_end - CONFIRM_MARGIN_S - clock())
            if rec.get("outcome") != PASS:
                res["confirm"] = {"ok": False, "reason": f"couldn't set up the confirm at {sw.best}: "
                                                         f"{rec.get('reason')}"}
            elif window < CONFIRM_MIN_S:
                res["confirm"] = {"ok": False, "reason": "out of time for the confirm from your laptop"}
            else:
                phase("confirm", confirm_until=time.time() + window)
                res["confirm"] = wait_confirm(folder, want_hash, window_s=window, clock=clock)
        return 0
    except _Stop as e:
        res["error"] = f"the check was stopped before it finished ({e})"
        return 1
    except Exception as e:  # noqa: BLE001 - recorded; the cleanup still runs
        res["error"] = f"the check failed: {e}"
        return 1
    finally:
        # A second signal mustn't cut the cleanup short (systemd allows JOB_STOP_S for it)
        for sig in (signal.SIGTERM, signal.SIGHUP):
            signal.signal(sig, signal.SIG_IGN)
        try:
            phase("done")
        except OSError as e:
            res["phase_done"] = f"failed: {e}"
        release_claim(claim)
        if changed:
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
        # Only now, with cellular and Wi-Fi restored: a deferred remote session starts after this
        if pointed and running_unit() == unit:
            try:
                os.remove(POINTER)
            except OSError:
                pass
        if "sweep" not in res and partial.records:
            # Stopped mid-sweep: keep the tries; never complete, so nothing is saved from them
            res["sweep"] = {"best": partial.best, "complete": False, "stop": "the check was stopped mid-sweep",
                            "direct": partial.direct, "records": partial.records}
        res["finished"] = _now()
        _write_json(os.path.join(out, "result.json"), res)


def _setup_try(probe: Probe, size: int) -> Dict[str, Any]:
    if not probe.set_mtu(size) or probe.reconnect() != RECONNECTED:
        return {"outcome": ERROR, "reason": f"couldn't set {size}"}
    if not probe.wait_server(SERVER_WAIT_S):
        return {"outcome": FAIL, "reason": "the server didn't answer"}
    if probe.default_iface() != CELLULAR_IFACE:
        return {"outcome": UNTESTED, "reason": "the default route isn't cellular"}
    path = probe.server_path()
    if not path or not path.get("relay"):
        return {"outcome": UNTESTED, "reason": "the path to the server isn't through a relay"}
    conn, lookup = find_relay_conn(probe, path["relay"])
    rec: Dict[str, Any] = {"conn": conn}
    if lookup:
        rec["relay_lookup"] = lookup
    if not announced(conn, size):
        return {**rec, "outcome": UNTESTED, "reason": "Tailscale's relay connection didn't take the size"}
    return {**rec, "outcome": PASS}


def check_size_setup_only(probe: Probe, size: int, time_left: Optional[Callable[[], float]] = None
                          ) -> Dict[str, Any]:
    """Put the link back at the chosen size for the confirm: set it, reopen the
    relay connection, and check it announced the size. No transfer. An untested or
    failed try gets a second one (as in the sweep) while time_left() still holds
    another try and the shortest confirm; an error doesn't."""
    tries: List[Dict[str, Any]] = []
    for attempt in range(1, CONFIRM_SETUP_TRIES + 1):
        if attempt > 1 and time_left is not None and \
                time_left() < CONFIRM_SETUP_S + CONFIRM_MIN_S + CONFIRM_MARGIN_S:
            break
        rec = _setup_try(probe, size)
        rec["attempt"] = attempt
        tries.append(rec)
        if rec["outcome"] in (PASS, ERROR):
            break
    out = dict(tries[-1])
    if len(tries) > 1:
        out["tries"] = tries[:-1]
    return out


def wait_confirm(folder: str, want_hash: str, window_s: float = CONFIRM_WINDOW_S,
                 clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep
                 ) -> Dict[str, Any]:
    """Wait for the laptop's report (received.json, after the marker); the verdict."""
    end = clock() + window_s
    marker = None
    while clock() < end:
        marker = _read_json(os.path.join(folder, "marker.json"))
        received = _read_json(os.path.join(folder, "received.json"))
        if marker and received:
            return check_marker(marker, want_hash, received)
        sleep(3)
    return check_marker(marker, want_hash, None)


def _fchown_pi(fd: int) -> None:
    """Give pi a file root just made, through its open fd."""
    if os.geteuid() != 0:
        return
    import pwd
    pi = pwd.getpwnam("pi")
    os.fchown(fd, pi.pw_uid, pi.pw_gid)


def _chown_pi(path: str) -> None:
    """Give pi a folder root just made (not a symlink: lchown)."""
    if os.geteuid() != 0:
        return
    import pwd
    pi = pwd.getpwnam("pi")
    os.chown(path, pi.pw_uid, pi.pw_gid, follow_symlinks=False)


def main(argv: Optional[List[str]] = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    cmd = args.pop(0) if args else ""
    if cmd == "status":
        return cmd_status()
    if cmd == "confirm" and len(args) == 1:
        return cmd_confirm(args[0])
    if cmd == "received" and len(args) == 2:
        return cmd_received(args[0], args[1])
    if cmd == "job" and len(args) == 2:
        return run_job(args[0], args[1])
    if cmd == "restore" and len(args) == 2:
        print(json.dumps(restore(args[0], args[1])))
        return 0
    print("usage: cellular_mtu_check.py status | confirm NONCE | received NONCE N | job DIR UNIT "
          "| restore CONN SETUP", file=sys.stderr)
    return 64


if __name__ == "__main__":
    sys.exit(main())
