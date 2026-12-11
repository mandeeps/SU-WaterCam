"""The capture time of one capture cycle: its ID on every transport.

get_time writes the time it fired into the capture directory. The LoRa packet
(field code 00 01), the IP uplink (device_ts) and both store-and-forward queues
carry this same value, so the node and the server can tell that two payloads
are the same capture whichever way they arrived. Two captures can start in the
same second (a held capture next to the graph), so write_capture_time keeps the
last ID it gave out (LAST_FILENAME in the images folder) and gives a clashing
capture the next free second instead.
"""

import os
import time
from datetime import datetime
from typing import Optional

FILENAME = "capture_time"
#: In the parent (images) folder: the last capture time given out on this unit.
LAST_FILENAME = "last_capture_time"
#: Move an ID forward only when the last one is at most this far ahead. A larger
#: gap means the clock was set back; then the plain time is used.
MAX_BUMP_S = 60
#: How long write_capture_time waits for another capture's lock.
LOCK_TIMEOUT_S = 5
#: Present in a capture directory when the capture was taken before the clock was
#: known to be right. Sent as `clock_unverified` (field code 01 0D, 1 = unverified).
UNVERIFIED_FILENAME = "clock_unverified"
#: Written by syncTime.sh (LoRa, network or GPS time) or watercam-set-clock (server or GPS time);
#: /run is cleared at every boot.
TIME_SOURCE = "/run/watercam-time-source"
#: Boot id, written by transmit_ip.correct_clock when the server's time (X-Server-Time)
#: agreed with the clock (so nothing needed setting and no TIME_SOURCE was written).
CLOCK_VERIFIED = "/tmp/watercam-clock-verified"


def _boot_id() -> str:
    try:
        with open("/proc/sys/kernel/random/boot_id") as fh:
            return fh.read().strip()
    except OSError:
        return ""


def clock_verified() -> bool:
    """True once this boot's clock has come from, or been checked against, a real
    time source (LoRa, network, GPS or the server). Until then the RTC alone is trusted,
    which can be hours or days off after a long outage."""
    if os.path.exists(TIME_SOURCE):
        return True
    boot = _boot_id()
    try:
        with open(CLOCK_VERIFIED) as fh:
            return bool(boot) and fh.read().strip() == boot
    except OSError:
        return False


def mark_clock_verified() -> None:
    try:
        with open(CLOCK_VERIFIED, "w") as fh:
            fh.write(_boot_id())
    except OSError:
        pass


def clock_unverified(directory: Optional[str]) -> bool:
    """True if this capture was taken before the clock was verified."""
    return bool(directory) and os.path.exists(os.path.join(directory, UNVERIFIED_FILENAME))


def write_capture_time(directory: str, when: Optional[float] = None) -> int:
    """Record the capture time (Unix seconds) in the capture directory and return it."""
    ts = int(when if when is not None else time.time())
    try:
        ts = _unique(os.path.dirname(os.path.abspath(directory)), ts)
    except Exception as e:              # never block a capture over its ID
        print(f"⚠️ Capture ID not checked for repeats ({e}); using {ts}")
    try:
        with open(os.path.join(directory, FILENAME), "w") as fh:
            fh.write(f"{ts}\n")
        if not clock_verified():
            open(os.path.join(directory, UNVERIFIED_FILENAME), "w").close()
    except OSError:
        pass
    return ts


def _unique(parent: str, ts: int) -> int:
    """ts, or one second past the last ID given out if ts is not after it."""
    try:
        from tools.lock_utils import flock_deadline
    except ImportError:
        from lock_utils import flock_deadline
    last_path = os.path.join(parent, LAST_FILENAME)
    with flock_deadline(last_path + ".lock", LOCK_TIMEOUT_S):
        try:
            with open(last_path) as fh:
                last = int(fh.read().strip())
        except (OSError, ValueError):
            last = None
        if last is not None and ts <= last <= ts + MAX_BUMP_S:
            ts = last + 1
        tmp = last_path + ".tmp"
        with open(tmp, "w") as fh:
            fh.write(f"{ts}\n")
        os.replace(tmp, last_path)
    return ts


def capture_time(directory: Optional[str]) -> int:
    """The capture time for a capture directory.

    Falls back to parsing the directory name (YYYYmmdd-HHMMSS[-N|-fallback], local time;
    ambiguous only in the repeated hour when clocks go back), then to now.
    """
    if directory:
        try:
            with open(os.path.join(directory, FILENAME)) as fh:
                return int(fh.read().strip())
        except (OSError, ValueError):
            pass
        try:
            # First 15 characters: a same-second folder is named ...-2, -3 (tools/capture_dir.py)
            # and a failed one ...-fallback. A bumped ID is not in the name, so it reads
            # as the plain second here.
            return int(datetime.strptime(os.path.basename(directory.rstrip("/"))[:15],
                                         "%Y%m%d-%H%M%S").timestamp())
        except ValueError:
            pass
    return int(time.time())
