"""One clock step at a time: the upload's server time (tools/transmit_ip.py correct_clock) and
GPS (tools/gps_window.py, on its own thread) each read the time source, set the clock and
re-arm the Witty Pi alarms. Without a lock one could step between the other's read and set,
and the alarms would be moved by both steps (review of #424).

Also the saved refusal of a server time over 24 h off (data/clock_refused.json), which any
trusted step makes moot."""
import fcntl
import os
import time
from contextlib import contextmanager

_REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
#: Both writers run as the service user; /tmp, as for /tmp/watercam-clock-checked
LOCK_FILE = "/tmp/watercam-clock.lock"
CLOCK_REFUSED = os.path.join(_REPO, "data", "clock_refused.json")
WAIT_S = 30


@contextmanager
def held(wait_s: float = WAIT_S):
    """Hold the clock lock; yields True, or False if it could not be had within wait_s
    (the step then goes ahead without it: a stuck holder must not block the clock)."""
    f = None
    got = False
    try:
        f = open(LOCK_FILE, "a")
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
    except OSError:
        pass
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
