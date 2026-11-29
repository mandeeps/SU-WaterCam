#!/home/pi/SU-WaterCam/venv/bin/python
"""The Witty Pi 4 settings a deployed unit needs, read and set over I2C.

docs/FIELD_DEPLOYMENT_GUIDE.md (1.3.3, "Witty Pi software") gives the values and
the reasons. Until now they were set by hand at the bench with wittyPi.sh and
nothing checked them; a unit with Default ON off stays off for good once its
battery has run flat, however much sun it gets afterwards. Used read-only by
tools/readiness_check.py, and by tools/field_setup.py's finish step, which sets
any that differ.

    venv/bin/python tools/wittypi_settings.py           # show them (read-only)
    venv/bin/python tools/wittypi_settings.py --apply   # set the ones that differ

The low-voltage and recovery thresholds (registers 19 and 22) are left alone:
with our 5 V feed into the USB-C input (power mode 0, register 7) and register
41 at 0, the firmware ignores them.
"""
from __future__ import annotations

import argparse
import subprocess
import sys
import time
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional

I2CGET = "/usr/sbin/i2cget"   # not on pi's PATH in an ssh session
I2CSET = "/usr/sbin/i2cset"
BUS, ADDR = "1", "0x08"
REG_POWER_MODE = 7            # read-only: 0 = 5 V into the USB-C input, 1 = 6-30 V input
# A read can fail while the board is busy (tools/rtc_early_clock.py retries too)
READ_TRIES = 3
READ_PAUSE_S = 0.3

Runner = Callable[[List[str]], subprocess.CompletedProcess]


@dataclass(frozen=True)
class Setting:
    reg: int
    value: int
    name: str
    why: str
    severity: str             # readiness status when it differs: fail | warn


SETTINGS = (
    Setting(17, 1, "Default ON",
            "boots the Pi when power returns; without it the unit stays off after a flat battery", "fail"),
    Setting(47, 10, "Default ON delay (s)",
            "waits for the supply to settle before switching the Pi on", "warn"),
    Setting(41, 0, "ignore power mode",
            "must be 0: otherwise voltage thresholds act on brief dips and can cut a cycle short", "fail"),
    Setting(21, 70, "power-cut delay (x0.1 s)",
            "time from the shutdown signal to the power cut", "warn"),
)


def _default_run(argv: List[str]) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired) as e:
        return subprocess.CompletedProcess(argv, 127, "", str(e))


def read_register(reg: int, run: Runner = _default_run) -> Optional[int]:
    for attempt in range(READ_TRIES):
        if attempt:
            time.sleep(READ_PAUSE_S)
        r = run([I2CGET, "-y", BUS, ADDR, str(reg)])
        if r.returncode == 0:
            try:
                return int((r.stdout or "").strip(), 16)
            except ValueError:
                pass
    return None


def read(run: Runner = _default_run) -> Dict[int, Optional[int]]:
    """Register -> value (None if it couldn't be read), for every setting and the power mode."""
    return {reg: read_register(reg, run) for reg in [s.reg for s in SETTINGS] + [REG_POWER_MODE]}


def differences(values: Dict[int, Optional[int]]) -> List[Setting]:
    """The settings whose register was read and differs from what a deployed unit needs."""
    return [s for s in SETTINGS if values.get(s.reg) is not None and values[s.reg] != s.value]


def unread(values: Dict[int, Optional[int]]) -> List[Setting]:
    return [s for s in SETTINGS if values.get(s.reg) is None]


def set_command(s: Setting) -> List[str]:
    return [I2CSET, "-y", BUS, ADDR, str(s.reg), str(s.value)]


def describe(values: Dict[int, Optional[int]]) -> str:
    parts = [f"{s.name} {'?' if values.get(s.reg) is None else values[s.reg]}" for s in SETTINGS]
    mode = values.get(REG_POWER_MODE)
    parts.append("power mode " + ("?" if mode is None else ("0 (5 V USB-C)" if mode == 0 else str(mode))))
    return ", ".join(parts)


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--apply", action="store_true", help="set the settings that differ")
    args = p.parse_args(argv)
    values = read()
    print(describe(values))
    if unread(values):
        print("Could not read: " + ", ".join(s.name for s in unread(values)) + " (is the Witty Pi connected?)")
    diff = differences(values)
    for s in diff:
        print(f"{s.name}: {values[s.reg]}, needs {s.value} ({s.why})")
    if not diff:
        if not unread(values):
            print("All as a deployed unit needs.")
        return 1 if unread(values) else 0
    if not args.apply:
        return 1
    # Set what could be read, even if another register couldn't: Default ON matters most
    for s in diff:
        r = _default_run(set_command(s))
        print(f"set {s.name} to {s.value}: {'ok' if r.returncode == 0 else 'FAILED ' + (r.stderr or '').strip()}")
    after = read()
    left, missing = differences(after), unread(after)
    if left:
        print("Still different: " + ", ".join(s.name for s in left))
    if missing:
        print("Could not read: " + ", ".join(s.name for s in missing))
    if not left and not missing:
        print("All as a deployed unit needs.")
    return 0 if not left and not missing else 1


if __name__ == "__main__":
    sys.exit(main())
