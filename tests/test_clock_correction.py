"""tools/transmit_ip.py correct_clock: set the clock from the API's X-Server-Time header (never Date)."""
from email.utils import formatdate
from unittest.mock import MagicMock, patch

import pytest

from tools import transmit_ip

REAL_PUBLIC_OFFSET = transmit_ip._public_offset
REAL_REARM = transmit_ip._rearm_next_wake
REARMED = []


@pytest.fixture(autouse=True)
def fresh_boot(tmp_path, monkeypatch):
    monkeypatch.setattr(transmit_ip, "TIME_SOURCE", str(tmp_path / "time-source"))
    monkeypatch.setattr(transmit_ip, "CLOCK_CHECKED", str(tmp_path / "clock-checked"))
    monkeypatch.setattr(transmit_ip, "_boot_id", lambda: "boot-1")
    monkeypatch.setattr(transmit_ip, "CLOCK_REFUSED", str(tmp_path / "clock_refused.json"))
    monkeypatch.setattr(transmit_ip, "_public_offset", lambda: None)      # no network in tests
    monkeypatch.setattr(transmit_ip, "_request_gps_fix", lambda: None)
    REARMED.clear()
    monkeypatch.setattr(transmit_ip, "_rearm_next_wake", lambda off: REARMED.append(off))
    return tmp_path


def _result(server_ts, rtt=0.4):
    return {"success": True, "server_time": f"{server_ts:.3f}", "rtt_s": rtt}


def test_small_offset_left_alone():
    with patch("tools.transmit_ip.os.path.exists", return_value=True), \
         patch("tools.transmit_ip.time.time", return_value=2_000_000_000.0), \
         patch("tools.transmit_ip.subprocess.run") as run:
        assert transmit_ip.correct_clock(_result(2_000_000_001)) is None    # 1.2 s: within 2 s
    run.assert_not_called()


def test_large_offset_corrected_through_the_helper():
    with patch("tools.transmit_ip.os.path.exists", side_effect=lambda p: p == transmit_ip.SET_CLOCK), \
         patch("tools.transmit_ip.time.time", return_value=2_000_000_000.0), \
         patch("tools.transmit_ip.subprocess.run", return_value=MagicMock(returncode=0)) as run:
        offset = transmit_ip.correct_clock(_result(2_000_003_600))      # an hour ahead (DST)
    assert abs(offset - 3600.2) < 0.01                                  # +0.2 half rtt
    assert run.call_args[0][0] == ["doas", "/usr/local/sbin/watercam-set-clock", "2000003600.200"]


def test_no_helper_or_no_header():
    with patch("tools.transmit_ip.os.path.exists", return_value=False):
        assert transmit_ip.correct_clock(_result(2_000_003_600)) is None
    assert transmit_ip.correct_clock({"success": True}) is None
    with patch("tools.transmit_ip.os.path.exists", return_value=True):
        assert transmit_ip.correct_clock({"server_time": "not a time"}) is None


def test_helper_failure_reported_not_raised():
    with patch("tools.transmit_ip.os.path.exists", side_effect=lambda p: p == transmit_ip.SET_CLOCK), \
         patch("tools.transmit_ip.time.time", return_value=2_000_000_000.0), \
         patch("tools.transmit_ip.subprocess.run", return_value=MagicMock(returncode=1, stderr="no", stdout="")):
        assert transmit_ip.correct_clock(_result(2_000_003_600)) is None


def _run_check(server_ts=2_000_003_600):
    with patch("tools.transmit_ip.os.path.exists", side_effect=lambda p: p == transmit_ip.SET_CLOCK), \
         patch("tools.transmit_ip._time_source", return_value=_time_source[0]), \
         patch("tools.transmit_ip.time.time", return_value=2_000_000_000.0), \
         patch("tools.transmit_ip.subprocess.run", return_value=MagicMock(returncode=0)) as run:
        transmit_ip.correct_clock(_result(server_ts))
    return run.call_count


_time_source = [""]


def test_only_once_per_boot(monkeypatch):
    _time_source[0] = ""
    assert _run_check() == 1
    assert _run_check() == 0                       # same boot: not again
    monkeypatch.setattr(transmit_ip, "_boot_id", lambda: "boot-2")
    assert _run_check() == 1                       # next boot


def test_skipped_when_network_or_gps_set_the_time(monkeypatch):
    try:
        for i, source in enumerate(("network", "gps", "server")):
            monkeypatch.setattr(transmit_ip, "_boot_id", lambda i=i: f"boot-{i}")
            _time_source[0] = source
            assert _run_check() == 0
        monkeypatch.setattr(transmit_ip, "_boot_id", lambda: "boot-lora")
        _time_source[0] = "lora"
        assert _run_check() == 1                   # a clock from LoRa time is still checked
    finally:
        _time_source[0] = ""


def _correct(result, now=2_000_000_000.0, returncodes=(0,)):
    codes = iter(returncodes)
    with patch("tools.transmit_ip.os.path.exists", side_effect=lambda p: p == transmit_ip.SET_CLOCK), \
         patch("tools.transmit_ip.time.time", return_value=now), \
         patch("tools.transmit_ip.time.monotonic", return_value=500.0), \
         patch("tools.transmit_ip.subprocess.run",
               side_effect=lambda *a, **k: MagicMock(returncode=next(codes), stderr="", stdout="")) as run, \
         patch("tools.capture_time.mark_clock_verified"):
        offset = transmit_ip.correct_clock(result)
    return offset, [c[0][0][2] for c in run.call_args_list]


def test_x_server_time_is_used_to_the_millisecond_and_date_ignored():
    offset, args = _correct({"server_time": "2000000003.250", "server_date": formatdate(2_000_000_009, usegmt=True),
                             "rtt_s": 0.5})
    assert offset == pytest.approx(3.5) and args == ["2000000003.500"]


def test_date_alone_or_a_bad_x_server_time_sets_nothing():
    # API #327: an unsynchronized server leaves X-Server-Time out but still sends Date,
    # which may be wrong; the node never takes the clock from Date
    for result in ({"server_date": formatdate(2_000_003_600, usegmt=True), "rtt_s": 0},
                   *({"server_time": bad, "server_date": formatdate(2_000_003_600, usegmt=True), "rtt_s": 0}
                     for bad in ("soon", "nan", "inf", ""))):
        transmit_ip_reset()
        offset, args = _correct(result)
        assert offset is None and args == []


def test_a_reply_without_server_time_leaves_the_boot_s_check_for_a_later_reply():
    # The early return comes before the once-per-boot mark: a reply from an
    # unsynchronized server must not use up this boot's clock check
    import os
    offset, args = _correct({"server_date": formatdate(2_000_000_000, usegmt=True), "rtt_s": 0})
    assert offset is None and args == []
    assert not os.path.exists(transmit_ip.CLOCK_CHECKED)
    offset, args = _correct({"server_time": "2000003600.000", "rtt_s": 0})
    assert offset == pytest.approx(3600.0) and args == ["2000003600.000"]


def transmit_ip_reset():
    import os
    try:
        os.unlink(transmit_ip.CLOCK_CHECKED)
    except OSError:
        pass


def test_within_2_s_by_x_server_time_is_left_alone():
    offset, args = _correct({"server_time": "2000000001.900", "rtt_s": 0.1})
    assert offset is None and args == []


def test_the_offset_is_from_when_the_reply_arrived():
    # The reply arrived 7 s before correct_clock ran: the offset is from then
    offset, args = _correct({"server_time": "2000000010.000", "received_at": 1_999_999_993.0, "rtt_s": 0},
                            now=2_000_000_000.0)
    assert offset == pytest.approx(17.0) and args == ["2000000017.000"]


def test_an_old_helper_gets_whole_seconds():
    offset, args = _correct({"server_time": "2000000010.600", "rtt_s": 0}, returncodes=(2, 0))
    assert offset == pytest.approx(10.6) and args == ["2000000010.600", "2000000011"]


def test_a_slow_round_trip_adds_at_most_the_return_leg_cap():
    # 5.75 s round trip (a fresh cellular link): the reply's way back counts as
    # RETURN_LEG_MAX_S, not half the round trip (docs/TIME_SYNC.md)
    offset, args = _correct({"server_time": "2000000010.000", "rtt_s": 5.75})
    assert offset == pytest.approx(10.25) and args == ["2000000010.250"]


def test_a_fast_round_trip_still_adds_half_of_it():
    offset, args = _correct({"server_time": "2000000010.000", "rtt_s": 0.3})
    assert offset == pytest.approx(10.15) and args == ["2000000010.150"]


def test_a_slow_upload_does_not_move_a_clock_that_is_right():
    # The clock is 0.1 s behind the server; a 5.75 s round trip used to make
    # that look like 2.98 s, over the 2 s tolerance, and set the clock ahead
    offset, args = _correct({"server_time": "2000000000.100", "rtt_s": 5.75})
    assert offset is None and args == []


def test_a_bad_round_trip_counts_as_none():
    # A negative or non-finite rtt_s adds nothing, and never makes the time NaN
    for rtt in (-3.0, float("nan"), float("inf"), "x"):
        assert transmit_ip.server_time({"server_time": "2000000010.000", "rtt_s": rtt}) == pytest.approx(2_000_000_010.0)


def test_network_time_uses_the_same_cap():
    # config/wittypi/network_time.py runs outside the venv and can't import transmit_ip
    import importlib.util
    from pathlib import Path
    path = Path(__file__).resolve().parent.parent / "config" / "wittypi" / "network_time.py"
    spec = importlib.util.spec_from_file_location("network_time_cap", path)
    nt = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(nt)
    assert nt.RETURN_LEG_MAX_S == transmit_ip.RETURN_LEG_MAX_S


def test_root_runs_the_clock_helper_without_doas(monkeypatch):
    monkeypatch.setattr(transmit_ip.os, "geteuid", lambda: 0)
    with patch("tools.transmit_ip.os.path.exists", side_effect=lambda p: p == transmit_ip.SET_CLOCK), \
         patch("tools.transmit_ip.time.time", return_value=2_000_000_000.0), \
         patch("tools.transmit_ip.subprocess.run", return_value=MagicMock(returncode=0)) as run:
        transmit_ip.correct_clock(_result(2_000_003_600))
    assert run.call_args[0][0] == ["/usr/local/sbin/watercam-set-clock", "2000003600.200"]


# ── Offsets over 24 h with a valid RTC (#419: 010 lost a day on 2026-12-08) ──

DAY = 86400


def _big(offset, monkeypatch, boot="boot-1", public=None, now=2_000_000_000.0):
    """correct_clock with an RTC that looks valid; returns (offset applied or None, helper args)."""
    monkeypatch.setattr(transmit_ip, "_boot_id", lambda: boot)
    monkeypatch.setattr(transmit_ip, "_public_offset", lambda: public)
    return _correct({"server_time": f"{now + offset:.3f}", "rtt_s": 0}, now=now)


def test_a_whole_day_off_is_applied_at_once(monkeypatch):
    # 010's 06:02 wake: 86400.x s behind, nothing else to ask
    offset, args = _big(DAY + 0.5, monkeypatch)
    assert offset == pytest.approx(DAY + 0.5) and args == [f"{2_000_000_000 + DAY + 0.5:.3f}"]


def test_whole_days_within_60_s_up_to_31_days(monkeypatch):
    for i, off in enumerate((2 * DAY - 10, -DAY + 30, 31 * DAY + 59, -31 * DAY)):
        offset, _ = _big(off, monkeypatch, boot=f"b{i}")
        assert offset == pytest.approx(off), off
    for i, off in enumerate((DAY + 3600, 90000.5, 32 * DAY, DAY + 61)):
        transmit_ip._clear_refused()                              # each on its own, not confirming another
        offset, args = _big(off, monkeypatch, boot=f"n{i}")
        assert offset is None and args == [], off


def test_other_offsets_need_a_second_boot_that_agrees(monkeypatch, fresh_boot):
    offset, args = _big(DAY + 3600, monkeypatch, boot="boot-1")
    assert offset is None and args == []                          # refused, saved
    assert (fresh_boot / "clock_refused.json").exists()
    offset, args = _big(DAY + 3600 + 20, monkeypatch, boot="boot-2")
    assert offset == pytest.approx(DAY + 3620)                    # agrees within 60 s: applied
    assert not (fresh_boot / "clock_refused.json").exists()


def test_a_second_boot_that_disagrees_is_refused_and_replaces_the_saved_one(monkeypatch):
    assert _big(DAY + 3600, monkeypatch, boot="boot-1")[0] is None
    assert _big(DAY + 7200, monkeypatch, boot="boot-2")[0] is None        # 3600 s apart
    assert _big(DAY + 7230, monkeypatch, boot="boot-3")[0] == pytest.approx(DAY + 7230)


def test_the_same_boot_never_confirms_itself(monkeypatch):
    assert _big(DAY + 3600, monkeypatch, boot="boot-1")[0] is None
    transmit_ip_reset()                                           # even if the per-boot mark is lost
    assert _big(DAY + 3600, monkeypatch, boot="boot-1")[0] is None


def test_public_time_that_agrees_applies_any_offset(monkeypatch):
    offset, _ = _big(DAY + 3600, monkeypatch, public=DAY + 3600 + 1.5)
    assert offset == pytest.approx(DAY + 3600)                    # the API's own, more precise, offset


def test_public_time_that_disagrees_vetoes_even_a_whole_day(monkeypatch, fresh_boot):
    # The RTC is right and the API's clock is a day off: the public servers say so
    offset, args = _big(DAY + 0.4, monkeypatch, public=0.3)
    assert offset is None and args == []
    assert not (fresh_boot / "clock_refused.json").exists()       # nothing saved to confirm later


def test_a_refused_offset_asks_for_a_gps_fix(monkeypatch):
    asked = []
    monkeypatch.setattr(transmit_ip, "_request_gps_fix", lambda: asked.append(1))
    _big(DAY + 3600, monkeypatch)
    assert asked == [1]
    asked.clear()
    _big(3600, monkeypatch, boot="boot-9")                        # under 24 h: no request
    _big(DAY + 0.5, monkeypatch, boot="boot-10")                  # applied: a fix couldn't change it
    _big(DAY + 7200, monkeypatch, boot="boot-11", public=DAY + 7200)
    _big(DAY, monkeypatch, boot="boot-12", public=0.0)            # vetoed: the clock is right
    assert asked == []


def test_a_clock_that_agrees_clears_a_saved_refusal(monkeypatch, fresh_boot):
    assert _big(DAY + 3600, monkeypatch, boot="boot-1")[0] is None
    offset, args = _big(0.5, monkeypatch, boot="boot-2")
    assert offset is None and args == []
    assert not (fresh_boot / "clock_refused.json").exists()


def test_an_untrusted_rtc_still_applies_at_once(monkeypatch):
    monkeypatch.setattr(transmit_ip, "_boot_id", lambda: "boot-u")
    with patch("tools.transmit_ip.os.path.exists",
               side_effect=lambda p: p in (transmit_ip.SET_CLOCK, transmit_ip.RTC_UNTRUSTED)), \
         patch("tools.transmit_ip.time.time", return_value=2_000_000_000.0), \
         patch("tools.transmit_ip.subprocess.run", return_value=MagicMock(returncode=0)) as run:
        offset = transmit_ip.correct_clock({"server_time": f"{2_000_000_000 + DAY + 3600:.3f}", "rtt_s": 0})
    assert offset == pytest.approx(DAY + 3600) and run.call_count == 1


def test_a_corrupt_state_file_is_ignored(monkeypatch, fresh_boot):
    (fresh_boot / "clock_refused.json").write_text("{not json")
    assert _big(DAY + 3600, monkeypatch, boot="boot-1")[0] is None
    assert _big(DAY + 3600, monkeypatch, boot="boot-2")[0] == pytest.approx(DAY + 3600)


def test_negative_offsets_on_every_path(monkeypatch):
    # The RTC a day or more AHEAD
    assert _big(-(DAY + 3600), monkeypatch, boot="b1")[0] is None
    assert _big(-(DAY + 3610), monkeypatch, boot="b2")[0] == pytest.approx(-(DAY + 3610))
    assert _big(-(DAY + 5), monkeypatch, boot="b3")[0] == pytest.approx(-(DAY + 5))
    assert _big(-(3 * DAY), monkeypatch, boot="b4", public=-(3 * DAY) - 20)[0] == pytest.approx(-3 * DAY)
    assert _big(-(DAY + 9), monkeypatch, boot="b5", public=1.0)[0] is None


def test_a_large_step_re_arms_the_witty_pi_at_once(monkeypatch):
    _big(DAY + 0.5, monkeypatch, boot="r1")
    assert REARMED == [pytest.approx(DAY + 0.5)]
    REARMED.clear()
    _correct({"server_time": "2000000010.000", "rtt_s": 0})       # 10 s: the alarms are fine
    assert REARMED == []


def _alarm_regs(rb, regs, t):
    return {r: rb._bcd(v) for r, v in zip(regs, (t.second, t.minute, t.hour, t.day))}


def _run_rearm(monkeypatch, regs, now, offset, wittypi_dir=None):
    from tools import ensure_next_wake as enw
    rb = enw.rb                                                   # imported as top-level recovery_boot
    if wittypi_dir is not None:
        monkeypatch.setattr(rb, "WITTYPI_DIR", str(wittypi_dir))
    written, calls = {}, []
    monkeypatch.setattr(rb, "i2c_get", lambda r: regs.get(r, 0))
    monkeypatch.setattr(rb, "i2c_set", lambda r, v: written.__setitem__(r, v))
    monkeypatch.setattr(enw, "main", lambda argv: calls.append(argv) or 0)
    with patch("tools.ensure_next_wake.time.time", return_value=now):
        enw.rearm_after_step(offset)
    return written, calls


def test_re_arm_moves_both_alarms_by_the_step_and_keeps_the_shutdown(monkeypatch, tmp_path):
    from datetime import datetime
    from tools import ensure_next_wake as enw
    rb = enw.rb
    now = datetime(2026, 12, 9, 6, 5, 0).timestamp()              # after a +1 day step
    # No schedule.wpi (tmp_path is empty): ALARM1 counts as a non-slot wake and moves too
    regs = {**_alarm_regs(rb, rb.ALARM1_REGS, datetime(2026, 12, 8, 8, 0, 0)),     # armed on the
            **_alarm_regs(rb, rb.ALARM2_REGS, datetime(2026, 12, 8, 6, 12, 0))}    # day-slow clock
    written, calls = _run_rearm(monkeypatch, regs, now, DAY, wittypi_dir=tmp_path)
    assert [written[r] for r in rb.ALARM1_REGS] == [rb._bcd(v) for v in (0, 0, 8, 9)]    # 12-09 08:00
    assert [written[r] for r in rb.ALARM2_REGS] == [rb._bcd(v) for v in (0, 12, 6, 9)]   # 12-09 06:12
    assert calls == [["--keep-shutdown-alarm"]]


def test_re_arm_across_a_month_end_and_with_nothing_armed(monkeypatch, tmp_path):
    from datetime import datetime
    from tools import ensure_next_wake as enw
    rb = enw.rb
    now = datetime(2026, 12, 1, 6, 5, 0).timestamp()              # gained-day clock read Dec 2: -1 day
    regs = _alarm_regs(rb, rb.ALARM2_REGS, datetime(2026, 12, 2, 6, 12, 0))
    written, calls = _run_rearm(monkeypatch, regs, now, -DAY, wittypi_dir=tmp_path)
    assert [written[r] for r in rb.ALARM2_REGS] == [rb._bcd(v) for v in (0, 12, 6, 1)]   # Dec 1 06:12
    assert not any(r in written for r in rb.ALARM1_REGS)                                 # unarmed: left
    now = datetime(2026, 12, 1, 6, 5, 0).timestamp()              # lost a day across Nov 30
    regs = _alarm_regs(rb, rb.ALARM1_REGS, datetime(2026, 11, 30, 7, 0, 0))
    written, _ = _run_rearm(monkeypatch, regs, now, DAY, wittypi_dir=tmp_path)
    assert [written[r] for r in rb.ALARM1_REGS] == [rb._bcd(v) for v in (0, 0, 7, 1)]    # Dec 1 07:00


BENCH_WPI = """\
BEGIN 2026-01-01 08:00:00
END   2035-01-01 23:59:59
""" + "ON    M15\nOFF   H1 M45\n" * 4 + "ON    M15\nOFF   H15 M45\n"       # 08, 10, 12, 14, 16


def test_a_slot_startup_stays_on_the_slot_after_a_small_backward_step(monkeypatch, tmp_path):
    # Review of 0d8e247: true time 09:00, the clock was 5 min ahead and the daemon armed the
    # 10:00 slot. Shifted by -300 s it read 09:55, which decide() keeps: an early, extra wake
    from datetime import datetime
    from tools import ensure_next_wake as enw
    rb = enw.rb
    (tmp_path / "schedule.wpi").write_text(BENCH_WPI)
    monkeypatch.setattr(rb, "WITTYPI_DIR", str(tmp_path))
    now = datetime(2026, 12, 9, 9, 0, 0).timestamp()
    slot = datetime(2026, 12, 9, 10, 0, 0)
    regs = {**_alarm_regs(rb, rb.ALARM1_REGS, slot),
            **_alarm_regs(rb, rb.ALARM2_REGS, datetime(2026, 12, 9, 9, 15, 0))}
    written, calls = _run_rearm(monkeypatch, regs, now, -300)
    assert not any(r in written for r in rb.ALARM1_REGS)                                 # slot kept
    assert [written[r] for r in rb.ALARM2_REGS] == [rb._bcd(v) for v in (0, 10, 9, 9)]   # end moves
    armed = enw.armed_startup([regs[r] for r in rb.ALARM1_REGS], now)
    wake, why = enw.decide(now, armed, BENCH_WPI)
    assert wake is None and armed == slot.timestamp()                                    # 10:00 stands


def test_a_slot_startup_a_day_off_is_left_for_decide_to_replace(monkeypatch, tmp_path):
    from datetime import datetime
    from tools import ensure_next_wake as enw
    rb = enw.rb
    (tmp_path / "schedule.wpi").write_text(BENCH_WPI)
    monkeypatch.setattr(rb, "WITTYPI_DIR", str(tmp_path))
    now = datetime(2026, 12, 9, 6, 5, 0).timestamp()              # 010: the clock lost a day
    regs = _alarm_regs(rb, rb.ALARM1_REGS, datetime(2026, 12, 8, 8, 0, 0))
    written, _ = _run_rearm(monkeypatch, regs, now, DAY)
    assert not any(r in written for r in rb.ALARM1_REGS)
    armed = enw.armed_startup([regs[r] for r in rb.ALARM1_REGS], now)
    wake, _ = enw.decide(now, armed, BENCH_WPI)
    assert wake == datetime(2026, 12, 9, 8, 0, 0).timestamp()     # the real next slot


def test_an_emergency_wake_near_a_slot_still_moves(monkeypatch, tmp_path):
    from datetime import datetime
    from tools import ensure_next_wake as enw
    rb = enw.rb
    (tmp_path / "schedule.wpi").write_text(BENCH_WPI)
    now = datetime(2026, 12, 9, 13, 50, 0).timestamp()
    regs = _alarm_regs(rb, rb.ALARM1_REGS, datetime(2026, 12, 9, 14, 0, 20))  # 20 s off the 14:00 slot
    written, _ = _run_rearm(monkeypatch, regs, now, 1200, wittypi_dir=tmp_path)
    assert [written[r] for r in rb.ALARM1_REGS] == [rb._bcd(v) for v in (20, 20, 14, 9)]


def test_a_non_slot_startup_moves_with_the_step(monkeypatch, tmp_path):
    # An emergency or fallback wake counted from "now" keeps its distance
    from datetime import datetime
    from tools import ensure_next_wake as enw
    rb = enw.rb
    (tmp_path / "schedule.wpi").write_text(BENCH_WPI)
    monkeypatch.setattr(rb, "WITTYPI_DIR", str(tmp_path))
    now = datetime(2026, 12, 9, 9, 0, 0).timestamp()
    regs = _alarm_regs(rb, rb.ALARM1_REGS, datetime(2026, 12, 9, 9, 25, 0))   # now + 20 min, old clock
    written, _ = _run_rearm(monkeypatch, regs, now, -300)
    assert [written[r] for r in rb.ALARM1_REGS] == [rb._bcd(v) for v in (0, 20, 9, 9)]


def test_re_arm_writes_the_shutdown_alarm_first(monkeypatch, tmp_path):
    from datetime import datetime
    from tools import ensure_next_wake as enw
    rb = enw.rb
    monkeypatch.setattr(rb, "WITTYPI_DIR", str(tmp_path))
    order = []
    regs = {**_alarm_regs(rb, rb.ALARM1_REGS, datetime(2026, 12, 9, 9, 25, 0)),
            **_alarm_regs(rb, rb.ALARM2_REGS, datetime(2026, 12, 9, 9, 15, 0))}
    monkeypatch.setattr(rb, "i2c_get", lambda r: regs.get(r, 0))
    monkeypatch.setattr(rb, "i2c_set", lambda r, v: order.append(r))
    monkeypatch.setattr(enw, "main", lambda argv: 0)
    with patch("tools.ensure_next_wake.time.time", return_value=datetime(2026, 12, 9, 9, 0).timestamp()):
        enw.rearm_after_step(-300)
    assert order[0] in rb.ALARM2_REGS


def test_re_arm_only_over_a_minute(monkeypatch):
    _correct({"server_time": "2000000060.000", "rtt_s": 0})
    assert REARMED == []
    transmit_ip_reset()
    _correct({"server_time": "2000000061.000", "rtt_s": 0})
    assert REARMED == [pytest.approx(61.0)]


def test_all_three_disagreeing_asks_for_gps(monkeypatch):
    asked = []
    monkeypatch.setattr(transmit_ip, "_request_gps_fix", lambda: asked.append(1))
    assert _big(DAY + 0.4, monkeypatch, public=3 * DAY)[0] is None
    assert asked == [1]


def test_ensure_next_wake_can_keep_the_shutdown_alarm(monkeypatch):
    from tools import ensure_next_wake as enw
    seen = []
    monkeypatch.setattr(enw.rb, "arm_startup", lambda wake, clear_shutdown=True: seen.append(clear_shutdown))
    monkeypatch.setattr(enw.rb, "rtc_now", lambda: 2_000_000_000.0)
    monkeypatch.setattr(enw.rb, "i2c_get", lambda r: 0)
    enw._arm_and_check(2_000_003_600.0, keep_shutdown=True)
    enw._arm_and_check(2_000_003_600.0)
    assert seen == [False, True]


def test_public_time_ignores_certificate_dates_and_times_out(monkeypatch):
    import ssl
    import types
    contexts = []

    def fetch_date(url, opener):          # called without allow_date: public servers have only Date
        with patch("urllib.request.urlopen", side_effect=lambda req, timeout, context: contexts.append(context)):
            opener("req", timeout=8, context=None)
        return 2_000_000_100.0

    nt = types.SimpleNamespace(PUBLIC=("https://a",), fetch_date=fetch_date,
                               CLOCK_FLOOR=1_767_225_600, CLOCK_CEILING=4_102_444_800)
    monkeypatch.setattr(transmit_ip, "_load_network_time", lambda: nt)
    with patch("tools.transmit_ip.time.time", return_value=2_000_000_000.0):
        assert REAL_PUBLIC_OFFSET() == pytest.approx(100.0)
    assert contexts[0].verify_flags & transmit_ip._SSL_NO_CHECK_TIME
    assert contexts[0].verify_mode == ssl.CERT_REQUIRED and contexts[0].check_hostname

    import time as _time
    nt.fetch_date = lambda url, opener: _time.sleep(3)             # a name lookup that hangs
    monkeypatch.setattr(transmit_ip, "PUBLIC_TIME_TIMEOUT_S", 0.2)
    t0 = _time.monotonic()
    assert REAL_PUBLIC_OFFSET() is None
    assert _time.monotonic() - t0 < 1.5


def test_a_saved_refusal_is_dropped_when_network_or_gps_set_the_clock(monkeypatch, fresh_boot):
    assert _big(DAY + 3600, monkeypatch, boot="boot-1")[0] is None
    monkeypatch.setattr(transmit_ip, "_time_source", lambda: "network")
    assert _big(DAY + 3600, monkeypatch, boot="boot-2")[0] is None
    assert not (fresh_boot / "clock_refused.json").exists()


def _stepped_during_public_time(monkeypatch, fresh_boot, write_source):
    """A day-slow clock; while public time is asked (20 s, no answer) the clock steps a day
    forward to the true time, by GPS (writing its time source) or otherwise."""
    now, clock, mono = 2_000_000_000.0, [2_000_000_000.0], [500.0]

    def public():
        clock[0] += DAY + 20
        mono[0] += 20
        if write_source:
            (fresh_boot / "time-source").write_text("gps")
        return None
    monkeypatch.setattr(transmit_ip, "_public_offset", public)
    with patch("tools.transmit_ip.os.path.exists", side_effect=lambda p: p == transmit_ip.SET_CLOCK), \
         patch("tools.transmit_ip.time.time", side_effect=lambda: clock[0]), \
         patch("tools.transmit_ip.time.monotonic", side_effect=lambda: mono[0]), \
         patch("tools.transmit_ip.subprocess.run",
               return_value=MagicMock(returncode=0, stderr="", stdout="")) as run:
        offset = transmit_ip.correct_clock({"server_time": f"{now + DAY + 0.5:.3f}", "rtt_s": 0,
                                            "received_at": now})
    return offset, [c[0][0][2] for c in run.call_args_list]


def test_a_gps_step_while_public_time_is_asked_is_not_applied_again(monkeypatch, fresh_boot):
    # Review of #424: the whole-day rule added +1 day to a clock GPS had just set right
    offset, args = _stepped_during_public_time(monkeypatch, fresh_boot, write_source=True)
    assert offset is None and args == []


def test_the_target_is_the_servers_time_carried_by_the_monotonic_clock(monkeypatch, fresh_boot):
    # Any other step meanwhile: the clock is set to the server's time now, not clock + offset
    offset, args = _stepped_during_public_time(monkeypatch, fresh_boot, write_source=False)
    assert offset == pytest.approx(DAY + 0.5)
    assert args == [f"{2_000_000_000 + DAY + 20.5:.3f}"]


def test_a_failed_helper_keeps_the_saved_refusal(monkeypatch, fresh_boot):
    assert _big(DAY + 3600, monkeypatch, boot="boot-1")[0] is None
    monkeypatch.setattr(transmit_ip, "_boot_id", lambda: "boot-2")
    offset, _ = _correct({"server_time": f"{2_000_000_000 + DAY + 3600:.3f}", "rtt_s": 0},
                         returncodes=(1,))
    assert offset is None
    assert (fresh_boot / "clock_refused.json").exists()        # boot 3 can still confirm it


def test_a_step_waits_for_a_gps_step_in_progress_and_then_leaves_it(monkeypatch, fresh_boot):
    # Review of 1d379aa: GPS stepped between the source check and the helper; both re-armed
    import threading
    from tools import clock_lock
    done = []
    with clock_lock.held() as got:                 # GPS is mid-step: it holds the lock
        assert got
        worker = threading.Thread(target=lambda: done.append(_correct(_result(2_000_003_600))))
        worker.start()
        worker.join(0.5)
        assert worker.is_alive()                   # waiting for the lock
        (fresh_boot / "time-source").write_text("gps")    # the helper's last act, under the lock
    worker.join(5)
    offset, args = done[0]
    assert offset is None and args == []
    assert REARMED == []


def test_a_step_between_the_reply_and_the_check_is_carried_by_the_monotonic_clock(monkeypatch):
    # The reply came 30 s ago (monotonic) to a clock an hour slow; the wall clock has been
    # stepped 30 min forward since, by something that wrote no time source
    now = 2_000_000_000.0
    at_reply = now - 30 - 1800
    result = {"server_time": f"{at_reply + 3600:.3f}", "rtt_s": 0, "received_at": at_reply,
              "received_mono": 470.0}
    offset, args = _correct(result, now=now)                  # monotonic 500 in _correct
    assert offset == pytest.approx(3600)                       # as measured at the reply
    assert args == [f"{now + 1800:.3f}"]                       # the server's time now, not clock + offset


def test_a_refusal_also_survives_a_failed_small_correction(monkeypatch, fresh_boot):
    assert _big(DAY + 3600, monkeypatch, boot="boot-1")[0] is None
    monkeypatch.setattr(transmit_ip, "_boot_id", lambda: "boot-2")
    offset, _ = _correct({"server_time": f"{2_000_000_000 + 7200:.3f}", "rtt_s": 0}, returncodes=(1,))
    assert offset is None
    assert (fresh_boot / "clock_refused.json").exists()        # kept until a clock is actually set


def test_the_second_boot_rule_stops_at_31_days(monkeypatch, fresh_boot):
    # User 12-10: a server whose own clock is wrong the same way twice moves the clock at most 31 days
    off = 40 * DAY + 3600
    assert _big(off, monkeypatch, boot="boot-1")[0] is None
    assert not (fresh_boot / "clock_refused.json").exists()          # nothing saved to confirm
    assert _big(off, monkeypatch, boot="boot-2")[0] is None
    ok = 30 * DAY + 3600
    assert _big(ok, monkeypatch, boot="boot-3")[0] is None
    assert _big(ok, monkeypatch, boot="boot-4")[0] == pytest.approx(ok)


def test_a_refusal_older_than_3_days_confirms_nothing(monkeypatch, fresh_boot):
    import json
    now = 2_000_000_000.0
    for age, applied in ((3 * DAY - 60, True), (3 * DAY + 60, False), (-120, False)):
        (fresh_boot / "clock_refused.json").write_text(
            json.dumps({"boot": "old", "offset": DAY + 3600, "t": now - age}))
        transmit_ip_reset()
        offset, _ = _big(DAY + 3600, monkeypatch, boot=f"new{age}", now=now)
        assert (offset is not None) == applied, age


def test_public_time_still_backs_any_size(monkeypatch):
    offset, _ = _big(40 * DAY + 3600, monkeypatch, public=40 * DAY + 3600 + 2)
    assert offset == pytest.approx(40 * DAY + 3600)


def test_a_gps_fix_that_agreed_this_boot_refuses_a_large_server_time(monkeypatch, fresh_boot):
    # PR #424 review: GPS agreed with the clock this boot, so a server time over 24 h off is wrong:
    # not applied (even a whole number of days, even with public time agreeing) and not saved
    from tools import clock_lock
    monkeypatch.setattr(clock_lock, "boot_id", lambda: "boot-1")
    clock_lock.mark_gps_agreed()
    assert _big(DAY + 0.5, monkeypatch)[0] is None
    assert _big(DAY + 3600, monkeypatch, public=DAY + 3600)[0] is None
    assert _big(DAY + 3600, monkeypatch)[0] is None
    assert not (fresh_boot / "clock_refused.json").exists()
    # The next boot has no GPS agreement and nothing saved to confirm
    monkeypatch.setattr(clock_lock, "boot_id", lambda: "boot-2")
    assert _big(DAY + 3600, monkeypatch, boot="boot-2")[0] is None
    assert (fresh_boot / "clock_refused.json").exists()


def test_a_gps_agreement_from_an_earlier_boot_counts_for_nothing(monkeypatch, fresh_boot):
    from tools import clock_lock
    monkeypatch.setattr(clock_lock, "boot_id", lambda: "boot-0")
    clock_lock.mark_gps_agreed()
    monkeypatch.setattr(clock_lock, "boot_id", lambda: "boot-1")
    assert _big(DAY + 0.5, monkeypatch)[0] == pytest.approx(DAY + 0.5)


def test_a_gps_agreement_during_the_public_time_check_stops_the_save(monkeypatch, fresh_boot):
    # The fix agrees while public time is asked (outside the lock): the refusal is not saved
    from tools import clock_lock
    monkeypatch.setattr(clock_lock, "boot_id", lambda: "boot-1")

    def public_while_gps_agrees():
        clock_lock.mark_gps_agreed()
        return None
    monkeypatch.setattr(transmit_ip, "_boot_id", lambda: "boot-1")
    monkeypatch.setattr(transmit_ip, "_public_offset", public_while_gps_agrees)
    assert _correct({"server_time": f"{2_000_000_000.0 + DAY + 3600:.3f}", "rtt_s": 0})[0] is None
    assert not (fresh_boot / "clock_refused.json").exists()


def _gps_agrees_during_public_check(monkeypatch):
    from tools import clock_lock
    monkeypatch.setattr(clock_lock, "boot_id", lambda: "boot-1")

    def public_while_gps_agrees():
        clock_lock.mark_gps_agreed()
        return None
    monkeypatch.setattr(transmit_ip, "_boot_id", lambda: "boot-1")
    monkeypatch.setattr(transmit_ip, "_public_offset", public_while_gps_agrees)


def test_a_gps_agreement_during_the_check_stops_a_whole_day_step(monkeypatch, fresh_boot):
    # Review of f1a8dde: the backed paths were not checked again under the lock
    _gps_agrees_during_public_check(monkeypatch)
    offset, args = _correct({"server_time": f"{2_000_000_000.0 + DAY + 0.5:.3f}", "rtt_s": 0})
    assert offset is None and args == []


def test_a_gps_agreement_during_the_check_stops_a_confirmed_step(monkeypatch, fresh_boot):
    import json
    refused = fresh_boot / "clock_refused.json"
    refused.write_text(json.dumps({"boot": "boot-0", "offset": DAY + 3600, "t": 2_000_000_000 - 3600}))
    _gps_agrees_during_public_check(monkeypatch)
    offset, args = _correct({"server_time": f"{2_000_000_000.0 + DAY + 3600:.3f}", "rtt_s": 0})
    assert offset is None and args == [] and not refused.exists()


def test_a_gps_agreement_this_boot_clears_an_earlier_refusal(monkeypatch, fresh_boot):
    # Review of f1a8dde: the clear in the first check was untested
    import json
    from tools import clock_lock
    refused = fresh_boot / "clock_refused.json"
    refused.write_text(json.dumps({"boot": "boot-0", "offset": DAY + 3600, "t": 2_000_000_000 - 3600}))
    monkeypatch.setattr(clock_lock, "boot_id", lambda: "boot-1")
    clock_lock.mark_gps_agreed()
    assert _big(DAY + 3600, monkeypatch)[0] is None
    assert not refused.exists()


def test_a_gps_agreement_during_the_check_stops_a_step_public_time_backs(monkeypatch, fresh_boot):
    # Review of 8ec7569: the public-time path had no test of a mark that appears during the check
    from tools import clock_lock
    monkeypatch.setattr(clock_lock, "boot_id", lambda: "boot-1")

    def public_agrees_while_gps_agrees():
        clock_lock.mark_gps_agreed()
        return DAY + 3600
    monkeypatch.setattr(transmit_ip, "_public_offset", public_agrees_while_gps_agrees)
    offset, args = _correct({"server_time": f"{2_000_000_000.0 + DAY + 3600:.3f}", "rtt_s": 0})
    assert offset is None and args == []


def test_the_alarms_move_by_the_step_made_not_the_offset_measured(monkeypatch, fresh_boot):
    # PR #424 review: the clock moved 0.5 s past the reply's offset, the alarms by the full day
    # The reply came at 2e9 by the clock; another step then moved the clock a day before ours
    monkeypatch.setattr(transmit_ip, "_public_offset", lambda: None)
    monkeypatch.setattr(transmit_ip.time, "time", lambda: 2_000_000_000.0 + DAY)
    monkeypatch.setattr(transmit_ip.time, "monotonic", lambda: 100.0)
    with patch("tools.transmit_ip.os.path.exists", side_effect=lambda p: p == transmit_ip.SET_CLOCK), \
         patch("tools.transmit_ip.subprocess.run", return_value=MagicMock(returncode=0)):
        transmit_ip.correct_clock({"server_time": f"{2_000_000_000.0 + DAY + 0.5:.3f}",
                                   "rtt_s": 0, "received_at": 2_000_000_000.0, "received_mono": 100.0})
    assert REARMED == []            # the clock was already within 0.5 s: no alarm moves a day


def test_a_gps_agreement_skips_the_public_time_check(monkeypatch, fresh_boot):
    # PR #424 review: the first check was masked by the later ones; it saves the 20 s query
    from tools import clock_lock
    monkeypatch.setattr(clock_lock, "boot_id", lambda: "boot-1")
    clock_lock.mark_gps_agreed()
    asked = []
    monkeypatch.setattr(transmit_ip, "_public_offset", lambda: asked.append(1))
    _correct({"server_time": f"{2_000_000_000.0 + DAY + 3600:.3f}", "rtt_s": 0})
    assert asked == []


def _source(fresh_boot, value):
    (fresh_boot / "time-source").write_text(value + "\n")


def test_a_lora_set_clock_overrules_a_server_time_over_24_h(monkeypatch, fresh_boot):
    # User 12-10 (PR #424 review): LoRa time is independent of our server; neither whole days
    # nor an earlier boot back the server against it, and nothing is saved
    import json
    _source(fresh_boot, "lora")
    assert _big(DAY + 0.5, monkeypatch)[0] is None
    refused = fresh_boot / "clock_refused.json"
    refused.write_text(json.dumps({"boot": "boot-0", "offset": DAY + 3600, "t": 2_000_000_000 - 3600}))
    assert _big(DAY + 3600, monkeypatch, boot="boot-2")[0] is None
    assert not refused.exists()


def test_a_lora_set_clock_still_takes_the_servers_time_under_24_h(monkeypatch, fresh_boot):
    _source(fresh_boot, "lora")
    assert _big(5 * 3600, monkeypatch)[0] == pytest.approx(5 * 3600)


def test_a_gps_agreement_overrules_a_server_time_over_a_minute_off(monkeypatch, fresh_boot):
    # User 12-10 (PR #424 review): not only over 24 h; within a minute the server's time wins
    from tools import clock_lock
    monkeypatch.setattr(clock_lock, "boot_id", lambda: "boot-1")
    clock_lock.mark_gps_agreed()
    assert _big(5 * 3600, monkeypatch)[0] is None
    (fresh_boot / "clock-checked").unlink()               # a second check in the same boot
    assert _big(30, monkeypatch)[0] == pytest.approx(30)


def test_an_offset_gps_overruled_is_overruled_at_later_boots_for_3_days(monkeypatch, fresh_boot):
    # User 12-10 (PR #424 review): else a server wrong by whole days flips the clock every boot
    from tools import clock_lock
    monkeypatch.setattr(clock_lock, "boot_id", lambda: "boot-1")
    clock_lock.mark_gps_agreed()
    assert _big(2 * DAY + 0.5, monkeypatch)[0] is None             # saved as overruled
    monkeypatch.setattr(clock_lock, "boot_id", lambda: "boot-2")
    assert _big(2 * DAY + 20, monkeypatch, boot="boot-2")[0] is None
    assert _big(3 * DAY + 0.5, monkeypatch, boot="boot-3")[0] == pytest.approx(3 * DAY + 0.5)
    later = 2_000_000_000.0 + 3 * DAY + 60
    assert _big(2 * DAY + 0.5, monkeypatch, boot="boot-4", now=later)[0] == pytest.approx(2 * DAY + 0.5)


def test_a_retried_whole_second_step_moves_the_alarms_by_the_step_it_made(monkeypatch, fresh_boot):
    # Review of 6e437f9: the retry branch's step had no test
    now = [2_000_000_000.0]
    monkeypatch.setattr(transmit_ip.time, "time", lambda: now[0])
    monkeypatch.setattr(transmit_ip.time, "monotonic", lambda: 100.0)
    calls = []

    def run(cmd, **k):
        calls.append(cmd)
        if len(calls) == 1:
            now[0] += 3600            # something stepped the clock an hour while the first ran
            return MagicMock(returncode=2, stderr="", stdout="")
        return MagicMock(returncode=0, stderr="", stdout="")
    with patch("tools.transmit_ip.os.path.exists", side_effect=lambda p: p == transmit_ip.SET_CLOCK), \
         patch("tools.transmit_ip.subprocess.run", side_effect=run):
        transmit_ip.correct_clock({"server_time": f"{2_000_000_000.0 + 2 * 3600 + 0.4:.3f}",
                                   "rtt_s": 0, "received_at": 2_000_000_000.0, "received_mono": 100.0})
    assert calls[1][-1] == str(2_000_000_000 + 2 * 3600)
    assert REARMED == [pytest.approx(3600, abs=0.01)]


def test_public_time_that_agrees_wins_over_a_remembered_veto(monkeypatch, fresh_boot):
    # Review of df7f5a9: the RTC may really lose the vetoed amount later; public time settles it
    from tools import clock_lock
    monkeypatch.setattr(clock_lock.time, "time", lambda: 2_000_000_000.0)
    clock_lock.save_veto(2 * DAY)
    offset, args = _big(2 * DAY + 5, monkeypatch, public=2 * DAY + 5)
    assert offset == pytest.approx(2 * DAY + 5) and args
    assert not clock_lock.vetoed(2 * DAY)


def test_a_gps_step_during_the_public_check_is_not_remembered_as_a_veto(monkeypatch, fresh_boot):
    # Review of df7f5a9: the offset was measured on the clock before GPS's step; saving it would
    # veto the clock's real error
    from tools import clock_lock
    monkeypatch.setattr(clock_lock, "boot_id", lambda: "boot-1")

    def gps_steps_meanwhile():
        (fresh_boot / "time-source").write_text("gps\n")
        clock_lock.mark_gps_agreed()
        return None
    monkeypatch.setattr(transmit_ip, "_public_offset", gps_steps_meanwhile)
    offset, args = _correct({"server_time": f"{2_000_000_000.0 + DAY + 3600:.3f}", "rtt_s": 0})
    assert offset is None and args == []
    monkeypatch.setattr(clock_lock.time, "time", lambda: 2_000_000_000.0)
    assert not clock_lock.vetoed(DAY + 3600)
    assert not (fresh_boot / "clock_refused.json").exists()


def test_a_veto_or_lora_refusal_asks_for_a_gps_fix(monkeypatch, fresh_boot):
    # Review of df7f5a9: these refusals asked for nothing
    from tools import clock_lock
    asked = []
    monkeypatch.setattr(transmit_ip, "_request_gps_fix", lambda: asked.append(1))
    monkeypatch.setattr(clock_lock.time, "time", lambda: 2_000_000_000.0)
    clock_lock.save_veto(5 * 3600)
    assert _big(5 * 3600, monkeypatch)[0] is None and asked == [1]
    _source(fresh_boot, "lora")
    assert _big(DAY + 0.5, monkeypatch, boot="boot-2")[0] is None and asked == [1, 1]


def test_a_server_step_is_remembered_for_gps(monkeypatch, fresh_boot):
    from tools import clock_lock
    assert _big(5 * 3600, monkeypatch)[0] == pytest.approx(5 * 3600)
    monkeypatch.setattr(clock_lock.time, "time", lambda: 2_000_000_000.0)   # GPS stepped it back
    assert clock_lock.undone_server_step(-5 * 3600) == pytest.approx(5 * 3600)


def test_a_gps_step_between_the_source_and_mark_reads_saves_no_veto(monkeypatch, fresh_boot):
    # Review of clock-overrule: GPS writes the source, then the mark; read in the other order,
    # a source read just before the step and a mark just after saved the clock's own error
    from tools import clock_lock
    stepped = []

    def agreed():
        stepped.append(1)            # GPS steps and marks just as the mark is read
        return True
    monkeypatch.setattr(clock_lock, "gps_agreed_this_boot", agreed)
    monkeypatch.setattr(transmit_ip, "_time_source", lambda: "gps" if stepped else "")
    monkeypatch.setattr(clock_lock.time, "time", lambda: 2_000_000_000.0)
    assert transmit_ip._server_overruled(DAY + 3600, True, check_veto=False)
    assert not clock_lock.vetoed(DAY + 3600)


def test_a_server_step_of_a_minute_or_less_is_not_saved(monkeypatch, fresh_boot):
    from tools import clock_lock
    assert _big(30, monkeypatch)[0] == pytest.approx(30)
    from pathlib import Path
    assert not Path(clock_lock.SERVER_STEP).exists()
