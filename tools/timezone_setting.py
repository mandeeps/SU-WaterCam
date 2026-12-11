#!/home/pi/SU-WaterCam/venv/bin/python
"""The unit's time zone: the zone it should be in (a local setting) and the one it is in.

The Witty Pi RTC, its alarms, schedule.wpi, folder names and most logs are in
local time, so a unit in the wrong zone wakes hours off the schedule the
dashboard shows. Nothing changes the zone by itself: the wanted zone is written
at bench configuration or at field setup with the unit held
(`field_setup.py --step timezone`), never by a downlink or runtime config, and
readiness_check.py / install_system.py --check only report a mismatch. Changing
the zone of a unit also needs its RTC rewritten and its Witty Pi alarms cleared
and re-armed (docs/TIME_SYNC.md, "Changing a unit's time zone").

    venv/bin/python tools/timezone_setting.py           # zone, wanted zone, UTC offset
    venv/bin/python tools/timezone_setting.py --json

Standard library only. Exit codes: 0 the zone matches the wanted one, 1 it
doesn't, 2 no wanted zone is set or the zone can't be read.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from typing import Any, Callable, Dict, Optional

#: The wanted zone, one IANA name on the first line; written at bench or field setup
WANTED_FILE = "/etc/watercam/timezone"
#: Every unit is in this zone today (2026-12); offered as the default when setting it
DEFAULT_ZONE = "America/New_York"
ZONEINFO = "/usr/share/zoneinfo"
LOCALTIME = "/etc/localtime"
#: An IANA zone name such as America/New_York, Etc/UTC or America/Argentina/Buenos_Aires
_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_+-]*(/[A-Za-z0-9_+-]+){0,2}$")


def _run(argv, timeout=10) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as e:
        return subprocess.CompletedProcess(argv, 127, "", str(e))


def valid_name(name: Any) -> bool:
    return isinstance(name, str) and bool(_NAME.match(name)) and ".." not in name


def known_zone(name: Any, zoneinfo: str = ZONEINFO) -> bool:
    """A valid name with a zone file on this system."""
    return valid_name(name) and os.path.isfile(os.path.join(zoneinfo, name))


def wanted_zone(path: str = WANTED_FILE) -> Optional[str]:
    """The zone this unit should be in, or None if none is set (or the file is garbled)."""
    try:
        with open(path) as f:
            name = f.readline().strip()
    except (OSError, UnicodeDecodeError):
        return None
    return name if valid_name(name) else None


def current_zone(run: Callable[..., subprocess.CompletedProcess] = _run,
                 localtime: str = LOCALTIME) -> Optional[str]:
    """The OS zone: timedatectl, else the /etc/localtime link; None if neither says."""
    r = run(["timedatectl", "show", "-p", "Timezone", "--value"], timeout=10)
    name = (r.stdout or "").strip() if r.returncode == 0 else ""
    if valid_name(name):
        return name
    try:
        target = os.readlink(localtime)
    except OSError:
        return None
    _, sep, name = target.partition("zoneinfo/")
    return name if sep and valid_name(name) else None


def utc_offset_min(now: Optional[float] = None, zone: Optional[str] = None) -> int:
    """The UTC offset in minutes (east positive) of `zone` at `now`, e.g. -300 for EST;
    this process's own offset when there is no zone or it can't be loaded. From the zone,
    not the process: a TZ variable in the environment would otherwise change it."""
    if zone:
        try:
            from datetime import datetime, timezone
            from zoneinfo import ZoneInfo
            moment = datetime.fromtimestamp(time.time() if now is None else now, timezone.utc)
            return int(moment.astimezone(ZoneInfo(zone)).utcoffset().total_seconds()) // 60
        except Exception:  # noqa: BLE001 - no zone data: the process's offset
            pass
    return time.localtime(now).tm_gmtoff // 60


def report(run: Callable[..., subprocess.CompletedProcess] = _run, wanted_path: str = WANTED_FILE,
           localtime: str = LOCALTIME, now: Optional[float] = None) -> Dict[str, Any]:
    zone, wanted = current_zone(run, localtime), wanted_zone(wanted_path)
    return {"zone": zone, "wanted": wanted, "utc_offset_min": utc_offset_min(now, zone),
            "match": None if zone is None or wanted is None else zone == wanted}


def describe(r: Dict[str, Any]) -> str:
    off = r["utc_offset_min"]
    shown = f"UTC{'+' if off >= 0 else '-'}{abs(off) // 60:02d}:{abs(off) % 60:02d}"
    zone = r["zone"] or "unknown"
    if r["wanted"] is None:
        return f"{zone} ({shown}); no wanted zone set ({WANTED_FILE})"
    if r["match"]:
        return f"{zone} ({shown}), as wanted"
    return f"{zone} ({shown}), but the wanted zone is {r['wanted']}"


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    r = report()
    print(json.dumps(r) if "--json" in argv else describe(r))
    return 0 if r["match"] else 1 if r["match"] is False else 2


if __name__ == "__main__":
    sys.exit(main())
