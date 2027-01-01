"""Tests for tools/ensure_next_wake.py (arm the next schedule slot at shutdown)."""

import os
import sys
import time
from datetime import datetime

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import tools.ensure_next_wake as nw

# The module ensure_next_wake imported (as plain `recovery_boot`), so patches reach it.
rb = nw.rb
REAL_RTC_NOW = rb.rtc_now     # the node fixture stubs it
REAL_LOAD_SETTINGS = rb.load_settings


@pytest.fixture(autouse=True)
def syracuse_time():
    """The nodes run on America/New_York, and slot times depend on daylight saving."""
    old = os.environ.get("TZ")
    os.environ["TZ"] = "America/New_York"
    time.tzset()
    yield
    if old is None:
        os.environ.pop("TZ")
    else:
        os.environ["TZ"] = old
    time.tzset()


def ts(text):
    return datetime.strptime(text, "%Y-%m-%d %H:%M:%S").timestamp()


def stamp(t):
    return f"{datetime.fromtimestamp(t):%Y-%m-%d %H:%M:%S}"


def bcd(n):
    return (n // 10) << 4 | (n % 10)


def regs(text):
    t = datetime.strptime(text, "%Y-%m-%d %H:%M:%S")
    return [bcd(t.second), bcd(t.minute), bcd(t.hour), bcd(t.day)]


# 006's bench schedule on 2026-10-12: five 15-minute slots two hours apart from
# BEGIN, then off overnight. BEGIN is in standard time, so in October the slots
# are 09:00, 11:00 ... 17:00.
BENCH_WPI = """\
BEGIN 2026-01-01 08:00:00
END   2035-01-01 23:59:59
""" + "ON    M15\nOFF   H1 M45\n" * 4 + "ON    M15\nOFF   H15 M45\n"


# ── what happened on 006 ───────────────────────────────────────────────────

def test_button_boot_between_slots_gets_the_next_slot_back():
    # Button at 15:38: runScript armed 2026-10-13 09:00, skipping 17:00, and
    # ticktalk shut down at 15:40.
    wake, why = nw.decide(ts("2026-10-12 15:40:00"), ts("2026-10-13 09:00:00"), BENCH_WPI)
    assert stamp(wake) == "2026-10-12 17:00:00"
    assert "skips" in why


def test_overnight_restore_boot_gets_the_morning_slot_back():
    # The 03:00 restore boot armed 11:00, skipping 09:00.
    wake, _ = nw.decide(ts("2026-10-12 03:02:00"), ts("2026-10-12 11:00:00"), BENCH_WPI)
    assert stamp(wake) == "2026-10-12 09:00:00"


def test_scheduled_wake_already_has_the_next_slot():
    # A normal 15:00 wake: runScript armed 17:00, which is right.
    wake, why = nw.decide(ts("2026-10-12 15:01:40"), ts("2026-10-12 17:00:00"), BENCH_WPI)
    assert wake is None
    assert "left as it is" in why


def test_last_slot_of_the_day_leads_to_tomorrow_morning():
    wake, _ = nw.decide(ts("2026-10-12 17:01:40"), ts("2026-10-13 09:00:00"), BENCH_WPI)
    assert wake is None


# ── the other cases ─────────────────────────────────────────────────────────

def test_nothing_armed_arms_the_next_slot():
    wake, why = nw.decide(ts("2026-10-12 12:30:00"), None, BENCH_WPI)
    assert stamp(wake) == "2026-10-12 13:00:00"
    assert "no startup armed" in why


def test_past_alarm_is_replaced():
    wake, why = nw.decide(ts("2026-10-12 15:40:00"), ts("2026-10-12 15:00:00"), BENCH_WPI)
    assert stamp(wake) == "2026-10-12 17:00:00"
    assert "past" in why


def test_slot_too_close_to_shutdown_is_skipped():
    # The Pi has to be off before the alarm, so 17:00 is too soon at 16:59.
    wake, _ = nw.decide(ts("2026-10-12 16:59:00"), None, BENCH_WPI)
    assert stamp(wake) == "2026-10-13 09:00:00"


def test_an_earlier_wake_is_never_moved_later():
    # Emergency or remote-debug arming sooner than the schedule stays as it is.
    wake, _ = nw.decide(ts("2026-10-12 15:40:00"), ts("2026-10-12 16:10:00"), BENCH_WPI)
    assert wake is None


@pytest.mark.parametrize("text", [None, "", "BEGIN 2026-01-01 08:00:00\nEND 2035-01-01 00:00:00\nON WAIT\nOFF M30\n"])
def test_no_usable_schedule_arms_the_fallback_wake(text):
    now = ts("2026-10-12 15:40:00")
    wake, why = nw.decide(now, None, text)
    assert wake == now + 120 * 60
    assert "no usable schedule" in why and "fallback" in why


def test_ended_schedule_arms_the_fallback_wake():
    ended = "BEGIN 2020-01-01 08:00:00\nEND 2021-01-01 00:00:00\nON M15\nOFF H1 M45\n"
    now = ts("2026-10-12 15:40:00")
    wake, why = nw.decide(now, None, ended)
    assert wake == now + 120 * 60
    assert "no slot left" in why


def test_no_schedule_and_a_past_alarm_arms_the_fallback_wake():
    now = ts("2026-10-12 15:40:00")
    wake, _ = nw.decide(now, ts("2026-10-12 15:00:00"), None, fallback_s=30 * 60)
    assert wake == now + 30 * 60


def test_no_schedule_keeps_a_future_alarm():
    # An emergency or remote-debug wake someone armed stays as it is.
    now = ts("2026-10-12 15:40:00")
    wake, why = nw.decide(now, ts("2026-10-13 09:00:00"), None)
    assert wake is None
    assert "left as it is" in why


# ── reading the alarm registers ────────────────────────────────────────────

def test_reads_an_alarm_for_tomorrow():
    now = ts("2026-10-12 15:40:00")
    assert stamp(nw.armed_startup(regs("2026-10-13 09:00:00"), now)) == "2026-10-13 09:00:00"


def test_reads_an_alarm_that_has_passed_as_past():
    now = ts("2026-10-12 15:40:00")
    assert stamp(nw.armed_startup(regs("2026-10-12 15:00:00"), now)) == "2026-10-12 15:00:00"


def test_reads_an_alarm_in_the_next_month():
    now = ts("2026-10-31 20:00:00")
    assert stamp(nw.armed_startup(regs("2026-11-01 09:00:00"), now)) == "2026-11-01 09:00:00"


def test_day_31_skips_short_months():
    now = ts("2026-11-15 12:00:00")
    assert stamp(nw.armed_startup(regs("2026-12-31 09:00:00"), now)) == "2026-12-31 09:00:00"


@pytest.mark.parametrize("raw", [[0, 0, 0, 0], [0x00, 0x00, 0x25, 0x01], [0x00, 0x00, 0x09, 0x00]])
def test_unset_or_impossible_alarm_reads_as_none(raw):
    assert nw.armed_startup(raw, ts("2026-10-12 15:40:00")) is None


# ── main(): the I/O around decide() ────────────────────────────────────────

@pytest.fixture
def node(tmp_path, monkeypatch):
    """A fake WittyPi: RTC, ALARM1 registers and wittyPi.log."""
    (tmp_path / "schedule.wpi").write_text(BENCH_WPI)
    (tmp_path / "wittyPi.log").write_text("")
    state = {"now": ts("2026-10-12 15:40:00"), "regs": regs("2026-10-13 09:00:00"), "armed": []}
    monkeypatch.setattr(rb, "WITTYPI_DIR", str(tmp_path))
    monkeypatch.setattr(rb, "RECOVERY_MARK", str(tmp_path / "recovery-mark"))
    monkeypatch.setattr(rb, "rtc_now", lambda: state["now"])
    # Other Witty Pi registers: firmware Rev 7, guaranteed wake 19 h (as set by hand on 006-011)
    state["wp"] = {nw.FIRMWARE_REG: 0x07, nw.GUARANTEED_WAKE_REG: 19}
    state["set"] = []

    def i2c_get(reg):
        if reg in rb.ALARM1_REGS:
            return state["regs"][rb.ALARM1_REGS.index(reg)]
        return state["wp"][reg]

    def i2c_set(reg, value):
        state["set"].append((reg, value))
        state["wp"][reg] = value
    monkeypatch.setattr(rb, "i2c_get", i2c_get)
    monkeypatch.setattr(rb, "i2c_set", i2c_set)

    def arm(wake):
        state["armed"].append(wake)
        state["regs"] = regs(stamp(wake))
    monkeypatch.setattr(rb, "arm_startup", arm)
    monkeypatch.setattr(rb, "load_settings", lambda: dict(rb.DEFAULTS))
    (tmp_path / "runtime_config.json").write_text('{"hold_awake": false}')
    monkeypatch.setattr(rb, "RUNTIME_CONFIG", str(tmp_path / "runtime_config.json"))
    monkeypatch.setattr(nw, "HOLD_FLAG", str(tmp_path / "hold-awake"))
    state["dir"] = tmp_path
    return state


def test_main_arms_the_skipped_slot_and_logs_it(node):
    assert nw.main([]) == 0
    assert [stamp(w) for w in node["armed"]] == ["2026-10-12 17:00:00"]
    log = (node["dir"] / "wittyPi.log").read_text()
    assert "Shutdown check:" in log
    # The next boot's brownout check reads this line.
    assert rb.previously_armed_startup(log) == ts("2026-10-12 17:00:00")


def test_main_keeps_the_shutdown_alarm_only_when_asked(node, monkeypatch):
    # PR #424 review: a mid-wake re-arm (after a clock step) must keep this slot's shutdown alarm
    calls = []

    def arm(wake, clear_shutdown=True):
        calls.append(clear_shutdown)
        node["regs"] = regs(stamp(wake))
    monkeypatch.setattr(rb, "arm_startup", arm)
    first = node["regs"]
    assert nw.main(["--keep-shutdown-alarm"]) == 0
    node["regs"] = first                  # as before the first run, so the second arms too
    assert nw.main([]) == 0
    assert calls == [False, True]


def test_main_leaves_a_recovery_wake_alone(node):
    (node["dir"] / "recovery-mark").write_text("2026-10-13 09:00:00\n")
    assert nw.main([]) == 0
    assert node["armed"] == []


def test_main_dry_run_changes_nothing(node):
    assert nw.main(["--dry-run"]) == 0
    assert node["armed"] == []
    assert (node["dir"] / "wittyPi.log").read_text() == ""


def test_main_without_a_schedule_arms_the_fallback_wake(node):
    # The stranding test: no schedule.wpi, no alarm armed
    (node["dir"] / "schedule.wpi").unlink()
    node["regs"] = [0, 0, 0, 0]
    assert nw.main([]) == 0
    assert node["armed"] == [node["now"] + 120 * 60]
    assert "fallback" in (node["dir"] / "wittyPi.log").read_text()


@pytest.mark.parametrize("off", ["S" + "9" * 400, "D99999999999"])
def test_main_with_a_huge_schedule_duration_arms_the_fallback_wake(node, off):
    # #446: a 400-digit duration made next_on_start raise OverflowError out of main()
    (node["dir"] / "schedule.wpi").write_text(BENCH_WPI.replace("OFF   H15 M45", "OFF   " + off))
    node["regs"] = [0, 0, 0, 0]
    assert nw.main([]) == 0
    assert node["armed"] == [node["now"] + 120 * 60]
    assert "no usable schedule.wpi" in (node["dir"] / "wittyPi.log").read_text()


def test_main_without_a_schedule_keeps_a_future_alarm(node):
    (node["dir"] / "schedule.wpi").unlink()
    assert nw.main([]) == 0
    assert node["armed"] == []


def test_main_uses_the_configured_fallback_delay(node, monkeypatch):
    (node["dir"] / "schedule.wpi").unlink()
    node["regs"] = [0, 0, 0, 0]
    monkeypatch.setattr(rb, "load_settings", lambda: dict(rb.DEFAULTS, fallback_delay_minutes=45))
    assert nw.main([]) == 0
    assert node["armed"] == [node["now"] + 45 * 60]


def test_main_with_an_unreadable_rtc_arms_by_the_system_clock(node, monkeypatch):
    def broken():
        raise OSError("i2c")
    monkeypatch.setattr(rb, "rtc_now", broken)
    monkeypatch.setattr(nw.time, "time", lambda: ts("2026-10-12 15:40:00"))
    node["regs"] = [0, 0, 0, 0]
    assert nw.main([]) == 0
    # The fallback delay, not a slot: slot times need a trusted clock
    assert node["armed"] == [ts("2026-10-12 17:40:00")]


def test_main_with_an_unreadable_rtc_keeps_a_future_alarm(node, monkeypatch):
    def broken():
        raise OSError("i2c")
    monkeypatch.setattr(rb, "rtc_now", broken)
    monkeypatch.setattr(nw.time, "time", lambda: ts("2026-10-12 15:40:00"))
    assert nw.main([]) == 0                 # 2026-10-13 09:00 is armed
    assert node["armed"] == []


def test_main_with_no_wittypi_at_all_fails_after_a_retry(node, monkeypatch):
    def broken(*a):
        raise OSError("i2c")
    monkeypatch.setattr(rb, "rtc_now", broken)
    monkeypatch.setattr(rb, "i2c_get", broken)
    monkeypatch.setattr(rb, "arm_startup", broken)
    monkeypatch.setattr(nw.time, "time", lambda: ts("2026-10-12 15:40:00"))
    assert nw.main([]) == 1
    assert "FAILED" in (node["dir"] / "wittyPi.log").read_text()


def test_main_retries_an_alarm_that_does_not_read_back_in_the_future(node, monkeypatch):
    # The first arm leaves the registers holding a past time (as a write that
    # didn't take would); the second holds.
    writes = []

    def arm(wake):
        writes.append(wake)
        node["regs"] = regs("2026-10-12 15:00:00") if len(writes) == 1 else regs(stamp(wake))
    monkeypatch.setattr(rb, "arm_startup", arm)
    node["regs"] = [0, 0, 0, 0]
    assert nw.main([]) == 0
    assert [stamp(w) for w in writes] == ["2026-10-12 17:00:00"] * 2


def test_main_reports_failure_when_the_alarm_never_reads_back_in_the_future(node, monkeypatch):
    def arm(wake):
        node["regs"] = regs("2026-10-12 15:00:00")
    monkeypatch.setattr(rb, "arm_startup", arm)
    node["regs"] = [0, 0, 0, 0]
    assert nw.main([]) == 1


def test_main_dry_run_without_a_schedule_changes_nothing(node):
    (node["dir"] / "schedule.wpi").unlink()
    node["regs"] = [0, 0, 0, 0]
    assert nw.main(["--dry-run"]) == 0
    assert node["armed"] == []


def test_a_stale_alarm_read_as_next_month_is_not_kept():
    # The alarm holds only a day of the month: one left from two days ago reads as
    # next month. With no slot to arm, keeping it would sleep a month.
    now = ts("2026-12-06 12:00:00")
    stale = nw.armed_startup(regs("2026-12-04 10:00:00"), now)
    assert stamp(stale) == "2027-01-04 10:00:00"
    wake, why = nw.decide(now, stale, None)
    assert wake == now + 120 * 60 and "fallback" in why


def test_main_ignores_a_nan_fallback_delay(node, monkeypatch):
    (node["dir"] / "schedule.wpi").unlink()
    node["regs"] = [0, 0, 0, 0]
    monkeypatch.setattr(rb, "load_settings", lambda: dict(rb.DEFAULTS, fallback_delay_minutes=float("nan")))
    assert nw.main([]) == 0
    assert node["armed"] == [node["now"] + 120 * 60]


def test_main_leaves_a_parked_unit_alone(node):
    # Pre-deployment mode: hold_awake on, schedule.wpi moved aside, alarms cleared.
    # A fallback wake would boot it in storage and the hold would keep it up.
    (node["dir"] / "schedule.wpi").unlink()
    (node["dir"] / "runtime_config.json").write_text('{"hold_awake": true}')
    node["regs"] = [0, 0, 0, 0]
    assert nw.main([]) == 0
    assert node["armed"] == []


def test_main_leaves_a_unit_with_the_old_hold_flag_alone(node):
    (node["dir"] / "schedule.wpi").unlink()
    (node["dir"] / "hold-awake").write_text("")
    node["regs"] = [0, 0, 0, 0]
    assert nw.main([]) == 0
    assert node["armed"] == []


def test_main_still_arms_the_next_slot_while_held(node):
    # Held with a schedule (bench work): the slot is still armed, as before
    (node["dir"] / "runtime_config.json").write_text('{"hold_awake": true}')
    node["regs"] = [0, 0, 0, 0]
    assert nw.main([]) == 0
    assert [stamp(w) for w in node["armed"]] == ["2026-10-12 17:00:00"]


def test_main_with_an_rtc_reset_to_2000_arms_by_the_system_clock(node, monkeypatch):
    # Timing by 2000-01-01 picked schedule.wpi's first slot (BEGIN's day of month);
    # a reset RTC must count as unreadable: the fallback delay by the system clock
    rtc = {58: 0x05, 59: 0x00, 60: 0x00, 61: 0x01, 62: 0x06, 63: 0x01, 64: 0x00}
    monkeypatch.setattr(rb, "rtc_now", REAL_RTC_NOW)
    monkeypatch.setattr(rb, "i2c_get", lambda reg: rtc[reg] if reg in rtc
                        else node["regs"][rb.ALARM1_REGS.index(reg)])
    monkeypatch.setattr(nw.time, "time", lambda: ts("2026-10-12 15:40:00"))
    node["regs"] = [0, 0, 0, 0]
    assert nw.main([]) == 0
    assert node["armed"] == [ts("2026-10-12 17:40:00")]


# ── guaranteed wake (register 49) per shutdown ─────────────────────────────
@pytest.mark.parametrize("gap_h, watchdog_h, hours, capped", [
    (50 / 60, 20, 2, False),     # hourly daytime slots
    (2, 20, 4, False),           # the 120 min fallback wake
    (14, 20, 17, False),         # (14 h + 1 h) / 0.92 = 16.3 -> 17, under the 18 h cap
    (15.97, 20, 18, True),       # 16:00 -> 08:00 needs 19 h; W 20 h caps it at 18 (user 2026-12-23)
    (15.97, 22, 19, False),      # W 22 h (#426) leaves room for 19 h
    (15.97, 0, 19, False),       # no mDot watchdog: no cap
    (0, 20, 2, False),           # an armed startup right now still gets the margin
    (500, 0, 127, True),         # the register's limit
    (15.97, 1, 1, True),         # never 0 (0 would switch it off)
])
def test_guaranteed_wake_hours(gap_h, watchdog_h, hours, capped):
    assert nw.guaranteed_wake_hours(gap_h * 3600, watchdog_h) == (hours, capped)


@pytest.mark.parametrize("gap_s", [1.7e308, float("inf"), float("nan")])
def test_guaranteed_wake_hours_of_an_absurd_gap(gap_s):
    # Opus review of 9cb38d3: a ~3e306 min_delay made math.ceil raise OverflowError
    assert nw.guaranteed_wake_hours(gap_s, 0) == (127, True)
    assert nw.guaranteed_wake_hours(gap_s, 20) == (18, True)


@pytest.mark.parametrize("watchdog_h", [0, 3, 12, 20, 22, 24, 48, 168])
def test_guaranteed_wake_comes_after_the_startup_and_before_the_watchdog(watchdog_h):
    for gap_h in (x / 4 for x in range(0, 800)):
        hours, capped = nw.guaranteed_wake_hours(gap_h * 3600, watchdog_h)
        assert 1 <= hours <= nw.G_MAX_H
        if not capped:
            assert hours * (1 - nw.G_FAST) >= gap_h + 1      # fast timer: still an hour after the alarm
        if watchdog_h:
            assert hours * (1 + nw.G_SLOW) <= watchdog_h - 1 # slow timer: still an hour before W


def test_no_watchdog_names_the_register_limit(node):
    (node["dir"] / "runtime_config.json").write_text(
        '{"hold_awake": false, "wake_backstops": {"mdot_watchdog_h": 0}}')
    nw.set_guaranteed_wake(200 * 3600, node["now"])  # more than the register holds
    assert node["set"] == [(nw.GUARANTEED_WAKE_REG, 127)]
    assert "127 h is the register's limit" in g_log(node)[0]


def g_log(node):
    return [l for l in (node["dir"] / "wittyPi.log").read_text().splitlines() if "Guaranteed wake" in l]


def test_main_sets_the_guaranteed_wake_from_the_armed_startup(node):
    # 15:40, arms 17:00: 1.33 h -> (1.33 + 1) / 0.92 = 2.5 -> 3 h
    assert nw.main([]) == 0
    assert node["set"] == [(nw.GUARANTEED_WAKE_REG, 3)]
    assert "Guaranteed wake: 3 h, was 0x13" in g_log(node)[0]


def test_main_sets_the_overnight_guaranteed_wake_capped_by_the_watchdog(node):
    # Last slot of the day: shutdown 17:15, next startup 09:00 (15.75 h) -> needs 19 h, cap 18 h
    node["now"] = ts("2026-10-12 17:15:00")
    assert nw.main([]) == 0
    assert node["armed"] == []                        # 09:00 was already armed
    assert node["set"] == [(nw.GUARANTEED_WAKE_REG, 18)]
    assert "capped below the watchdog" in g_log(node)[0]


def test_main_takes_the_watchdog_from_runtime_config(node):
    node["now"] = ts("2026-10-12 17:15:00")
    (node["dir"] / "runtime_config.json").write_text(
        '{"hold_awake": false, "wake_backstops": {"mdot_watchdog_h": 22}}')
    node["wp"][nw.GUARANTEED_WAKE_REG] = 2            # the daytime value
    assert nw.main([]) == 0
    assert node["set"] == [(nw.GUARANTEED_WAKE_REG, 19)]


@pytest.mark.parametrize("bad", ['"20"', "true", "-1", "169", "20.5", "null"])
def test_a_bad_watchdog_setting_falls_back_to_the_mdot_default(node, bad):
    (node["dir"] / "runtime_config.json").write_text(
        '{"hold_awake": false, "wake_backstops": {"mdot_watchdog_h": %s}}' % bad)
    assert nw.mdot_watchdog_hours() == nw.MDOT_WATCHDOG_DEFAULT_H


def test_main_sets_the_guaranteed_wake_when_the_startup_is_left_alone(node):
    node["regs"] = regs("2026-10-12 17:00:00")       # already the next slot
    assert nw.main([]) == 0
    assert node["armed"] == []
    assert node["set"] == [(nw.GUARANTEED_WAKE_REG, 3)]


def test_main_writes_the_guaranteed_wake_only_when_it_changes(node):
    node["wp"][nw.GUARANTEED_WAKE_REG] = 3
    assert nw.main([]) == 0
    assert node["set"] == []
    assert "3 h kept" in g_log(node)[0]               # still logged: a missing line means a skipped check


@pytest.mark.parametrize("current, written", [
    (4, []),          # needs 3: up to an hour more is kept (no 2 <-> 3 h flip-flop on hourly wakes)
    (5, [3]),         # more than an hour over: lowered
    (2, [3]),         # too short: always raised
    (0x83, [3]),      # 3 days (bit 7): rewritten
])
def test_main_keeps_a_guaranteed_wake_up_to_an_hour_over(node, current, written):
    node["wp"][nw.GUARANTEED_WAKE_REG] = current
    assert nw.main([]) == 0
    assert [v for _, v in node["set"]] == written


def test_main_keeps_no_extra_hour_above_the_watchdog_cap(node):
    # Overnight: needs 19, cap 18 (W 20); a 19 left from before (set by hand) must come down
    node["now"] = ts("2026-10-12 17:15:00")
    assert node["wp"][nw.GUARANTEED_WAKE_REG] == 19
    assert nw.main([]) == 0
    assert node["set"] == [(nw.GUARANTEED_WAKE_REG, 18)]


def test_main_leaves_the_guaranteed_wake_on_older_firmware(node):
    node["wp"][nw.FIRMWARE_REG] = 0x06
    assert nw.main([]) == 0
    assert node["set"] == []
    assert "older than Rev 7" in g_log(node)[0]


def test_main_leaves_the_guaranteed_wake_when_the_firmware_reads_0xff(node):
    # 0xFF is what an unreadable register gives, not a revision: no write to register 49
    node["wp"][nw.FIRMWARE_REG] = 0xFF
    assert nw.main([]) == 0
    assert node["set"] == []
    assert "not a revision" in g_log(node)[0]


@pytest.mark.parametrize("firmware", [0x08, 0x0A])
def test_main_sets_the_guaranteed_wake_on_later_firmware(node, firmware):
    # Register 49 came with Rev 7; later revisions are assumed to keep it and get G as Rev 7 does
    node["wp"][nw.FIRMWARE_REG] = firmware
    node["now"] = ts("2026-10-12 17:15:00")
    assert nw.main([]) == 0
    assert node["set"] == [(nw.GUARANTEED_WAKE_REG, 18)]


def test_main_retries_a_guaranteed_wake_that_does_not_read_back(node, monkeypatch):
    writes = []

    def i2c_set(reg, value):
        writes.append(value)
        node["wp"][reg] = value if len(writes) > 1 else 0   # the first write is lost
    monkeypatch.setattr(rb, "i2c_set", i2c_set)
    assert nw.main([]) == 0
    assert writes == [3, 3]
    assert node["wp"][nw.GUARANTEED_WAKE_REG] == 3


def test_main_logs_a_guaranteed_wake_that_never_reads_back(node, monkeypatch):
    monkeypatch.setattr(rb, "i2c_set", lambda reg, value: None)
    assert nw.main([]) == 0                            # the startup alarm is what the exit code reports
    assert "FAILED to set 3 h" in g_log(node)[0]


def test_main_shuts_down_normally_when_the_guaranteed_wake_cannot_be_read(node, monkeypatch):
    get = rb.i2c_get

    def i2c_get(reg):
        if reg in (nw.FIRMWARE_REG, nw.GUARANTEED_WAKE_REG):
            raise OSError("i2c error")
        return get(reg)
    monkeypatch.setattr(rb, "i2c_get", i2c_get)
    assert nw.main([]) == 0
    assert [stamp(w) for w in node["armed"]] == ["2026-10-12 17:00:00"]
    assert "can't set it" in g_log(node)[0]


def test_main_shuts_down_normally_when_the_guaranteed_wake_write_fails(node, monkeypatch):
    def i2c_set(reg, value):
        raise OSError("i2c error")
    monkeypatch.setattr(rb, "i2c_set", i2c_set)
    assert nw.main([]) == 0
    assert "can't set it" in g_log(node)[0]


def test_main_shuts_down_normally_when_the_guaranteed_wake_log_fails(node, monkeypatch):
    log = rb.log_to_wittypi

    def log_to_wittypi(message, now):
        if "Guaranteed wake" in message:
            raise OSError("disk full")
        log(message, now)
    monkeypatch.setattr(rb, "log_to_wittypi", log_to_wittypi)
    assert nw.main([]) == 0
    assert node["set"] == [(nw.GUARANTEED_WAKE_REG, 3)]


def test_main_dry_run_reports_the_guaranteed_wake_but_writes_nothing(node, capsys):
    assert nw.main(["--dry-run"]) == 0
    assert node["set"] == []
    assert "Would set the guaranteed wake 0x13 -> 3 h" in capsys.readouterr().out
    assert (node["dir"] / "wittyPi.log").read_text() == ""


def test_main_mid_wake_leaves_the_guaranteed_wake_alone(node, monkeypatch):
    # After a clock step (rearm_after_step): G counts only while off, the shutdown sets it
    node["regs"] = regs("2026-10-12 17:00:00")       # the next slot is armed
    assert nw.main(["--keep-shutdown-alarm"]) == 0
    node["regs"] = [0, 0, 0, 0]                       # and when it has to arm one
    monkeypatch.setattr(rb, "arm_startup", lambda wake, clear_shutdown=True: node.update(regs=regs(stamp(wake))))
    assert nw.main(["--keep-shutdown-alarm"]) == 0
    assert node["regs"] == regs("2026-10-12 17:00:00")
    assert node["set"] == []


def test_main_sets_the_guaranteed_wake_from_a_recovery_wake(node):
    (node["dir"] / "recovery-mark").write_text("")
    node["regs"] = regs("2026-10-12 19:40:00")       # recovery_boot armed now + 4 h
    assert nw.main([]) == 0
    assert node["armed"] == []
    assert node["set"] == [(nw.GUARANTEED_WAKE_REG, 6)]     # (4 + 1) / 0.92 = 5.4 -> 6


def test_main_recovery_wake_unreadable_uses_the_configured_fallback(node, monkeypatch):
    # GLM review: not the 120 min default when the unit's setting differs (no schedule: fixed delay)
    (node["dir"] / "recovery-mark").write_text("")
    (node["dir"] / "schedule.wpi").unlink()
    node["regs"] = [0, 0, 0, 0]
    monkeypatch.setattr(rb, "load_settings", lambda: dict(rb.DEFAULTS, fallback_delay_minutes=240))
    assert nw.main([]) == 0
    assert node["set"] == [(nw.GUARANTEED_WAKE_REG, 6)]     # (4 + 1) / 0.92 -> 6, not 4


def test_main_recovery_wake_unreadable_estimates_the_slot_recovery_boot_picks(node):
    # Opus review: with a schedule, recovery_boot arms the first slot min_delay (120 min) away:
    # from 15:40 that is not 17:00 but 09:00 tomorrow (17.3 h), not now + the 2 h fallback
    (node["dir"] / "recovery-mark").write_text("")
    node["regs"] = [0, 0, 0, 0]
    assert nw.main([]) == 0
    assert node["set"] == [(nw.GUARANTEED_WAKE_REG, 18)]    # capped; a 2 h guess would have given 4


def test_main_recovery_estimate_is_not_before_min_delay_past_the_schedule_end(node, monkeypatch):
    # Opus review: END between the boot (slot 17:00 armed, 4 h min delay) and the shutdown:
    # from now there is no slot, and now + a 2 h fallback would come before 17:00
    (node["dir"] / "schedule.wpi").write_text(BENCH_WPI.replace("END   2035-01-01 23:59:59",
                                                                 "END   2026-10-12 17:10:00"))
    (node["dir"] / "recovery-mark").write_text("")
    node["now"] = ts("2026-10-12 13:00:20")
    node["regs"] = [0, 0, 0, 0]
    monkeypatch.setattr(rb, "load_settings", lambda: dict(rb.DEFAULTS, min_delay_minutes=240))
    assert nw.main([]) == 0
    assert node["set"] == [(nw.GUARANTEED_WAKE_REG, 6)]     # (4 + 1) / 0.92 -> 6, not 4


@pytest.mark.parametrize("bad", ['"abc"', "null", "NaN", "Infinity", "9" * 400])
def test_main_recovery_estimate_ignores_a_bad_fallback_setting(node, monkeypatch, bad):
    # Opus review of fb3c85a: recovery_boot doesn't read the fallback when it finds a slot
    # (17:00, armed at 13:00), so a bad one must not pull the estimate back to now + 2 h
    (node["dir"] / "schedule.wpi").write_text(BENCH_WPI.replace("END   2035-01-01 23:59:59",
                                                                 "END   2026-10-12 17:10:00"))
    (node["dir"] / "runtime_config.json").write_text(
        '{"recovery_boot": {"min_delay_minutes": 240, "fallback_delay_minutes": %s}}' % bad)
    (node["dir"] / "recovery-mark").write_text("")
    node["now"] = ts("2026-10-12 13:00:20")
    node["regs"] = [0, 0, 0, 0]
    monkeypatch.setattr(rb, "load_settings", lambda: REAL_LOAD_SETTINGS(rb.RUNTIME_CONFIG))
    assert nw.main([]) == 0
    assert node["set"] == [(nw.GUARANTEED_WAKE_REG, 6)]     # from now + 4 h, not now + 2 h


@pytest.mark.parametrize("end", ["2035-01-01 23:59:59", "2026-10-12 17:10:00", "2026-10-12 13:30:00"])
@pytest.mark.parametrize("fallback", [1, 120, 600, True])
@pytest.mark.parametrize("min_delay", [0, 1, 120, 240, -60, True, float("nan"), float("inf"), float("-inf")])
@pytest.mark.parametrize("boot_at", ["13:00:00", "12:58:00"])     # 12:58: the 13:00 slot is under 4 min
@pytest.mark.parametrize("loaded", ["checked", "raw"])     # raw: the estimate checks min_delay itself
# (fallback_s is built from checked settings below, as main() gets it from rb.load_settings)
def test_recovery_estimate_is_never_before_what_the_boot_armed(tmp_path, monkeypatch, end, fallback, min_delay, boot_at, loaded):
    # Opus reviews of fb3c85a/689d5ae: compare with recovery_boot.choose_wake at the boot
    # (boot_at), the estimate at the shutdown 20 s later. choose_wake gets the raw values
    # (it runs rb.checked_settings itself, #445); load_settings returns them checked
    text = BENCH_WPI.replace("END   2035-01-01 23:59:59", "END   " + end)
    (tmp_path / "schedule.wpi").write_text(text)
    raw = dict(rb.DEFAULTS, min_delay_minutes=min_delay, fallback_delay_minutes=fallback)
    settings = rb.checked_settings(raw)
    monkeypatch.setattr(rb, "WITTYPI_DIR", str(tmp_path))
    monkeypatch.setattr(rb, "load_settings", lambda: settings if loaded == "checked" else raw)
    boot = ts("2026-10-12 " + boot_at)
    armed, _ = rb.choose_wake(boot, raw, text)
    assert armed >= boot + rb.MIN_LEAD_S
    fallback_s = max(float(settings["fallback_delay_minutes"]) * 60, 2 * nw.MARGIN_S)
    assert nw._recovery_wake_estimate(boot + 20, fallback_s) >= armed


@pytest.mark.parametrize("key", ["fallback_delay_minutes", "min_delay_minutes"])
@pytest.mark.parametrize("recovery", [False, True])
def test_main_survives_a_huge_delay_setting(node, monkeypatch, key, recovery):
    # Opus review: JSON allows a 400-digit integer; float() of it raises OverflowError
    (node["dir"] / "runtime_config.json").write_text('{"recovery_boot": {"%s": %s}}' % (key, "9" * 400))
    if recovery:
        (node["dir"] / "recovery-mark").write_text("")
        node["regs"] = [0, 0, 0, 0]
    monkeypatch.setattr(rb, "load_settings", lambda: REAL_LOAD_SETTINGS(rb.RUNTIME_CONFIG))
    assert nw.main([]) == 0
    assert node["set"]                                # G still set


def test_main_recovery_dry_run_writes_nothing(node):
    (node["dir"] / "recovery-mark").write_text("")
    assert nw.main(["--dry-run"]) == 0
    assert node["set"] == [] and (node["dir"] / "wittyPi.log").read_text() == ""


@pytest.mark.parametrize("recovery", [False, True])
def test_main_survives_a_malformed_runtime_config(node, monkeypatch, recovery):
    # Opus review: a top-level list made load_settings raise AttributeError out of main()
    # (the normal path, before 53b5e1b), so no wake was armed
    (node["dir"] / "runtime_config.json").write_text("[1, 2]")
    if recovery:
        (node["dir"] / "recovery-mark").write_text("")
        node["regs"] = [0, 0, 0, 0]                   # unreadable alarm: the estimate runs too
    monkeypatch.setattr(rb, "load_settings", lambda: REAL_LOAD_SETTINGS(rb.RUNTIME_CONFIG))
    assert nw.main([]) == 0
    if not recovery:
        assert [stamp(w) for w in node["armed"]] == ["2026-10-12 17:00:00"]


def test_main_leaves_a_parked_units_guaranteed_wake_alone(node):
    (node["dir"] / "schedule.wpi").unlink()
    (node["dir"] / "runtime_config.json").write_text('{"hold_awake": true}')
    assert nw.main([]) == 0
    assert node["set"] == []


def test_main_sets_the_guaranteed_wake_for_the_intended_wake_when_arming_fails(node, monkeypatch):
    def arm(wake):
        raise OSError("i2c error")
    monkeypatch.setattr(rb, "arm_startup", arm)
    assert nw.main([]) == 1
    assert node["set"] == [(nw.GUARANTEED_WAKE_REG, 3)]     # G is then the only wake


def test_main_sets_the_guaranteed_wake_with_an_unreadable_rtc(node, monkeypatch):
    def broken():
        raise OSError("no RTC")
    monkeypatch.setattr(rb, "rtc_now", broken)
    monkeypatch.setattr(nw.time, "time", lambda: ts("2026-10-12 15:40:00"))
    node["regs"] = [0, 0, 0, 0]
    assert nw.main([]) == 0
    assert node["set"] == [(nw.GUARANTEED_WAKE_REG, 4)]     # fallback 2 h -> (2 + 1) / 0.92 -> 4
