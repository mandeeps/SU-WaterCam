#!/usr/bin/env python3
"""
At shutdown, make sure the WittyPi will start the Pi at the next schedule slot.

runScript.sh arms the alarms once, at boot, and assumes the Pi then follows
the schedule. A boot between slots (the button, or 03:00 when the wake test
restored the schedule) is treated as the start of the next ON state: it arms
the shutdown for that state's end and the startup for the slot after it. But
ticktalk powers off after one cycle, so the slot in between is never armed.
006 skipped 09:00 and 17:00 on 2026-10-12 that way.

This runs from wittypi-next-wake.service as the system stops, whatever started
the shutdown. If the armed startup is missing, already past, or later than the
first schedule.wpi slot at least `MARGIN_S` away, it arms that slot. It never
moves a wake later: an earlier alarm someone set on purpose stays.

A recovery boot (tools/recovery_boot.py) deliberately skips slots to let the
battery recharge; it leaves RECOVERY_MARK, and this then changes nothing.

The Pi never powers off without a wake: when there is no slot to arm
(schedule.wpi missing, unusable or past its END), or the RTC can't be read,
and no future startup is armed, it arms now + recovery_boot's
fallback_delay_minutes (120 by default), timed by the system clock if the
RTC can't be read. Every alarm it arms is read back and checked to lie in the
future by the RTC's own clock; a failed arm or check is retried once.
Exception: a held unit with no schedule.wpi (pre-deployment mode, parked for
storage) is left alone, so nothing wakes it in its box.
"""

import argparse
import math
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta
from typing import Optional, Tuple

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import recovery_boot as rb  # noqa: E402

# Arm no startup alarm closer than this. The Witty Pi (Rev 7 firmware) doesn't
# ignore a startup alarm that comes while the Pi is still on or halting: it holds
# it and powers the Pi on 2-3 s after the power cut (reason 8). The hold fails if
# bit 0 of register 48 is set or the board's MCU resets meanwhile (it is kept in
# RAM), and an alarm 2 s or more in the past never fires (docs/WITTYPI_SCHEDULING.md).
# For those cases the margin covers the halt, the 7 s power-cut delay (register 21)
# and RTC/system clock skew. Lowering it needs register 48 confirmed clear on every
# unit and the MCU-reset risk accepted.
MARGIN_S = 120
# With no slot to arm, an armed startup further away than this is not trusted:
# the alarm holds only a day of the month, so one left from more than a day ago
# reads as next month (armed_startup), and keeping it would sleep a month.
KEEP_ARMED_MAX_S = 24 * 3600
# Bench hold (as tools/max_awake.HOLD_FLAG; hold_awake in runtime_config replaces it)
HOLD_FLAG = "/etc/watercam/hold-awake"


def held() -> bool:
    """The unit is held awake for bench work or parked in pre-deployment mode
    (FIELD_DEPLOYMENT_GUIDE: hold_awake on, schedule.wpi moved aside, alarms
    cleared, so nothing wakes it in storage)."""
    if os.path.exists(HOLD_FLAG):
        return True
    try:
        import json
        with open(rb.RUNTIME_CONFIG) as f:
            return json.load(f).get("hold_awake") is True
    except (OSError, ValueError, AttributeError):
        return False


def _from_bcd(v: int) -> int:
    return (v >> 4) * 10 + (v & 0x0F)


def armed_startup(regs, now: float) -> Optional[float]:
    """The armed startup from the ALARM1 registers (second, minute, hour, day; BCD).

    The alarm holds a day of the month but no month, so it means the first
    such moment from about now on. All zero, or values no clock can show, mean
    nothing is armed.
    """
    if not any(regs):
        return None
    sec, minute, hour, day = (_from_bcd(v & 0x7F) for v in regs)
    if not (0 <= sec < 60 and 0 <= minute < 60 and 0 <= hour < 24 and 1 <= day <= 31):
        return None
    start = datetime.fromtimestamp(now) - timedelta(days=1)
    year, month = start.year, start.month
    for _ in range(14):
        try:
            t = datetime(year, month, day, hour, minute, sec)
        except ValueError:  # e.g. the 31st in a 30-day month
            t = None
        if t is not None and t >= start:
            return t.timestamp()
        month += 1
        if month > 12:
            year, month = year + 1, 1
    return None


def _fallback(now: float, armed: Optional[float], fallback_s: float, margin_s: float,
              why: str) -> Tuple[Optional[float], str]:
    """No slot to arm: keep an armed startup in the next KEEP_ARMED_MAX_S (an
    emergency or remote-debug wake), else arm now + fallback_s."""
    if armed is not None and now + margin_s <= armed <= now + max(KEEP_ARMED_MAX_S, fallback_s):
        armed_text = f"{datetime.fromtimestamp(armed):%Y-%m-%d %H:%M:%S}"
        return None, f"{why}; armed startup {armed_text} left as it is"
    wake = now + fallback_s
    return wake, (f"{why} and no future startup armed; arming the fallback wake, "
                  f"{datetime.fromtimestamp(wake):%Y-%m-%d %H:%M:%S}")


def decide(now: float, armed: Optional[float], schedule_text: Optional[str],
           margin_s: float = MARGIN_S,
           fallback_s: float = rb.DEFAULTS["fallback_delay_minutes"] * 60) -> Tuple[Optional[float], str]:
    """(wake to arm, or None to leave the alarm alone; why)."""
    schedule = rb.parse_schedule(schedule_text) if schedule_text else None
    if schedule is None:
        return _fallback(now, armed, fallback_s, margin_s, "no usable schedule.wpi")
    slot = rb.next_on_start(schedule, now + margin_s)
    if slot is None:
        return _fallback(now, armed, fallback_s, margin_s, "schedule.wpi has no slot left")
    slot_text = f"{datetime.fromtimestamp(slot):%Y-%m-%d %H:%M:%S}"
    if armed is None:
        return slot, f"no startup armed; arming the next slot, {slot_text}"
    armed_text = f"{datetime.fromtimestamp(armed):%Y-%m-%d %H:%M:%S}"
    if armed < now + margin_s:
        return slot, f"armed startup {armed_text} is past or too soon; arming {slot_text}"
    if armed > slot + 60:
        return slot, f"armed startup {armed_text} skips the slot at {slot_text}; arming it"
    return None, f"armed startup {armed_text} is the next slot or earlier; left as it is"


def _read_clock():
    """(now, True) from the RTC, else (system clock, False)."""
    try:
        return rb.rtc_now(), True
    except (OSError, subprocess.SubprocessError, ValueError) as e:
        print(f"Can't read the WittyPi RTC ({e}); timing by the system clock")
        return time.time(), False


def _read_armed(now: float) -> Optional[float]:
    try:
        return armed_startup([rb.i2c_get(r) for r in rb.ALARM1_REGS], now)
    except (OSError, subprocess.SubprocessError, ValueError) as e:
        print(f"Can't read the armed startup ({e}); treating it as none")
        return None


def _arm_and_check(wake: float, margin_s: float = MARGIN_S, keep_shutdown: bool = False) -> Optional[str]:
    """Arm `wake`; None if it holds and lies in the future by the RTC, else the problem."""
    try:
        # raises if the registers don't read back as written
        if keep_shutdown:
            rb.arm_startup(wake, clear_shutdown=False)
        else:
            rb.arm_startup(wake)
    except (OSError, subprocess.SubprocessError, ValueError, RuntimeError) as e:
        return f"could not arm the startup alarm ({e})"
    try:
        rtc = rb.rtc_now()
        armed = armed_startup([rb.i2c_get(r) for r in rb.ALARM1_REGS], rtc)
    except (OSError, subprocess.SubprocessError, ValueError) as e:
        print(f"Armed, but can't check it against the RTC ({e})")
        return None                 # the registers read back right; nothing better to check with
    if armed is None or armed < rtc + margin_s / 2:
        when = "none" if armed is None else f"{datetime.fromtimestamp(armed):%Y-%m-%d %H:%M:%S}"
        return (f"armed startup reads as {when}, not in the future by the RTC "
                f"({datetime.fromtimestamp(rtc):%Y-%m-%d %H:%M:%S})")
    return None


def _is_slot(t: float, schedule_text: Optional[str]) -> bool:
    """`t` is one of schedule.wpi's slot starts. Slots and alarms are whole seconds, so 2 s is
    enough; a wider match would take an emergency wake armed near a slot for the slot."""
    schedule = rb.parse_schedule(schedule_text) if schedule_text else None
    if schedule is None:
        return False
    slot = rb.next_on_start(schedule, t - 2)
    return slot is not None and abs(slot - t) <= 2


def rearm_after_step(offset: float) -> None:
    """After the clock stepped by `offset` s mid-wake, fix the Witty Pi alarms at once rather
    than only at shutdown. They were armed on the old clock (by the daemon at boot, or earlier
    this wake): a day late after an RTC that lost a day, in the past (so dead) after one that
    gained.
    - The shutdown alarm (this slot's end, and the backstop for a frozen Pi) moves by the step,
      first, so the wake keeps its length.
    - A startup counted from "now" (emergency, fallback, recovery wake) moves by the step too.
      A startup on a schedule slot is a wall-clock time and stays: main() then arms the slot
      that is next on the corrected clock (a shifted slot could fall early and wake twice).
    Then the startup is checked as at shutdown, keeping the shutdown alarm. Raises on I2C errors."""
    old_now = time.time() - offset
    try:
        with open(os.path.join(rb.WITTYPI_DIR, "schedule.wpi")) as f:
            schedule_text = f.read()
    except OSError:
        schedule_text = None
    for regs in (rb.ALARM2_REGS, rb.ALARM1_REGS):
        old = armed_startup([rb.i2c_get(r) for r in regs], old_now)   # decoded on the old clock
        if old is None or (regs == rb.ALARM1_REGS and _is_slot(old, schedule_text)):
            continue
        t = datetime.fromtimestamp(old + offset)
        for reg, value in zip(regs, (t.second, t.minute, t.hour, t.day)):
            rb.i2c_set(reg, rb._bcd(value))
    main(["--keep-shutdown-alarm"])


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.strip().splitlines()[0])
    p.add_argument("--dry-run", action="store_true", help="report the decision, change nothing")
    p.add_argument("--keep-shutdown-alarm", action="store_true",
                   help="mid-wake (after a clock step): leave this slot's shutdown alarm armed")
    args = p.parse_args(argv)

    if os.path.exists(rb.RECOVERY_MARK):
        print("Recovery boot armed this shutdown's wake; leaving it")
        return 0
    try:
        with open(os.path.join(rb.WITTYPI_DIR, "schedule.wpi")) as f:
            schedule_text = f.read()
    except OSError:
        if held():
            # Parked for storage or shipping: a fallback wake would boot it in its box,
            # where the hold keeps it up until the battery is flat
            print("No schedule.wpi and the unit is held (pre-deployment or bench); leaving the alarm alone")
            return 0
        print("No schedule.wpi")
        schedule_text = None
    try:
        fallback_s = float(rb.load_settings()["fallback_delay_minutes"]) * 60
        if not math.isfinite(fallback_s):
            raise ValueError(fallback_s)
    except (TypeError, ValueError):
        fallback_s = rb.DEFAULTS["fallback_delay_minutes"] * 60
    fallback_s = max(fallback_s, 2 * MARGIN_S)      # never closer than twice the margin

    for attempt in (1, 2):
        now, from_rtc = _read_clock()
        armed = _read_armed(now)
        if from_rtc:
            wake, why = decide(now, armed, schedule_text, fallback_s=fallback_s)
        else:
            # Slot times mean nothing on a clock that may be off; only make sure a wake is armed
            wake, why = _fallback(now, armed, fallback_s, MARGIN_S, "the RTC can't be read")
        print(why)
        if wake is None or args.dry_run:
            return 0
        problem = _arm_and_check(wake, keep_shutdown=args.keep_shutdown_alarm)
        if problem is None:
            break
        print(problem + ("; retrying" if attempt == 1 else ""))
    else:
        try:
            rb.log_to_wittypi(f"Shutdown check: {why}; FAILED: {problem}.", now)
        except OSError:
            pass
        return 1
    wake_text = f"{datetime.fromtimestamp(wake):%Y-%m-%d %H:%M:%S}"
    try:
        rb.log_to_wittypi(f"Shutdown check: {why}.", now)
        # Same wording as runScript.sh, so the next boot's previously_armed_startup()
        # finds this alarm and treats a brownout at it as a scheduled wake.
        rb.log_to_wittypi(f"Schedule next startup at:  {wake_text}", now)
    except OSError as e:
        print(f"Armed {wake_text}, but could not log it ({e})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
