"""runrtm.py powers off when the graph can't be loaded, unless the unit is held.

Before, the error escaped run_application_rtm: systemd restarted ticktalk, which
failed the same way until the Witty Pi cut power at the end of the slot, every
wake. Now it shuts down (the next wake is armed on the way down by
wittypi-next-wake.service), and stays up only while held for bench work, in a
remote debug session or in the installer's grace, or while the Witty Pi daemon
has not reported ready (halting before its SYS_UP leaves the power on).
"""
import json
import os
import sys
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import runrtm  # noqa: E402
from tools import max_awake  # noqa: E402

NOW = 1_800_000_000.0
REAL_READY = runrtm._wittypi_daemon_ready    # the node fixture stubs it


def ts_(text):
    from datetime import datetime
    return datetime.strptime(text, "%Y-%m-%d %H:%M:%S").timestamp()
CMDS = (["doas", "/usr/sbin/shutdown", "-h", "now"], ["sudo", "-n", "/usr/sbin/shutdown", "-h", "now"])


@pytest.fixture
def node(tmp_path, monkeypatch):
    cfg = tmp_path / "runtime_config.json"
    cfg.write_text(json.dumps({"hold_awake": False}))
    monkeypatch.setattr(max_awake, "RUNTIME_CONFIG", str(cfg))
    monkeypatch.setattr(max_awake, "HOLD_FLAG", str(tmp_path / "hold-awake"))
    monkeypatch.setattr(max_awake, "SESSION_STATE", str(tmp_path / "remote_debug.json"))
    monkeypatch.setattr(max_awake, "GRACE_STATE", str(tmp_path / "grace.json"))
    calls = MagicMock(return_value=0)
    monkeypatch.setattr(runrtm.subprocess, "call", calls)
    # run_application_rtm's boot steps before the load touch real state: stub them
    from tools import config_io, wake_gate
    monkeypatch.setattr(config_io, "reset_iteration_count_once_per_boot", lambda path: None)
    monkeypatch.setattr(wake_gate, "reset", lambda *a, **k: None)
    ready = MagicMock(return_value=True)    # the Witty Pi daemon has sent SYS_UP
    monkeypatch.setattr(runrtm, "_wittypi_daemon_ready", ready)
    return {"dir": tmp_path, "cfg": cfg, "calls": calls, "ready": ready}


def test_a_field_unit_powers_off(node):
    assert runrtm.shutdown_after_graph_load_failure(RuntimeError("checksum"), now=NOW) is True
    assert node["calls"].call_args_list[0].args[0] == list(CMDS[0])


def test_the_sudo_fallback_is_tried_when_doas_fails(node):
    node["calls"].side_effect = [1, 0]
    assert runrtm.shutdown_after_graph_load_failure(RuntimeError("checksum"), now=NOW) is True
    assert [c.args[0] for c in node["calls"].call_args_list] == [list(c) for c in CMDS]


def test_no_working_shutdown_command_reports_failure(node):
    node["calls"].return_value = 1
    assert runrtm.shutdown_after_graph_load_failure(RuntimeError("checksum"), now=NOW) is False


def test_hold_awake_keeps_it_up(node):
    node["cfg"].write_text(json.dumps({"hold_awake": True}))
    assert runrtm.shutdown_after_graph_load_failure(RuntimeError("x"), now=NOW) is False
    node["calls"].assert_not_called()


def test_the_old_hold_flag_keeps_it_up(node):
    (node["dir"] / "hold-awake").write_text("")
    assert runrtm.shutdown_after_graph_load_failure(RuntimeError("x"), now=NOW) is False
    node["calls"].assert_not_called()


def test_a_remote_debug_session_keeps_it_up(node, monkeypatch):
    monkeypatch.setattr(max_awake.remote_debug, "session_in_force", lambda state: True)
    assert runrtm.shutdown_after_graph_load_failure(RuntimeError("x"), now=NOW) is False
    node["calls"].assert_not_called()


def test_the_installers_grace_keeps_it_up(node, monkeypatch):
    monkeypatch.setattr(max_awake, "grace_left_min", lambda state, now: 25.0)
    assert runrtm.shutdown_after_graph_load_failure(RuntimeError("x"), now=NOW) is False
    node["calls"].assert_not_called()


def test_a_damaged_graph_file_powers_off_instead_of_raising(node, tmp_path, monkeypatch):
    # The whole path: a pickle whose checksum doesn't match
    bad = tmp_path / "ticktalk_main.pickle"
    bad.write_bytes(b"not a graph")
    (tmp_path / "ticktalk_main.pickle.sha256").write_text("0" * 64 + "\n")
    rtm = MagicMock()
    monkeypatch.setattr(runrtm.RuntimeManager, "TTRuntimeManagerPhysical", lambda *a, **k: rtm)
    monkeypatch.setattr(runrtm, "send_input_tokens", MagicMock())
    runrtm.run_application_rtm("n", str(bad), "127.0.0.1", 0, None, "log", MagicMock(), 0, 0)
    assert node["calls"].called
    rtm.send_to_runtime.assert_not_called()      # nothing was instantiated


def test_a_damaged_graph_file_still_raises_when_held(node, tmp_path, monkeypatch):
    node["cfg"].write_text(json.dumps({"hold_awake": True}))
    bad = tmp_path / "ticktalk_main.pickle"
    bad.write_bytes(b"not a graph")
    (tmp_path / "ticktalk_main.pickle.sha256").write_text("0" * 64 + "\n")
    monkeypatch.setattr(runrtm.RuntimeManager, "TTRuntimeManagerPhysical", lambda *a, **k: MagicMock())
    with pytest.raises(RuntimeError):
        runrtm.run_application_rtm("n", str(bad), "127.0.0.1", 0, None, "log", MagicMock(), 0, 0)
    node["calls"].assert_not_called()


# --- the Witty Pi daemon must be ready (SYS_UP) before halting ---------------

def test_no_power_off_before_the_wittypi_daemon_is_ready(node):
    node["ready"].return_value = False
    assert runrtm.shutdown_after_graph_load_failure(RuntimeError("x"), now=NOW) is False
    node["calls"].assert_not_called()


def test_a_held_unit_does_not_wait_for_the_daemon(node):
    node["cfg"].write_text(json.dumps({"hold_awake": True}))
    runrtm.shutdown_after_graph_load_failure(RuntimeError("x"), now=NOW)
    node["ready"].assert_not_called()


READY_LOG = ("[2026-12-06 08:00:05] Pending for incoming shutdown command...\n"
             "[2026-12-06 08:00:06] Schedule next shutdown at: 2026-12-06 08:15:00\n"
             "[2026-12-06 08:00:06] Schedule next startup at:  2026-12-06 09:00:00\n")


@pytest.fixture
def wittypi(tmp_path, monkeypatch):
    from tools import recovery_boot as rb
    log = tmp_path / "wittyPi.log"
    earlier = "[2026-12-05 16:15:00] Pending for incoming shutdown command...\n"
    log.write_text(earlier)
    mark = tmp_path / "offset"
    mark.write_text(str(len(earlier)))
    monkeypatch.setattr(rb, "WITTYPI_DIR", str(tmp_path))
    monkeypatch.setattr(rb.ws, "BOOT_OFFSET_FILE", str(mark))
    monkeypatch.setattr(rb.ws.boot_offset, "__defaults__", (str(mark),))
    return {"log": log, "mark": mark}


def test_daemon_ready_after_this_boots_sys_up_and_alarms(wittypi):
    with open(wittypi["log"], "a") as f:
        f.write(READY_LOG)
    assert runrtm._wittypi_daemon_ready(timeout_s=0) is True


def test_daemon_not_ready_when_only_an_earlier_boot_logged_it(wittypi):
    assert runrtm._wittypi_daemon_ready(timeout_s=0) is False


def test_daemon_ready_on_a_unit_with_no_schedule_wpi(wittypi):
    with open(wittypi["log"], "a") as f:
        f.write("[2026-12-06 08:00:05] Pending for incoming shutdown command...\n"
                "[2026-12-06 08:00:06] File \"schedule.wpi\" not found, skip running schedule script.\n")
    assert runrtm._wittypi_daemon_ready(timeout_s=0) is True


def test_without_the_boot_mark_this_boots_lines_are_told_by_the_rtc(wittypi, monkeypatch):
    from tools import recovery_boot as rb
    wittypi["mark"].unlink()
    monkeypatch.setattr(rb, "boot_time_from_rtc", lambda: ts_("2026-12-06 07:59:50"))
    assert runrtm._wittypi_daemon_ready(timeout_s=0) is False      # only an earlier boot's lines
    with open(wittypi["log"], "a") as f:
        f.write(READY_LOG)
    assert runrtm._wittypi_daemon_ready(timeout_s=0) is True


def test_without_the_boot_mark_a_stale_system_clock_is_not_trusted(wittypi, monkeypatch):
    # GLM review: the system clock can be stale (the last save) until the daemon sets it,
    # which would let an earlier boot's lines count. The RTC's boot time is used instead.
    from tools import recovery_boot as rb
    wittypi["mark"].unlink()
    with open(wittypi["log"], "a") as f:
        f.write(READY_LOG)                                            # stamped 08:00 today
    monkeypatch.setattr(rb.ws, "boot_time", lambda: ts_("2026-12-06 07:00:00"))   # stale
    monkeypatch.setattr(rb, "boot_time_from_rtc", lambda: ts_("2026-12-06 09:00:00"))  # real
    assert runrtm._wittypi_daemon_ready(timeout_s=0) is False


def test_without_the_boot_mark_the_sys_up_line_is_required(wittypi, monkeypatch):
    from tools import recovery_boot as rb
    wittypi["mark"].unlink()
    monkeypatch.setattr(rb, "boot_time_from_rtc", lambda: ts_("2026-12-06 07:59:50"))
    with open(wittypi["log"], "a") as f:
        f.write("[2026-12-06 08:00:06] Schedule next startup at:  2026-12-06 09:00:00\n")
    assert runrtm._wittypi_daemon_ready(timeout_s=0) is False


def test_without_the_boot_mark_or_the_rtc_it_is_not_ready(wittypi, monkeypatch):
    from tools import recovery_boot as rb
    wittypi["mark"].unlink()
    with open(wittypi["log"], "a") as f:
        f.write(READY_LOG)

    def no_rtc():
        raise OSError("i2c")
    monkeypatch.setattr(rb, "boot_time_from_rtc", no_rtc)
    assert runrtm._wittypi_daemon_ready(timeout_s=0) is False


def test_an_unreadable_wittypi_state_is_not_ready(wittypi, monkeypatch):
    from tools import recovery_boot as rb

    def boom(*a, **k):
        raise RuntimeError("log unreadable")
    monkeypatch.setattr(rb, "wait_until_daemon_ready", boom)
    assert runrtm._wittypi_daemon_ready(timeout_s=0) is False


def test_the_shutdown_consults_the_real_daemon_check(node, wittypi, monkeypatch):
    from tools import recovery_boot as rb
    monkeypatch.setattr(runrtm, "_wittypi_daemon_ready", REAL_READY)    # undo the node fixture's stub
    monkeypatch.setattr(rb.ws, "TIMEOUT_S", 0)
    assert runrtm.shutdown_after_graph_load_failure(RuntimeError("x"), now=NOW) is False
    node["calls"].assert_not_called()                 # only an earlier boot's SYS_UP: stays up
    with open(wittypi["log"], "a") as f:
        f.write(READY_LOG)
    assert runrtm.shutdown_after_graph_load_failure(RuntimeError("x"), now=NOW) is True
    assert node["calls"].called
