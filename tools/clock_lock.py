"""One clock step at a time: the upload's server time (tools/transmit_ip.py correct_clock) and
GPS (tools/gps_window.py, on its own thread) each read the time source, set the clock and
re-arm the Witty Pi alarms. Without a lock one could step between the other's read and set,
and the alarms would be moved by both steps (review of #424).

Also the saved refusal of a server time over 24 h off (data/clock_refused.json), which any
trusted step makes moot."""
import fcntl
import logging
import os
import time
from contextlib import contextmanager
from typing import Optional

logger = logging.getLogger(__name__)
_REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
#: Both writers run as the service user; /tmp, as for /tmp/watercam-clock-checked
LOCK_FILE = "/tmp/watercam-clock.lock"
CLOCK_REFUSED = os.path.join(_REPO, "data", "clock_refused.json")
#: This boot's GPS fix agreed with the clock (or set it): holds the boot id, as
#: /tmp/watercam-clock-checked does, so a /tmp that survives reboots is fine. A server time
#: over 24 h off is then wrong: not applied, not saved for the next boot (PR #424 review)
GPS_AGREED = "/tmp/watercam-gps-agreed"
#: A server offset GPS showed to be wrong (it agreed with the clock, or stepped a server-set clock
#: back), remembered for VETO_MAX_AGE_S so the same wrong offset isn't applied at every boot
#: (the clock would flip each boot: server steps it, GPS steps it back; PR #424 review)
CLOCK_VETOED = os.path.join(_REPO, "data", "clock_vetoed.json")
VETO_MAX_AGE_S = 3 * 86400
#: The last server step (correct_clock), so a later GPS step that undoes it, at a boot whose
#: clock came from the RTC that carried it, is remembered as a veto too (PR #424 review)
SERVER_STEP = os.path.join(_REPO, "data", "clock_server_step.json")
VETO_AGREE_S = 60
WAIT_S = 30


@contextmanager
def held(who: str = "clock step", wait_s: float = WAIT_S):
    """Hold the clock lock; yields True, or False if it could not be had within wait_s
    (the step then goes ahead without it, logged: a stuck holder must not block the clock)."""
    f = None
    got = False
    why = "not had within %.0f s" % wait_s
    try:
        # Read-only is enough for flock, so a lock file root created first (mode 644) still
        # works; created only when missing (an O_CREAT open of another user's file in the
        # sticky /tmp is refused under fs.protected_regular)
        try:
            fd = os.open(LOCK_FILE, os.O_RDONLY)
        except FileNotFoundError:
            fd = os.open(LOCK_FILE, os.O_RDONLY | os.O_CREAT, 0o666)
        f = os.fdopen(fd, "r")
        end = time.monotonic() + wait_s
        while True:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                got = True
                break
            except OSError:
                if time.monotonic() >= end:
                    break
                time.sleep(0.2)
    except OSError as exc:
        why = "unusable (%s)" % exc
    if not got:
        logger.warning("%s: clock lock %s %s; going ahead without it", who, LOCK_FILE, why)
    try:
        yield got
    finally:
        if f is not None:
            if got:
                fcntl.flock(f, fcntl.LOCK_UN)
            f.close()


def clear_refused(path: str = CLOCK_REFUSED) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


def boot_id() -> str:
    try:
        with open("/proc/sys/kernel/random/boot_id") as f:
            return f.read().strip()
    except OSError:
        return ""


def mark_gps_agreed() -> None:
    """A GPS fix agreed with the clock this boot, or set it."""
    try:
        with open(GPS_AGREED, "w") as f:
            f.write(boot_id())
    except OSError as exc:
        logger.warning("GPS agreement not marked: %s", exc)


def gps_agreed_this_boot() -> bool:
    boot = boot_id()
    try:
        with open(GPS_AGREED) as f:
            return bool(boot) and f.read().strip() == boot
    except OSError:
        return False


def save_veto(offset: float) -> None:
    """GPS showed a server offset (server minus the right time) to be wrong."""
    import json
    try:
        tmp = CLOCK_VETOED + ".tmp"
        with open(tmp, "w") as f:
            json.dump({"offset": round(offset, 3), "t": int(time.time())}, f)
        os.replace(tmp, CLOCK_VETOED)
    except OSError as exc:
        logger.warning("vetoed server offset not saved: %s", exc)


def vetoed(offset: float) -> bool:
    """`offset` matches a server offset GPS showed to be wrong in the last VETO_MAX_AGE_S."""
    import json
    try:
        with open(CLOCK_VETOED) as f:
            saved = json.load(f)
        age = time.time() - float(saved["t"])
        return 0 <= age <= VETO_MAX_AGE_S and abs(float(saved["offset"]) - offset) <= VETO_AGREE_S
    except (OSError, ValueError, TypeError, KeyError):
        return False


def clear_veto() -> None:
    try:
        os.unlink(CLOCK_VETOED)
    except OSError:
        pass


def save_server_step(step: float) -> None:
    import json
    try:
        tmp = SERVER_STEP + ".tmp"
        with open(tmp, "w") as f:
            json.dump({"step": round(step, 3), "t": int(time.time())}, f)
        os.replace(tmp, SERVER_STEP)
    except OSError as exc:
        logger.warning("server step not saved: %s", exc)


def undone_server_step(gps_step: float) -> Optional[float]:
    """The last server step (in the last VETO_MAX_AGE_S) that a GPS step of gps_step undoes
    (they cancel within VETO_AGREE_S), or None."""
    import json
    try:
        with open(SERVER_STEP) as f:
            saved = json.load(f)
        step = float(saved["step"])
        age = time.time() - float(saved["t"])
    except (OSError, ValueError, TypeError, KeyError):
        return None
    # "t" was read on the clock the server's step set, `step` off the time GPS has just set
    true_age = age + step
    if abs(step) > VETO_AGREE_S and -VETO_AGREE_S <= true_age <= VETO_MAX_AGE_S \
            and abs(step + gps_step) <= VETO_AGREE_S:
        return step
    return None
