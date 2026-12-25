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

Then it sets the Witty Pi's guaranteed wake (register 49, firmware Rev 7) for
this off period: the backstop that powers the Pi on if the startup alarm is
lost (an RTC that loses a day, a failed arm). It counts whole hours from the
power cut, so it is set relative to the armed startup and stays right when the
RTC's date is off. See guaranteed_wake_hours() and docs/WITTYPI_SCHEDULING.md.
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
# Guaranteed wake (G, Witty Pi register 49; docs/WITTYPI_SCHEDULING.md section 4).
# The firmware counts its ~1 s watchdog ticks while the Pi is off and powers it on after
# the register's hours (bit 7 would mean days; never used here).
FIRMWARE_REG = 12
FIRMWARE_REV7 = 0x07              # the first firmware with register 49
GUARANTEED_WAKE_REG = 49
G_FAST = 0.08                     # the timer ran ~7 % fast on 005 indoors: G must still come after the alarm
G_SLOW = 0.03                     # ~1.4 % slow at 5-13 C on 007: G must still come before the mDot watchdog
G_MARGIN_S = 3600                 # after the armed startup, and before the mDot watchdog
G_MAX_H = 127                     # register 49 bits 0-6
# The mDot's Pi watchdog (W, AT+WDOG hours) is the last backstop, so G stays under it.
# runtime_config wake_backstops.mdot_watchdog_h; 20 h is the mDot firmware default; 0 = none.
MDOT_WATCHDOG_DEFAULT_H = 20
MDOT_WATCHDOG_MAX_H = 168         # AT+WDOG's range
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


def guaranteed_wake_cap(watchdog_h: int) -> int:
    """The largest G that still fires G_MARGIN_S before the mDot watchdog (`watchdog_h`;
    0 = none) with the timer G_SLOW slow; at least 1 (0 would switch G off), so with a
    watchdog of 1-2 h the order can't hold (both only power the Pi on); at most G_MAX_H."""
    cap = G_MAX_H
    if watchdog_h > 0:
        cap = math.floor(round((watchdog_h * 3600 - G_MARGIN_S) / (1 + G_SLOW) / 3600, 6))
    return max(1, min(cap, G_MAX_H))


def guaranteed_wake_hours(gap_s: float, watchdog_h: int) -> Tuple[int, bool]:
    """(G hours, capped) for an off period of `gap_s` until the armed startup.

    G must fire after the startup alarm even with the timer G_FAST fast, plus G_MARGIN_S:
    ceil((gap + margin) / (1 - G_FAST)) hours. It must also fire before the mDot watchdog
    (guaranteed_wake_cap). When both don't fit, the cap wins (`capped`): G may then come
    before the alarm, an extra wake rather than a lost one. Always 1..G_MAX_H."""
    if not math.isfinite(gap_s) or gap_s > 2 * G_MAX_H * 3600:
        gap_s = 2 * G_MAX_H * 3600          # past the register's limit anyway (and no overflow)
    need = math.ceil(round((max(gap_s, 0.0) + G_MARGIN_S) / (1 - G_FAST) / 3600, 6))
    cap = guaranteed_wake_cap(watchdog_h)
    return max(1, min(need, cap)), need > cap


def mdot_watchdog_hours() -> int:
    """W from runtime_config (wake_backstops.mdot_watchdog_h), else the mDot default."""
    try:
        import json
        with open(rb.RUNTIME_CONFIG) as f:
            value = json.load(f).get("wake_backstops", {}).get("mdot_watchdog_h")
    except (OSError, ValueError, AttributeError):
        return MDOT_WATCHDOG_DEFAULT_H
    if value is None:
        return MDOT_WATCHDOG_DEFAULT_H
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= MDOT_WATCHDOG_MAX_H:
        print(f"wake_backstops.mdot_watchdog_h {value!r} is not 0-{MDOT_WATCHDOG_MAX_H}; "
              f"taking {MDOT_WATCHDOG_DEFAULT_H} h")
        return MDOT_WATCHDOG_DEFAULT_H
    return value


def _log_g(message: str, now: float, dry_run: bool) -> None:
    print(message)
    if dry_run:
        return
    try:
        rb.log_to_wittypi(message, now)
    except OSError as e:
        print(f"Could not log it ({e})")


def set_guaranteed_wake(gap_s: float, now: float, dry_run: bool = False) -> None:
    """Set register 49 for an off period of `gap_s`. Never raises: the shutdown goes on.

    Every shutdown logs one `Guaranteed wake: ...` line to wittyPi.log (none in a dry run),
    so a missing line shows a shutdown that skipped this check. A value already in
    [G, G + 1 h] and under the cap is kept: hourly wakes of varying length would otherwise
    flip it between 2 and 3 h at every shutdown, and each change is an EEPROM write."""
    watchdog_h = mdot_watchdog_hours()
    hours, capped = guaranteed_wake_hours(gap_s, watchdog_h)
    cap = guaranteed_wake_cap(watchdog_h)
    w_text = f"mDot watchdog {watchdog_h} h" if watchdog_h else "no mDot watchdog"
    why = f"startup in {gap_s / 3600:.2f} h, {w_text}"
    if capped:
        if cap == G_MAX_H:
            why += f"; {G_MAX_H} h is the register's limit"
        elif hours * 3600 * (1 - G_FAST) < gap_s:
            why += "; capped below the watchdog, so it may come before the startup"
        else:
            why += "; capped below the watchdog, under an hour after the startup if the timer runs fast"
    try:
        firmware = rb.i2c_get(FIRMWARE_REG)
        if firmware != FIRMWARE_REV7:
            _log_g(f"Guaranteed wake: left alone, firmware {firmware:#04x} is not Rev 7.", now, dry_run)
            return
        current = rb.i2c_get(GUARANTEED_WAKE_REG)
        if hours <= current <= min(hours + 1, cap):
            _log_g(f"Guaranteed wake: {current} h kept (target {hours} h; {why}).", now, dry_run)
            return
        if dry_run:
            print(f"Would set the guaranteed wake {current:#04x} -> {hours} h ({why})")
            return
        for attempt in (1, 2):
            rb.i2c_set(GUARANTEED_WAKE_REG, hours)
            back = rb.i2c_get(GUARANTEED_WAKE_REG)
            if back == hours:
                break
            print(f"Guaranteed wake reads back {back:#04x}, not {hours}" + ("; retrying" if attempt == 1 else ""))
        else:
            _log_g(f"Guaranteed wake: FAILED to set {hours} h (reads {back:#04x}; {why}).", now, dry_run)
            return
    except (OSError, subprocess.SubprocessError, ValueError) as e:
        _log_g(f"Guaranteed wake: can't set it ({e}).", now, dry_run)
        return
    _log_g(f"Guaranteed wake: {hours} h, was {current:#04x} ({why}).", now, dry_run)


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


def _recovery_wake_estimate(now: float, fallback_s: float) -> float:
    """An upper bound of the recovery wake when ALARM1 can't be read: G set from it must come
    after the real alarm, and later is acceptable. recovery_boot.choose_wake armed either the
    first slot min_delay_minutes from the boot or boot + fallback_delay_minutes. Here: the
    first slot min_delay from now (no earlier than the boot's, as now is later), and never
    before now + main's checked `fallback_s` (>= the raw fallback; a bad raw one stops
    recovery_boot before it leaves the mark) or now + min_delay (the schedule's END may have
    passed since the boot). The boot never looks closer than rb.MIN_LEAD_S (#445), so
    neither does this. A min_delay that isn't a finite number skips the slot lookup."""
    try:
        min_delay_s = max(float(rb.load_settings()["min_delay_minutes"]) * 60, rb.MIN_LEAD_S)
    except (TypeError, ValueError, AttributeError, KeyError, OverflowError):
        min_delay_s = math.nan
    slot = None
    if math.isfinite(min_delay_s):
        try:
            with open(os.path.join(rb.WITTYPI_DIR, "schedule.wpi")) as f:
                schedule = rb.parse_schedule(f.read())
            slot = rb.next_on_start(schedule, now + max(min_delay_s, 0.0)) if schedule else None
        except (OSError, TypeError, ValueError, OverflowError):
            slot = None
    bound = max(fallback_s, min_delay_s if math.isfinite(min_delay_s) else 0.0)
    return max(slot if slot is not None else now, now + bound)


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.strip().splitlines()[0])
    p.add_argument("--dry-run", action="store_true", help="report the decision, change nothing")
    p.add_argument("--keep-shutdown-alarm", action="store_true",
                   help="mid-wake (after a clock step): leave this slot's shutdown alarm armed")
    args = p.parse_args(argv)

    try:
        fallback_s = float(rb.load_settings()["fallback_delay_minutes"]) * 60
        if not math.isfinite(fallback_s):
            raise ValueError(fallback_s)
    except (TypeError, ValueError, AttributeError, KeyError, OverflowError):   # a malformed runtime_config
        fallback_s = rb.DEFAULTS["fallback_delay_minutes"] * 60
    fallback_s = max(fallback_s, 2 * MARGIN_S)      # never closer than twice the margin

    if os.path.exists(rb.RECOVERY_MARK):
        print("Recovery boot armed this shutdown's wake; leaving it")
        if not args.keep_shutdown_alarm:
            now, _ = _read_clock()
            armed = _read_armed(now)
            if armed is None or armed <= now:
                armed = _recovery_wake_estimate(now, fallback_s)
            set_guaranteed_wake(armed - now, now, args.dry_run)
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
            target = wake if wake is not None else armed
            if target is not None and not args.keep_shutdown_alarm:
                set_guaranteed_wake(target - now, now, args.dry_run)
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
        if not args.keep_shutdown_alarm:
            # The alarm may be missing: G is then the wake
            set_guaranteed_wake(wake - now, now)
        return 1
    wake_text = f"{datetime.fromtimestamp(wake):%Y-%m-%d %H:%M:%S}"
    try:
        rb.log_to_wittypi(f"Shutdown check: {why}.", now)
        # Same wording as runScript.sh, so the next boot's previously_armed_startup()
        # finds this alarm and treats a brownout at it as a scheduled wake.
        rb.log_to_wittypi(f"Schedule next startup at:  {wake_text}", now)
    except OSError as e:
        print(f"Armed {wake_text}, but could not log it ({e})")
    if not args.keep_shutdown_alarm:
        set_guaranteed_wake(wake - now, now)
    return 0


if __name__ == "__main__":
    sys.exit(main())
