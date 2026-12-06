"""Turning emergency mode off replaces the backstop's alarms (tools/wittypi_control.py)."""
from unittest.mock import MagicMock, patch

from tools import wittypi_control as wc
from tools.transmit_ip import apply_downlink_command, parse_downlink_frame


def test_with_a_schedule_the_schedule_is_rearmed(monkeypatch):
    monkeypatch.setattr(wc, "installed_schedule_exists", lambda: True)
    monkeypatch.setattr(wc, "rearm_schedule", lambda: "2026-10-23 08:00:00")
    assert wc.end_emergency_backstop() == "schedule re-armed, next startup 2026-10-23 08:00:00"


def test_without_a_schedule_the_fallback_schedule_is_installed_and_armed(monkeypatch):
    wp = MagicMock()
    monkeypatch.setattr(wc, "witty_pi_4", wp)
    monkeypatch.setattr(wc, "installed_schedule_exists", lambda: False)
    monkeypatch.setattr(wc, "install_fallback_schedule", lambda: "/home/pi/wittypi/schedule.wpi.deployed")
    monkeypatch.setattr(wc, "rearm_schedule", lambda: "2026-10-23 08:00:00")
    out = wc.end_emergency_backstop()
    assert out == ("fallback schedule /home/pi/wittypi/schedule.wpi.deployed installed, "
                   "next startup 2026-10-23 08:00:00")
    wp.clear_startup_time.assert_not_called()


def test_without_any_schedule_the_startup_alarm_is_kept(monkeypatch):
    # Never clear the only wake: the backstop's startup stays armed
    wp = MagicMock()
    monkeypatch.setattr(wc, "witty_pi_4", wp)
    monkeypatch.setattr(wc, "_require_wittypi", lambda: None)
    monkeypatch.setattr(wc, "installed_schedule_exists", lambda: False)
    monkeypatch.setattr(wc, "install_fallback_schedule", lambda: None)
    assert wc.end_emergency_backstop().startswith("shutdown alarm cleared")
    wp.clear_shutdown_time.assert_called_once()
    wp.clear_startup_time.assert_not_called()


def test_a_failure_never_raises(monkeypatch):
    monkeypatch.setattr(wc, "installed_schedule_exists", MagicMock(side_effect=OSError("i2c")))
    assert wc.end_emergency_backstop().startswith("backstop not replaced")


def test_99_99_ends_the_backstop():
    with patch("tools.wittypi_control.end_emergency_backstop", return_value="done") as end:
        out = apply_downlink_command({"parts": parse_downlink_frame(bytes.fromhex("9999"))},
                                     set_param_fn=lambda k, v: None)
    end.assert_called_once()
    assert out["applied"] == ["emergency_mode=False"]


# ── emergency off in lora_daemon (NoNewPrivileges: no sudo) ──────────────────

SCHEDULE = """BEGIN 2026-01-01 08:00:00
END   2035-07-31 23:59:59
ON    M15
OFF   H23 M45
"""


def test_no_new_privileges_is_read_from_proc_status(tmp_path):
    status = tmp_path / "status"
    status.write_text("Name:\tpython\nNoNewPrivs:\t1\nSeccomp:\t2\n")
    assert wc.no_new_privileges(str(status)) is True
    status.write_text("Name:\tpython\nNoNewPrivs:\t0\n")
    assert wc.no_new_privileges(str(status)) is False
    assert wc.no_new_privileges(str(tmp_path / "missing")) is False


def test_rearm_under_no_new_privileges_does_not_use_sudo(monkeypatch):
    wp = MagicMock()
    monkeypatch.setattr(wc, "witty_pi_4", wp)
    monkeypatch.setattr(wc, "no_new_privileges", lambda: True)
    monkeypatch.setattr(wc, "rearm_schedule_unprivileged", lambda: "2026-10-23 08:00:00")
    assert wc.rearm_schedule() == "2026-10-23 08:00:00"
    wp.apply_schedule.assert_not_called()
    monkeypatch.setattr(wc, "no_new_privileges", lambda: False)
    wp.apply_schedule.return_value = "2026-10-23 08:00:00"
    assert wc.rearm_schedule() == "2026-10-23 08:00:00"
    wp.apply_schedule.assert_called_once()


def test_unprivileged_rearm_arms_the_next_slot_and_clears_the_backstop():
    from datetime import datetime
    now = datetime(2026, 11, 28, 22, 5).timestamp()
    set_startup, clear_shutdown = MagicMock(return_value=True), MagicMock()
    out = wc.rearm_schedule_unprivileged(now=now, schedule_text=SCHEDULE,
                                         set_startup=set_startup, clear_shutdown=clear_shutdown)
    assert out == "2026-11-29 08:00:00"
    set_startup.assert_called_once_with(datetime(2026, 11, 29, 8, 0).timestamp())
    clear_shutdown.assert_called_once()


def test_unprivileged_rearm_failures_report_a_dash():
    clear = MagicMock()
    assert wc.rearm_schedule_unprivileged(now=0, schedule_text="garbage",
                                          set_startup=MagicMock(), clear_shutdown=clear) == "-"
    assert wc.rearm_schedule_unprivileged(now=1.8e9, schedule_text=SCHEDULE,
                                          set_startup=MagicMock(return_value=False),
                                          clear_shutdown=clear) == "-"
    clear.assert_not_called()      # the backstop stays if the startup couldn't be armed
