"""How many captures a wake starts (SU #354, #359).

The capture graph's clock (ticktalk_main.get_time) fires every 60 s for as long
as the runtime runs, and call_shutdown() powers the unit off once
shutdown_iteration_limit iterations have reached it. Iterations that started
before that kept going: a slow first upload (cellular coming up) or the GPS
window wait in call_shutdown let a third and fourth capture start, and the
shutdown cut their uploads short, so their readings went out a wake later.

The gate counts the iterations started by this runtime and lets get_time start a
new one only while the wake still needs it:

- always in emergency mode, or with auto_shutdown_enabled false;
- otherwise while fewer than shutdown_iteration_limit (plus any granted extra)
  have started. call_shutdown() grants one more whenever an iteration at or past
  the limit does not shut down (a remote access session keeping the unit up,
  emergency mode just turned off), so a later iteration asks again.

A capture that hangs before call_shutdown() (a wedged upload or lock) would
otherwise hold the wake open: the gate skips every later firing, the count never
reaches the limit, and the skipped firings keep systemd's watchdog fed. So when a
capture is still out and nothing has started or reached call_shutdown() for
STUCK_S, one more starts, whose call_shutdown() counts as before the gate.

A skipped iteration still flows through the graph, as SKIP in place of its
directory: every step passes it on at once and call_shutdown() doesn't count it.
Blocking in get_time instead would tie up the runtime's worker threads, which
the steps share.

The state is per runtime: runrtm.py calls reset() at every start, after its
once-per-boot reset of iteration_count. A runtime restarted within a boot (after
a crash or a failed shutdown) keeps iteration_count, so it starts only the
captures still owed, and at least one, whose call_shutdown() asks for the
shutdown again. A state from an earlier boot counts as empty.

more_uploads_expected() tells an IP upload whether another iteration of this wake
will upload after it: if so, the cellular session it used stays up for that one
instead of going down and coming up again a minute later (Tailscale's
reconnection costs data, and a second bring-up can fail and push the reading to
the next wake). call_shutdown() takes it down before powering off.
"""
import json
import os
import sys
import time
from typing import Callable, Dict, Optional, Tuple

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO not in sys.path:
    sys.path.insert(0, _REPO)

from tools import config_io                                    # noqa: E402
from tools.config_schema import DEFAULT_SHUTDOWN_LIMIT         # noqa: E402

#: In /tmp, which a boot starts clean; reset() also clears it at each runtime start.
STATE_PATH = "/tmp/watercam-wake-gate.json"
CONFIG_PATH = os.path.join(_REPO, "runtime_config.json")
#: What get_time returns in place of a directory for an iteration the gate skips.
SKIP = "skip:wake-captures-done"
#: A capture still out with no start or arrival for this long counts as stuck.
#: Timed on the monotonic clock (system-wide, from boot): the wall clock can be
#: stepped mid-wake (tools/transmit_ip.correct_clock, network or GPS time).
STUCK_S = 300   # not shorter: `last` doesn't move during a slow upload (a 2-4 min cellular one is normal)


def is_skip(value) -> bool:
    """True for the SKIP marker (an iteration that captures nothing)."""
    return isinstance(value, str) and value == SKIP


def _fresh(boot_id: Optional[str], base: int = 0) -> Dict:
    return {"boot_id": boot_id, "base": base, "started": 0, "arrived": 0, "extra": 0, "last": 0}


def _load(path: str, boot_id: Optional[str], base: int = 0) -> Dict:
    """The state, or a fresh one counted from base (the iteration_count reached so
    far) if it is missing, unreadable or from another boot."""
    try:
        with open(path) as f:
            st = json.load(f)
    except (OSError, ValueError):
        return _fresh(boot_id, base)
    if not isinstance(st, dict) or st.get("boot_id") != boot_id:
        return _fresh(boot_id, base)
    for k in ("base", "started", "arrived", "extra"):
        if not isinstance(st.get(k), int) or st[k] < 0:
            st[k] = 0
    if not isinstance(st.get("last"), (int, float)):
        st["last"] = 0      # unknown (a state from an earlier version): start() times from now
    return st


def _save(path: str, st: Dict) -> None:
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w") as f:
        json.dump(st, f)
    os.replace(tmp, path)


def _read_config() -> Dict:
    return config_io.read_json(CONFIG_PATH)


def _count(cfg: Dict) -> int:
    n = cfg.get("iteration_count", 0)
    return n if isinstance(n, int) and not isinstance(n, bool) and n > 0 else 0


def _settings(read_config: Optional[Callable[[], Dict]] = None) -> Tuple[bool, int, int]:
    """(open, limit, count): open when every iteration should capture (emergency
    mode, or automatic shutdown off); limit is shutdown_iteration_limit; count is
    iteration_count, the base for a state that has to start over."""
    try:
        cfg = (read_config or _read_config)()
    except Exception:   # noqa: BLE001 - unreadable config: behave as before the gate
        return True, DEFAULT_SHUTDOWN_LIMIT, 0
    limit = cfg.get("shutdown_iteration_limit", DEFAULT_SHUTDOWN_LIMIT)
    if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
        limit = DEFAULT_SHUTDOWN_LIMIT
    open_ = bool(cfg.get("emergency_mode")) or cfg.get("auto_shutdown_enabled", True) is False
    return open_, limit, _count(cfg)


def _allowed(st: Dict, limit: int) -> int:
    """Captures this runtime may start: those the wake still owes (at least one), plus extras."""
    return max(1, limit - st["base"]) + st["extra"]


def reset(path: Optional[str] = None, boot_id: Optional[str] = None,
          read_config: Optional[Callable[[], Dict]] = None) -> None:
    """Start counting again (runrtm.py, at every runtime start). base is the
    iteration_count this boot already reached (0 on the boot's first start)."""
    path = path or STATE_PATH
    boot_id = boot_id if boot_id is not None else config_io.current_boot_id()
    try:
        base = _count((read_config or _read_config)())
    except Exception:   # noqa: BLE001
        base = 0
    with config_io.locked(path):
        _save(path, _fresh(boot_id, base))


def start(path: Optional[str] = None, read_config: Optional[Callable[[], Dict]] = None,
          boot_id: Optional[str] = None, clock: Callable[[], float] = time.monotonic) -> Tuple[bool, str]:
    """Whether the iteration get_time is starting should capture; (capture, why).
    Counts it when it does. Any failure here lets the capture go ahead."""
    path = path or STATE_PATH
    try:
        boot_id = boot_id if boot_id is not None else config_io.current_boot_id()
        open_, limit, count = _settings(read_config)
        now = clock()
        with config_io.locked(path):
            st = _load(path, boot_id, count)
            allowed = _allowed(st, limit)
            why = f"capture {st['started'] + 1}" + ("" if open_ else f" of {allowed}")
            if not open_ and st["started"] >= allowed:
                if not st["last"]:
                    st["last"] = now
                    _save(path, st)
                idle = now - st["last"]
                if not (st["started"] > st["arrived"] and idle >= STUCK_S):
                    return False, (f"this wake's {allowed} capture(s) have started "
                                   f"({st['arrived']} finished); no new capture")
                st["extra"] += 1
                why = (f"a capture has not finished and nothing has moved for {idle / 60:.0f} min: "
                       f"starting one more so the wake can still shut down")
            st["started"] += 1
            st["last"] = now
            _save(path, st)
            return True, why
    except Exception as e:   # noqa: BLE001
        return True, f"wake gate unavailable ({e}); capturing"


def arrived(path: Optional[str] = None, boot_id: Optional[str] = None,
            clock: Callable[[], float] = time.monotonic,
            read_config: Optional[Callable[[], Dict]] = None) -> None:
    """A capturing iteration reached call_shutdown()."""
    path = path or STATE_PATH
    try:
        boot_id = boot_id if boot_id is not None else config_io.current_boot_id()
        _, _, count = _settings(read_config)
        with config_io.locked(path):
            st = _load(path, boot_id, count)
            st["arrived"] += 1
            st["last"] = clock()
            _save(path, st)
    except Exception:   # noqa: BLE001
        pass


def allow_one_more(path: Optional[str] = None, read_config: Optional[Callable[[], Dict]] = None,
                   boot_id: Optional[str] = None) -> None:
    """An iteration at or past the limit didn't shut down: let one more start, so
    call_shutdown() runs again."""
    path = path or STATE_PATH
    try:
        boot_id = boot_id if boot_id is not None else config_io.current_boot_id()
        _, limit, count = _settings(read_config)
        with config_io.locked(path):
            st = _load(path, boot_id, count)
            st["extra"] = max(st["extra"], st["started"] + 1 - _allowed(dict(st, extra=0), limit))
            _save(path, st)
    except Exception:   # noqa: BLE001
        pass


def count_upload(path: Optional[str] = None, read_config: Optional[Callable[[], Dict]] = None,
                 boot_id: Optional[str] = None) -> bool:
    """A capturing iteration's IP upload is starting: count it, and say whether
    it is the last one this wake expects (the backlog drain waits for that one,
    so it never holds up a capture, #381). Unlike more_uploads_expected this
    doesn't wait for call_shutdown, which comes after a slow upload. True in
    emergency mode (open gate) and whenever it can't tell."""
    path = path or STATE_PATH
    try:
        boot_id = boot_id if boot_id is not None else config_io.current_boot_id()
        open_, limit, count = _settings(read_config)
        if open_:
            return True
        with config_io.locked(path):
            st = _load(path, boot_id, count)
            n = st.get("uploads", 0)
            st["uploads"] = (n if isinstance(n, int) and n >= 0 else 0) + 1
            _save(path, st)
        return st["uploads"] >= _allowed(st, limit)
    except Exception:   # noqa: BLE001
        return True


def more_uploads_expected(path: Optional[str] = None, read_config: Optional[Callable[[], Dict]] = None,
                          boot_id: Optional[str] = None) -> bool:
    """Called by an upload before its iteration reaches call_shutdown(): will
    another iteration of this wake reach the upload after it? False in emergency
    mode (the unit sleeps between captures) and whenever it can't tell."""
    path = path or STATE_PATH
    try:
        boot_id = boot_id if boot_id is not None else config_io.current_boot_id()
        open_, limit, count = _settings(read_config)
        if open_:
            return False
        with config_io.locked(path):
            st = _load(path, boot_id, count)
        return st["arrived"] + 1 < _allowed(st, limit)
    except Exception:   # noqa: BLE001
        return False
