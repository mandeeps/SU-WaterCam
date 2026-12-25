"""Remote debug session (tools/remote_debug.py, docs/REMOTE_DEBUG_SESSION.md)."""
import json
import os
import sys
import time
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from tools import remote_debug as rd  # noqa: E402
REAL_CELLULAR_UP = rd.cellular_up      # the node fixture stubs it


@pytest.fixture
def node(tmp_path, monkeypatch):
    """remote_debug with its files in tmp_path and every system call recorded."""
    monkeypatch.setattr(rd, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(rd, "REPO", str(tmp_path))     # runtime_config.json here, if a test writes one
    monkeypatch.setattr(rd, "STATE_FILE", str(tmp_path / "remote_debug.json"))
    monkeypatch.setattr(rd, "REQUEST_FILE", str(tmp_path / "remote_debug_request.json"))
    monkeypatch.setattr(rd, "LOCK_FILE", str(tmp_path / "remote_debug.lock"))
    monkeypatch.setattr(rd, "DEFERRED_FILE", str(tmp_path / "remote_debug_deferred.json"))
    monkeypatch.setattr(rd, "MTU_POINTER", str(tmp_path / "run" / "field-setup-mtu" / "current"))
    sim = MagicMock()
    sim.cell_active, sim.cell_managed, sim.boot = False, True, "boot-A"

    def cellular_state(conn):
        return sim.cell_active, sim.cell_managed

    def cellular_up(conn):
        sim.up(conn)
        sim.cell_active = True
        return True

    def cellular_down(conn):
        sim.down(conn)
        sim.cell_active = False

    monkeypatch.setattr(rd, "cellular_state", cellular_state)
    monkeypatch.setattr(rd, "cellular_up", cellular_up)
    monkeypatch.setattr(rd, "cellular_down", cellular_down)
    monkeypatch.setattr(rd, "wait_for_tailscale", lambda *a: sim.tailscale())
    sim.wifi.return_value = False          # no known network: cellular, as before
    monkeypatch.setattr(rd, "wifi_up", lambda *a: sim.wifi())
    monkeypatch.setattr(rd, "suspend_shutdown_alarm", lambda: (sim.suspend(), True)[1])
    monkeypatch.setattr(rd, "rearm_schedule", lambda: sim.rearm())
    monkeypatch.setattr(rd, "_systemctl", lambda action, unit="ticktalk.service": sim.systemctl(action))
    monkeypatch.setattr(rd, "send_status", lambda state, handler=None: sim.status(dict(state or {})))
    monkeypatch.setattr(rd, "_boot_id", lambda: sim.boot)
    monkeypatch.setattr(rd, "_cellular_connection", lambda: "Quectel")
    monkeypatch.setattr(rd, "_run", lambda cmd, timeout=30: (sim.run(cmd), (0, ""))[1])
    sim.uptime = 1000.0                     # seconds since boot; tests move it
    monkeypatch.setattr(rd, "_uptime", lambda: sim.uptime)
    monkeypatch.setattr(rd, "_schedule_text", lambda: None)   # no schedule.wpi, as on a bench unit
    # the daemon armed a shutdown alarm for the end of this ON slot, as at a scheduled wake
    monkeypatch.setattr(rd, "_wittypi", lambda func, timeout=20: (0, "10 12:10:00"))
    sim.tailscale.return_value = True
    return sim


def _state(node_tmp=None):
    return rd.load_state()


def test_minutes_from_code():
    assert rd.minutes_from_code("00") == 0
    assert rd.minutes_from_code("06") == 60
    assert rd.minutes_from_code("0c") == 120          # hex, not decimal
    assert rd.minutes_from_code("18") == 240
    assert rd.minutes_from_code("ff") == 240          # capped at 4 h
    assert rd.minutes_from_code("1") == 10


def test_start_holds_the_node_up(node):
    st = rd.start(30, source="lora")
    node.suspend.assert_called_once()
    node.systemctl.assert_called_once_with("stop")
    node.up.assert_called_once_with("Quectel")
    assert st["cellular"] and st["tailscale"] and st["active"]
    assert 29 * 60 < st["until"] - time.time() <= 30 * 60
    assert _state()["cellular_was_up"] is False
    assert node.status.call_args.args[0]["active"]


def test_start_leaves_an_up_connection_alone(node):
    node.cell_active = True
    rd.start(30)
    node.up.assert_not_called()


def test_extend_keeps_original_cellular_record(node):
    rd.start(30)
    first = _state()
    rd.start(120)
    st = _state()
    assert st["started"] == first["started"] and st["cellular_was_up"] is False
    assert st["until"] - time.time() > 110 * 60


def test_stop_restores_normal_operation(node):
    rd.start(30)
    assert rd.stop()
    node.down.assert_called_once_with("Quectel")
    node.rearm.assert_called_once()
    assert node.systemctl.call_args_list[-1].args == ("start",)
    assert _state() is None
    assert node.status.call_args.args[0] == {"active": False}


def test_stop_keeps_cellular_that_was_already_up(node):
    node.cell_active = True
    rd.start(30)
    rd.stop()
    node.down.assert_not_called()


def test_stop_keeps_cellular_when_it_autoconnects(node):
    node.cell_managed = False
    rd.start(30)
    rd.stop()
    node.down.assert_not_called()


def test_stop_with_shutdown_powers_off_instead(node):
    rd.start(30)
    rd.stop(shutdown=True)
    assert node.systemctl.call_args_list[-1].args == ("stop",)    # ticktalk not restarted
    assert node.run.call_args.args[0][-3:] == ["/usr/sbin/shutdown", "-h", "now"]


def test_stop_leaves_a_bench_unit_up(node, monkeypatch):
    monkeypatch.setattr(rd, "ticktalk_enabled", lambda: False)    # ticktalk.service disabled
    rd.start(30)
    assert rd.stop()
    assert node.systemctl.call_args_list[-1].args == ("stop",)    # not started again
    node.rearm.assert_called_once()
    assert _state() is None


def test_stop_without_session_is_harmless(node):
    assert rd.stop() is False
    node.rearm.assert_not_called()


def test_tick_expires_a_session(node):
    rd.start(30)
    node.uptime += 30 * 60 + 1                    # the end is counted by uptime
    rd.tick()
    node.rearm.assert_called_once()
    assert _state() is None


def test_tick_leaves_a_running_session(node):
    rd.start(30)
    rd.tick()
    node.rearm.assert_not_called()
    assert node.systemctl.call_count == 1


def test_tick_resumes_after_a_reboot_without_moving_the_end(node):
    rd.start(30)
    until = _state()["until"]
    node.boot = "boot-B"
    rd.tick()
    assert node.systemctl.call_args_list[-1].args == ("stop",)
    assert node.suspend.call_count == 2
    st = _state()
    assert st["until"] == until and st["boot_id"] == "boot-B"


def test_tick_applies_requests(node):
    rd.request(60, "ip")
    rd.tick()
    assert _state()["source"] == "ip"
    assert not os.path.exists(rd.REQUEST_FILE)
    rd.request(0, "ip")
    rd.tick()
    assert _state() is None


# --- a request while the cellular MTU check runs ----------------------------------------------

@pytest.fixture
def mtu_check(node, monkeypatch):
    """The MTU check's state as remote_debug sees it; `running` switches it."""
    flag = {"running": True}
    monkeypatch.setattr(rd, "mtu_check_running", lambda: flag["running"])
    return flag


def test_a_request_during_the_mtu_check_is_deferred_not_started(node, mtu_check):
    # The check's cleanup takes cellular down: a session started now would lose its link
    rd.request(60, "lora")
    rd.tick()
    assert _state() is None
    node.up.assert_not_called()
    node.systemctl.assert_not_called()
    assert json.load(open(rd.DEFERRED_FILE))["source"] == "lora"
    rd.tick()                                       # still running: still waiting
    assert _state() is None and os.path.exists(rd.DEFERRED_FILE)


def test_the_deferred_session_starts_once_the_check_is_over(node, mtu_check):
    rd.request(120, "ip", connection="auto")
    rd.tick()
    mtu_check["running"] = False
    rd.tick()
    st = _state()
    assert st["active"] and st["source"] == "ip" and st["mode"] == "auto"
    assert 119 * 60 < st["until"] - time.time() <= 120 * 60
    assert not os.path.exists(rd.DEFERRED_FILE)


def test_a_stop_cancels_a_deferred_request(node, mtu_check):
    rd.request(60, "lora")
    rd.tick()
    rd.request(0, "lora")
    rd.tick()
    mtu_check["running"] = False
    rd.tick()
    assert _state() is None and not os.path.exists(rd.DEFERRED_FILE)


def test_a_newer_request_replaces_the_deferred_one(node, mtu_check):
    rd.request(60, "lora")
    rd.tick()
    rd.request(30, "ip", connection="wifi")
    rd.tick()
    d = json.load(open(rd.DEFERRED_FILE))
    assert (d["minutes"], d["source"], d["connection"]) == (30, "ip", "wifi")


def _deferred(age_mono, age_wall, boot):
    rd._write_json(rd.DEFERRED_FILE, {"minutes": 60, "source": "lora", "connection": "cellular",
                                      "deferred_mono": time.monotonic() - age_mono if age_mono is not None else None,
                                      "deferred_at": time.time() - age_wall if age_wall is not None else "x",
                                      "boot_id": boot})


@pytest.mark.parametrize("age_mono, age_wall, same_boot", [
    (rd.DEFERRED_MAX_S + 60, 60, True),        # too old on the monotonic clock
    (-3600, 60, True),                          # garbled: deferred in the future
    (None, None, True),                         # no usable time at all
    (None, rd.DEFERRED_MAX_S + 60, False),      # another boot: the wall clock decides
])
def test_a_deferred_request_too_old_or_garbled_is_dropped(node, mtu_check, age_mono, age_wall, same_boot):
    _deferred(age_mono, age_wall, node.boot if same_boot else "boot-old")
    mtu_check["running"] = False
    rd.tick()
    assert _state() is None and not os.path.exists(rd.DEFERRED_FILE)
    node.up.assert_not_called()


@pytest.mark.parametrize("age_wall", [-300, rd.DEFERRED_MAX_S + 600])
def test_a_clock_step_doesnt_drop_a_deferred_request(node, mtu_check, age_wall):
    # LoRa or server time can step the clock either way while it waits; in the same boot
    # its age comes from the monotonic clock
    _deferred(120, age_wall, node.boot)
    mtu_check["running"] = False
    rd.tick()
    assert _state()["source"] == "lora" and not os.path.exists(rd.DEFERRED_FILE)


def test_start_itself_defers_during_the_check(node, mtu_check):
    # Decided under the lock the check also takes while it writes its pointer, so a start
    # can't slip in between the check's pointer and its own session check
    assert rd.start(30, source="cli") == {"deferred": True}
    assert _state() is None and json.load(open(rd.DEFERRED_FILE))["minutes"] == 30
    node.up.assert_not_called()


def test_a_stale_active_state_doesnt_skip_the_deferral(node, mtu_check):
    # "active" but long past its end (remote-debug.service failed): not a session in force
    rd._write_json(rd.STATE_FILE, {"active": True, "until": time.time() - 3600, "boot_id": node.boot})
    rd.request(60, "ip")
    rd.tick()
    assert os.path.exists(rd.DEFERRED_FILE)
    node.up.assert_not_called()


def test_a_running_session_is_extended_even_during_the_check(node, mtu_check):
    mtu_check["running"] = False
    rd.start(30, source="lora")
    mtu_check["running"] = True
    rd.request(120, "ip")
    rd.tick()
    assert 119 * 60 < _state()["until"] - time.time() <= 120 * 60
    assert not os.path.exists(rd.DEFERRED_FILE)


def test_a_session_running_out_doesnt_drop_a_deferred_start(node, mtu_check):
    # Deferred while a stale session was still marked on: its expiry mustn't lose it
    rd._write_json(rd.STATE_FILE, {"active": True, "until": time.time() - 3600, "boot_id": node.boot,
                                   "connection": "Quectel"})
    assert rd.start(60, source="lora") == {"deferred": True}
    rd.tick()                                       # the stale session is ended: time is up
    assert _state() is None and os.path.exists(rd.DEFERRED_FILE)
    mtu_check["running"] = False
    rd.tick()
    assert _state()["source"] == "lora"


def test_the_cli_start_is_deferred_too_and_stop_cancels_it(node, mtu_check, capsys):
    rd.main(["start", "--minutes", "30"])
    assert _state() is None and json.load(open(rd.DEFERRED_FILE))["source"] == "cli"
    assert "starts when it is over" in capsys.readouterr().out
    rd.main(["stop"])
    assert not os.path.exists(rd.DEFERRED_FILE)


def test_mtu_check_running_reads_the_pointer_and_the_units(node, monkeypatch):
    active = {}
    calls = []

    def run(cmd, timeout=30):
        calls.append(cmd)
        if cmd[-1] in active:
            return active[cmd[-1]]
        return 3, "inactive"
    monkeypatch.setattr(rd, "_run", run)
    assert rd.mtu_check_running() is False           # no pointer
    os.makedirs(os.path.dirname(rd.MTU_POINTER))
    with open(rd.MTU_POINTER, "w") as f:
        f.write("../../etc/passwd")
    assert rd.mtu_check_running() is False and calls == []      # not a unit name: never asked
    unit = "field-setup-mtu-101500-ab12"
    with open(rd.MTU_POINTER, "w") as f:
        f.write(unit + "\n")
    assert rd.mtu_check_running() is False           # a pointer left by an ended job
    for u, answer in ((f"{unit}.service", (0, "active")), (f"{unit}-restore.timer", (0, "waiting")),
                      (f"{unit}-restore.service", (0, "active"))):
        active.clear()
        active[u] = answer
        assert rd.mtu_check_running() is True, u     # the job, or a killed job's timer or restore
    active.clear()
    active[f"{unit}-restore.timer"] = (0, "elapsed")   # fired, its restore done: not running
    assert rd.mtu_check_running() is False
    active.clear()
    active[f"{unit}.service"] = (3, "deactivating")  # the job's cleanup after a stop or its time limit
    assert rd.mtu_check_running() is True
    active[f"{unit}.service"] = (None, "timed out")  # no answer: counted as running
    assert rd.mtu_check_running() is True
    active[f"{unit}.service"] = (3, "failed")
    assert rd.mtu_check_running() is False


def test_the_pointer_and_unit_names_match_the_mtu_check():
    from tools import cellular_mtu_check as m
    src = open(rd.__file__).read()
    assert f'MTU_POINTER = "{m.RUN_DIR}/current"' in src and m.POINTER == f"{m.RUN_DIR}/current"
    assert rd.MTU_UNIT_RE.pattern == m.UNIT_RE.pattern
    assert rd.DEFERRED_MAX_S > m.JOB_KILL_S + m.JOB_STOP_S
    assert rd.BUSY_STATES == m.BUSY_STATES


def test_the_deferred_file_isnt_watched_by_the_path_unit():
    # Watched, it would start remote-debug.service on every write and loop while the check runs
    path = open(os.path.join(os.path.dirname(rd.__file__), "..", "config", "remote-debug.path")).read()
    assert "remote_debug_deferred" not in path


def test_restore_never_rewrites_the_schedule():
    src = open(rd.__file__).read()
    assert "set_schedule" not in src and "generate_schedule" not in src
    assert "apply_emergency_schedule" not in src.replace("`apply_emergency_schedule(False)`", "")


# --- decoders route 18 98 -------------------------------------------------------------------

def test_ip_downlink_queues_a_request(node):
    from tools.transmit_ip import apply_downlink_command
    r = apply_downlink_command({"parts": [{"code": "18 98", "payload_hex": "0c"}]}, MagicMock())
    assert r["applied"] == ["remote_debug=120"]
    assert json.load(open(rd.REQUEST_FILE))["minutes"] == 120


@pytest.mark.parametrize("payload, value", [("09189806", "06"), ("0918980c", "0c"), ("09189800", "0")])
def test_lora_decode_routes_remote_debug(payload, value):
    from tools.lora_handler_concurrent import LoRaHandler
    h = LoRaHandler.__new__(LoRaHandler)
    h.update_config = MagicMock()
    h._start_remote_debug = MagicMock()
    h._reply_with_status = MagicMock()
    LoRaHandler.decode(h, payload)
    h._start_remote_debug.assert_called_once()
    assert rd.minutes_from_code(h._start_remote_debug.call_args.args[0]) == rd.minutes_from_code(value)


def test_start_answers_before_tailscale_and_resends_are_cheap(node):
    rd.start(30)
    first, final = [c.args[0] for c in node.status.call_args_list]
    assert first["active"] and not first["tailscale"]      # immediate: stop resending
    assert final["tailscale"]
    node.status.reset_mock()
    rd.start(30)                                            # an API resend
    assert node.status.call_count == 1
    assert node.systemctl.call_count == 1 and node.up.call_count == 1   # not re-established



def test_wifi_first_skips_cellular(node):
    node.wifi.return_value = True
    rd.start(60, connection="auto")
    st = rd.load_state()
    assert st["wifi"] is True and st["tailscale"] is True
    node.up.assert_not_called()


def test_wifi_only_never_uses_cellular(node):
    rd.start(60, connection="wifi")
    st = rd.load_state()
    assert st["mode"] == "wifi" and st["wifi"] is False and st["tailscale"] is False
    node.up.assert_not_called()


def test_wifi_only_request_reaches_start(node):
    rd.request(30, "ip", connection="wifi")
    rd.tick()
    assert rd.load_state()["mode"] == "wifi"


def test_status_reports_wifi(node):
    node.wifi.return_value = True
    rd.start(60, connection="auto")
    assert node.status.call_args[0][0].get("wifi") is True



def test_cellular_session_never_tries_wifi(node):
    node.wifi.return_value = True
    rd.start(60)                                   # 18 98: cellular directly
    st = rd.load_state()
    assert st["mode"] == "cellular" and st["wifi"] is False
    node.wifi.assert_not_called()
    node.up.assert_called_once()


def test_codes_map_to_connections():
    assert rd.CODE_CONNECTION == {"18 98": "cellular", "18 99": "wifi", "18 9A": "auto"}


def test_a_new_code_changes_an_offline_session(node):
    rd.start(60, connection="wifi")                # 18 99, no network in range
    node.tailscale.return_value = False
    rd.start(60, connection="auto")                # then 18 9A
    st = rd.load_state()
    assert st["mode"] == "auto"
    node.up.assert_called_once()                   # fell back to cellular


def test_a_new_code_leaves_a_connected_session(node):
    node.wifi.return_value = True
    rd.start(60, connection="wifi")
    rd.start(60, connection="cellular")            # already up over WiFi: just extends
    assert rd.load_state()["mode"] == "wifi"
    node.up.assert_not_called()


@pytest.fixture
def wifi(monkeypatch):
    """wifi_up's NetworkManager calls, with wlan0 joining on the `joins_on`-th connect."""
    sim = MagicMock(connects=0, joins_on=1, radio=[], unavailable=0)
    monkeypatch.setattr("tools.wifi_policy.radio", lambda on: sim.radio.append(on) or True)
    monkeypatch.setattr(rd.time, "sleep", lambda s: None)

    def run(cmd, timeout=30):
        if cmd[-2:] == ["connect", "wlan0"]:
            sim.connects += 1
            return (0, "") if sim.connects >= sim.joins_on else (4, "")
        if "DEVICE,STATE" in cmd:
            if sim.unavailable:
                sim.unavailable -= 1
                return 0, "wlan0:unavailable"
            return 0, "wlan0:connected" if sim.connects >= sim.joins_on else "wlan0:disconnected"
        return 0, ""
    monkeypatch.setattr(rd, "_run", run)
    return sim


def test_wifi_up_asks_networkmanager_to_connect(wifi):
    assert rd.wifi_up(deadline_s=30)
    assert wifi.connects == 1 and wifi.radio == [True]


def test_wifi_up_waits_for_wlan0_before_connecting(wifi):
    wifi.unavailable = 2                           # just after radio-on
    assert rd.wifi_up(deadline_s=30)
    assert wifi.connects == 1 and wifi.radio == [True]   # no wasted radio cycle


def test_wifi_up_retries_a_first_failure_without_cycling(wifi):
    wifi.joins_on = 2                              # scan not done on the first try
    assert rd.wifi_up(deadline_s=30)
    assert wifi.radio == [True]


def test_wifi_up_cycles_the_radio_once_after_repeated_failures(wifi):
    wifi.joins_on = 5
    assert rd.wifi_up(deadline_s=60)
    assert wifi.radio == [True, False, True]       # one cycle, not one per failure


def test_wifi_up_gives_up_at_the_deadline(wifi, monkeypatch):
    wifi.joins_on = 99
    clock = iter(range(0, 1000, 10))
    monkeypatch.setattr(rd.time, "monotonic", lambda: next(clock))
    assert not rd.wifi_up(deadline_s=60)


def _rewind_last_try(seconds=rd.RETRY_S):
    st = rd.load_state()
    st["last_try"] -= seconds
    rd._write_json(rd.STATE_FILE, st)


def test_tick_retries_an_unreachable_session(node):
    rd.start(60, connection="wifi")                # no network in range
    assert not rd.load_state()["tailscale"]
    node.status.reset_mock()
    rd.tick()                                      # too soon: no retry
    assert node.wifi.call_count == 1
    _rewind_last_try()
    node.wifi.return_value = True                  # the network answers now
    rd.tick()
    st = rd.load_state()
    assert st["tailscale"] and st["retries"] == 1
    assert node.status.call_args.args[0]["tailscale"]


@pytest.fixture
def witty_rtc(monkeypatch):
    """The Witty Pi RTC, 1 day behind the system clock; records armed alarms
    in order with the commands run."""
    from tools import recovery_boot as rb
    events = []
    rtc = time.time() - 86400
    monkeypatch.setattr(rb, "rtc_now", lambda: rtc)
    monkeypatch.setattr(rb, "arm_startup", lambda wake, clear_shutdown=True: events.append(("arm", wake)))
    from tools import safe_restart as sr
    monkeypatch.setattr(sr, "_daemon_ready", lambda timeout_s=0: True)
    return events, rtc


def test_tick_power_cycles_once_when_retries_keep_failing(node, witty_rtc):
    events, rtc = witty_rtc
    rd.start(60, connection="wifi")
    node.run.side_effect = lambda cmd: events.append(("run", tuple(cmd)))
    halts = lambda: [e for e in events if e[0] == "run" and "shutdown" in " ".join(e[1])]
    for _ in range(rd.REBOOT_AFTER):
        _rewind_last_try()
        rd.tick()
    assert not halts() and not [e for e in events if e[0] == "arm"]
    _rewind_last_try()
    rd.tick()
    assert rd.load_state()["rebooted"]
    # startup alarm first, on the RTC's clock, then a halt; never a reboot
    i = [e[0] for e in events].index("arm")
    assert events[i - 1] == ("run", ("doas", "/usr/bin/systemctl", "stop", "ticktalk.service"))
    assert events[i] == ("arm", rtc + 240)
    assert events[i + 1] == ("run", ("doas", "/usr/sbin/shutdown", "-h", "now"))
    assert not [e for e in events if e[0] == "run" and "-r" in e[1]]
    for _ in range(3):                             # still down: retries, no second restart
        _rewind_last_try()
        rd.tick()
    assert len(halts()) == 1


def test_restart_stays_up_when_the_alarm_cannot_be_armed(node, monkeypatch):
    from tools import recovery_boot as rb
    def fail(wake, clear_shutdown=True):
        raise RuntimeError("startup alarm read back as [0, 0, 0, 0]")
    monkeypatch.setattr(rb, "rtc_now", lambda: time.time())
    monkeypatch.setattr(rb, "arm_startup", fail)
    from tools import safe_restart as sr
    monkeypatch.setattr(sr, "_daemon_ready", lambda timeout_s=0: True)
    rd.start(60, connection="wifi")
    for _ in range(rd.REBOOT_AFTER + 1):
        _rewind_last_try()
        rd.tick()
    assert not rd.load_state()["rebooted"]         # still up: a later retry tries again
    assert not [c for c in node.run.call_args_list if "shutdown" in " ".join(c.args[0])]


def test_tick_leaves_a_connected_session_alone(node):
    node.wifi.return_value = True
    rd.start(60, connection="wifi")
    _rewind_last_try()
    node.status.reset_mock()
    rd.tick()
    assert node.wifi.call_count == 1 and not node.status.called


@pytest.mark.parametrize("keep_on, radio_calls", [(True, [True]), (False, [])])
def test_tick_turns_a_bench_units_radio_back_on(node, tmp_path, monkeypatch, keep_on, radio_calls):
    (tmp_path / "runtime_config.json").write_text(json.dumps({"wifi_when_lora_healthy": keep_on}))
    monkeypatch.setattr(rd, "REPO", str(tmp_path))
    calls = []
    monkeypatch.setattr("tools.wifi_policy.radio_is_on", lambda: False)
    monkeypatch.setattr("tools.wifi_policy.radio", lambda on: calls.append(on) or True)
    rd.tick()                                      # no session
    assert calls == radio_calls


def _emergency(tmp_path, on=True):
    (tmp_path / "runtime_config.json").write_text(json.dumps({"emergency_mode": on}))


def test_stop_in_emergency_mode_keeps_the_alarm_cleared(node, tmp_path):
    rd.start(30)
    _emergency(tmp_path)
    rd.stop()
    node.rearm.assert_not_called()
    assert node.systemctl.call_args_list[-1].args == ("start",)    # ticktalk carries on


def test_stop_with_shutdown_in_emergency_mode_starts_ticktalk_instead(node, tmp_path):
    rd.start(30)
    _emergency(tmp_path)
    rd.stop(shutdown=True)
    assert not [c for c in node.run.call_args_list if "/usr/sbin/shutdown" in c.args[0]]
    assert node.systemctl.call_args_list[-1].args == ("start",)


def test_start_records_ticktalk_and_alarm(node, monkeypatch):
    monkeypatch.setattr(rd, "ticktalk_active", lambda: False)
    st = rd.start(30)
    assert st["ticktalk_stopped"] is True and st["alarm_cleared"] is True


def test_start_reports_a_ticktalk_that_would_not_stop(node, monkeypatch):
    monkeypatch.setattr(rd, "ticktalk_active", lambda: True)
    assert rd.start(30)["ticktalk_stopped"] is False


def test_status_uplink_carries_ticktalk_and_alarm(monkeypatch):
    sent = []
    handler = MagicMock(current_size_limit=242, transmit=lambda hexed: sent.append(hexed) or True)
    state = {"active": True, "until": time.time() + 600, "tailscale": True,
             "ticktalk_stopped": True, "alarm_cleared": True}
    assert rd.send_status(state, handler)
    body = json.loads(bytes.fromhex(sent[0]))
    assert body["tt"] == 1 and body["wa"] == 1 and body["tn"] == 1


@pytest.mark.parametrize("value, code, minutes, connection",
                         [("06", "18 99", 60, "wifi"), ("18", "18 9A", 240, "auto"), ("00", "18 98", 0, "cellular")])
def test_lora_command_is_queued_for_the_service(node, monkeypatch, value, code, minutes, connection):
    from tools.lora_handler_concurrent import LoRaHandler
    started = MagicMock()
    monkeypatch.setattr(rd, "start", started)
    monkeypatch.setattr(rd, "stop", started)
    LoRaHandler._start_remote_debug(LoRaHandler.__new__(LoRaHandler), value, code)
    req = json.loads(open(rd.REQUEST_FILE).read())
    assert req["minutes"] == minutes and req["connection"] == connection and req["source"] == "lora"
    started.assert_not_called()                    # not in lora_daemon: it can't use doas


def test_service_units_start_a_request_at_once():
    cfg = os.path.join(os.path.dirname(__file__), "..", "config")
    path = open(os.path.join(cfg, "remote-debug.path")).read()
    assert "PathChanged=/home/pi/SU-WaterCam/data/remote_debug_request.json" in path
    assert "Unit=remote-debug.service" in path
    service = open(os.path.join(cfg, "remote-debug.service")).read()
    assert "NoNewPrivileges=yes" not in service         # it runs doas


# --- a Wi-Fi-only unit (ip_upload.cellular_connection "" or null; issue #393) -----------------

@pytest.mark.parametrize("ip_upload, expected", [
    ({"cellular_connection": "Quectel"}, "Quectel"),
    ({"cellular_connection": "Other"}, "Other"),
    ({}, "Quectel"),                                # missing: the default modem
    ({"cellular_connection": ""}, ""),
    ({"cellular_connection": None}, ""),            # null: Wi-Fi only, not None
    ({"cellular_connection": 5}, ""),
    ("not a dict", "Quectel"),
])
def test_cellular_connection_is_read_like_transmit_ip(tmp_path, monkeypatch, ip_upload, expected):
    monkeypatch.setattr(rd, "REPO", str(tmp_path))
    (tmp_path / "runtime_config.json").write_text(json.dumps({"ip_upload": ip_upload}))
    assert rd._cellular_connection() == expected


@pytest.mark.parametrize("conn", ["", None])
def test_no_cellular_connection_touches_neither_usb_nor_networkmanager(monkeypatch, conn):
    from tools import usb_power
    calls = []
    monkeypatch.setattr(rd, "_run", lambda cmd, timeout=30: (calls.append(cmd), (0, ""))[1])
    monkeypatch.setattr(usb_power, "acquire", lambda *a, **k: calls.append(("usb", a)) or True)
    monkeypatch.setattr(usb_power, "wait_for", lambda *a, **k: True)
    monkeypatch.setattr(usb_power, "release", lambda *a, **k: calls.append(("release", a)), raising=False)
    assert rd.cellular_state(conn) == (False, False)
    assert rd.cellular_up(conn) is False
    rd.cellular_down(conn)
    assert calls == []


@pytest.mark.parametrize("connection", ["cellular", "auto"])
def test_wifi_only_unit_uses_wifi_whatever_the_code(node, monkeypatch, connection):
    monkeypatch.setattr(rd, "_cellular_connection", lambda: "")
    node.wifi.return_value = True
    rd.start(60, connection=connection)
    st = rd.load_state()
    assert st["wifi"] is True and st["tailscale"] is True
    assert st["mode"] == "wifi"                     # status and uplinks don't claim cellular
    assert node.status.call_args[0][0]["mode"] == "wifi"
    node.up.assert_not_called()


@pytest.mark.parametrize("connection", ["cellular", "auto"])
def test_wifi_only_unit_without_wifi_does_not_wait_for_cellular(node, monkeypatch, connection):
    monkeypatch.setattr(rd, "_cellular_connection", lambda: "")
    rd.start(60, connection=connection)            # no known network answers
    st = rd.load_state()
    assert st["wifi"] is False and st["cellular"] is False and st["tailscale"] is False
    node.up.assert_not_called()
    node.tailscale.assert_not_called()              # no 5-minute wait for a modem that isn't there


def test_a_session_brings_cellular_up_past_the_data_cap(node, monkeypatch):
    # 18 98 is how a capped unit is reached: the data cap and the day's tries must not stop it
    from tools import cellular_health, usb_power
    monkeypatch.setattr(cellular_health, "policy",
                        lambda *a, **k: cellular_health.Policy(False, False, False, "cellular data cap reached"))
    monkeypatch.setattr(cellular_health, "_cap_reason", lambda: "cellular data cap reached")
    monkeypatch.setattr(usb_power, "acquire", lambda name, **k: False)
    monkeypatch.setattr(rd, "cellular_up", REAL_CELLULAR_UP)
    st = rd.start(30, source="lora")
    ups = [c.args[0] for c in node.run.call_args_list if c.args[0][:1] == ["nmcli"] and "up" in c.args[0]]
    assert ups and ups[0][-1] == "Quectel"
    assert st["cellular"] is True


REAL_CELLULAR_DOWN = rd.cellular_down


def test_session_and_upload_keep_separate_usb_holders(node, monkeypatch):
    """#380: the session's USB holder has its own name, so ending the session
    doesn't remove an upload's "cellular" holder (and USB stays on for it)."""
    from tools import usb_power
    monkeypatch.setattr(usb_power, "_switch", lambda a: True)
    monkeypatch.setattr(rd, "cellular_up", REAL_CELLULAR_UP)
    monkeypatch.setattr(rd, "cellular_down", REAL_CELLULAR_DOWN)
    monkeypatch.setattr(usb_power, "wait_for", lambda *a: True)
    usb_power.acquire("cellular")                  # an upload in this boot
    rd.start(30, source="lora")
    assert set(usb_power.holders()) == {"cellular", "remote-session"}
    rd.stop()
    assert usb_power.holders() == ["cellular"]


def test_stop_turns_usb_off_when_only_a_dead_holder_is_left(node, monkeypatch):
    """#380: ticktalk, stopped for the session, held USB when it was stopped."""
    import os
    from tools import usb_power
    switched = []
    monkeypatch.setattr(usb_power, "_switch", lambda a: switched.append(a) or True)
    monkeypatch.setattr("tools.cellular_usage.sample", lambda *a, **k: None)
    usb_power.acquire("audio")
    with open(os.path.join(usb_power.HOLDERS_DIR, "audio"), "w") as f:
        f.write("999999999")                       # ticktalk's pid, gone
    rd.start(30)
    switched.clear()
    rd.stop()
    assert switched == ["off"]


def test_session_usb_holder_lasts_until_the_session_ends(node, monkeypatch):
    """#380 review: the tick that starts the session exits at once, so the
    holder carries the session's end (plus slack), and an extension moves it."""
    from tools import usb_power
    monkeypatch.setattr(usb_power, "_switch", lambda a: True)
    monkeypatch.setattr(rd, "cellular_up", REAL_CELLULAR_UP)
    monkeypatch.setattr(usb_power, "wait_for", lambda *a: True)
    path = os.path.join(usb_power.HOLDERS_DIR, "remote-session")
    st = rd.start(30, source="lora")
    with open(path) as f:
        assert f.read() == f"until {st['until'] + rd.UNTIL_SLACK_S:.0f}"
    st = rd.start(120, source="lora")                # extended
    with open(path) as f:
        assert f.read() == f"until {st['until'] + rd.UNTIL_SLACK_S:.0f}"


def test_the_restart_runs_after_the_session_lock_is_released(node, monkeypatch):
    seen = []
    def power_cycle():
        with rd._Lock(blocking=False) as got:
            seen.append(got)
        return True
    monkeypatch.setattr(rd, "power_cycle", power_cycle)
    rd.start(60, connection="wifi")
    for _ in range(rd.REBOOT_AFTER + 1):
        _rewind_last_try()
        rd.tick()
    assert seen == [True] and rd.load_state()["rebooted"]


def test_the_restart_waits_only_briefly_for_the_wittypi_daemon(node, monkeypatch):
    from tools import safe_restart as sr
    asked = []
    monkeypatch.setattr(sr, "_daemon_ready", lambda timeout_s=0: asked.append(timeout_s) or False)
    rd.power_cycle()
    assert asked == [rd.RESTART_READY_TIMEOUT_S]


def test_a_failed_restart_goes_back_to_connecting_then_tries_again(node, monkeypatch):
    results = [False, True]
    calls = []
    monkeypatch.setattr(rd, "power_cycle", lambda: calls.append(1) or results.pop(0))
    rd.start(60, connection="wifi")
    for _ in range(rd.REBOOT_AFTER + 1):
        _rewind_last_try()
        rd.tick()
    assert len(calls) == 1 and not rd.load_state()["rebooted"]
    for _ in range(5):                             # ticks with no retry due: nothing at all
        rd.tick()
    assert len(calls) == 1
    connects = node.wifi.call_count
    for _ in range(rd.REBOOT_AFTER):               # back to connecting, no restart yet
        _rewind_last_try()
        rd.tick()
    assert len(calls) == 1 and node.wifi.call_count == connects + rd.REBOOT_AFTER
    _rewind_last_try()
    rd.tick()
    assert len(calls) == 2 and rd.load_state()["rebooted"]


def test_restart_attempts_are_capped(node, monkeypatch):
    calls = []
    monkeypatch.setattr(rd, "power_cycle", lambda: calls.append(1) or False)
    rd.start(60, connection="wifi")
    for _ in range(10 * (rd.REBOOT_AFTER + 1)):
        _rewind_last_try()
        rd.tick()
    assert len(calls) == rd.RESTART_TRIES
    assert node.wifi.call_count >= 9 * rd.REBOOT_AFTER  # it kept trying to connect


# --- session end by uptime, alarm backstops (held-session wake fixes) -------------------------

@pytest.fixture
def wall(monkeypatch):
    """The system clock, moved by tests: a clock step mid-session."""
    real = time.time
    shift = {"s": 0.0}
    monkeypatch.setattr(rd.time, "time", lambda: real() + shift["s"])
    return shift


def test_a_forward_clock_step_does_not_cut_a_session(node, wall):
    rd.start(60)
    wall["s"] = 2 * 3600                          # syncTime or correct_clock stepped it
    node.uptime += 60
    rd.tick()
    st = _state()
    assert st and st["active"]
    assert st["until"] == pytest.approx(time.time() + 59 * 60, abs=2)


def test_a_backward_clock_step_does_not_stretch_a_session(node, wall):
    rd.start(30)
    wall["s"] = -6 * 3600
    node.uptime += 31 * 60
    rd.tick()
    assert _state() is None
    node.rearm.assert_called_once()


def test_extensions_stop_at_max_minutes_from_the_sessions_start(node):
    rd.start(240)
    node.uptime += 200 * 60
    st = rd.start(240)
    assert st["until"] == pytest.approx(time.time() + 40 * 60, abs=2)


def test_a_restart_mid_session_keeps_the_end_from_the_wall_clock(node):
    rd.start(30)
    until = _state()["until"]
    node.boot, node.uptime = "boot-B", 50.0
    node.uptime += 29 * 60                         # the old boot's end is meaningless now
    rd.tick()
    st = _state()
    assert st["active"] and st["until"] == until


def test_after_a_restart_the_end_follows_the_clock_once_it_is_set(node, wall):
    rd.start(30)
    until = _state()["until"]
    node.boot, node.uptime = "boot-B", 40.0
    wall["s"] = -3 * 3600                         # just booted: the clock is still the saved one
    rd.tick()
    assert _state()["active"]
    wall["s"] = 31 * 60                           # syncTime set it; 31 min on
    node.uptime += 31 * 60
    rd.tick()
    assert _state() is None                       # ended at its real end, not 3 h later


def test_a_far_off_clock_after_a_restart_does_not_cut_the_session_once_it_is_set(node, wall):
    rd.start(30)
    node.boot, node.uptime = "boot-B", 40.0
    wall["s"] = -10 * 3600                        # the RTC (and so the clock) 10 h slow
    rd.tick()
    wall["s"] = 60                                # corrected a minute later
    node.uptime += 60
    rd.tick()
    assert _state() and _state()["active"]        # 29 min were left


def test_the_caps_start_after_a_restart_is_saved_by_the_tick(node, wall, monkeypatch):
    rd.start(30)
    node.boot, node.uptime = "boot-B", 40.0
    st = _state()
    st["boot_id"] = "boot-B"                      # re-established already: no _establish to save it
    rd._write_json(rd.STATE_FILE, st)
    rd.tick()
    assert _state()["cap_boot"] == "boot-B" and _state()["start_uptime"] == 40.0


def test_after_a_restart_the_session_is_capped_from_its_start_in_this_boot(node, wall):
    rd.start(30)
    node.boot, node.uptime = "boot-B", 40.0
    wall["s"] = -10 * 3600
    rd.tick()
    node.uptime += rd.MAX_MINUTES * 60 + 31
    rd.tick()
    assert _state() is None


SCHED = "BEGIN 2026-01-01 08:00:00\nEND   2035-01-01 23:59:59\nON    M15\nOFF   H1 M45\n"


@pytest.fixture
def witty(node, monkeypatch):
    """Witty Pi registers and an RTC a day behind the system clock, on a unit with a schedule."""
    from tools import recovery_boot as rb
    regs, sets = {}, []
    rtc = {"t": time.time() - 86400}
    monkeypatch.setattr(rd, "_schedule_text", lambda: SCHED)
    monkeypatch.setattr(rb, "rtc_now", lambda: rtc["t"])
    monkeypatch.setattr(rb, "i2c_get", lambda r: regs.get(r, 0))
    monkeypatch.setattr(rb, "i2c_set", lambda r, v: (sets.append((r, v)), regs.__setitem__(r, v)))
    return regs, sets, rtc


def _alarm(regs, which, now):
    from tools import recovery_boot as rb
    from tools.ensure_next_wake import armed_startup
    return armed_startup([regs.get(r, 0) for r in (rb.ALARM1_REGS if which == 1 else rb.ALARM2_REGS)], now)


def test_a_scheduled_unit_keeps_a_backstop_shutdown_alarm(node, witty):
    regs, sets, rtc = witty
    from tools import recovery_boot as rb
    st = rd.start(60)
    node.suspend.assert_not_called()               # not cleared
    cut = _alarm(regs, 2, rtc["t"])
    assert cut == pytest.approx(rtc["t"] + 3600 + rd.ALARM2_SLACK_S, abs=2)    # by the RTC
    wake = _alarm(regs, 1, rtc["t"])
    assert wake == rb.next_on_start(rb.parse_schedule(SCHED), cut + rd.WAKE_MARGIN_S)
    assert st["alarm_cleared"] is True


def test_ticks_write_no_alarm_when_nothing_changed(node, witty):
    regs, sets, rtc = witty
    rd.start(60)
    n = len(sets)
    node.uptime += 30
    rtc["t"] += 30
    rd.tick()
    assert len(sets) == n


def test_an_extension_moves_the_backstop(node, witty):
    regs, sets, rtc = witty
    rd.start(30)
    node.tailscale.return_value = True
    st = rd.start(90)
    assert st["tailscale"]
    assert _alarm(regs, 2, rtc["t"]) == pytest.approx(rtc["t"] + 90 * 60 + rd.ALARM2_SLACK_S, abs=2)


def test_a_startup_alarm_before_the_backstop_is_moved_after_it(node, witty):
    regs, sets, rtc = witty
    from tools import recovery_boot as rb
    rd.start(60)
    rd._set_alarm(rb.ALARM1_REGS, rtc["t"] + 600)  # say a schedule command re-armed it
    node.uptime += 30
    rtc["t"] += 30
    rd.tick()
    assert _alarm(regs, 1, rtc["t"]) > _alarm(regs, 2, rtc["t"]) + rd.WAKE_MARGIN_S - 1


def test_a_shutdown_alarm_set_mid_session_is_put_back(node, witty):
    regs, sets, rtc = witty
    from tools import recovery_boot as rb
    rd.start(60)
    rd._set_alarm(rb.ALARM2_REGS, rtc["t"] + 120)  # an emergency-off or schedule command
    node.uptime += 30
    rtc["t"] += 30
    rd.tick()
    assert _alarm(regs, 2, rtc["t"]) == pytest.approx(rtc["t"] + 3570 + rd.ALARM2_SLACK_S, abs=2)


def test_an_alarm_is_never_briefly_now_while_it_is_written(node, witty, monkeypatch):
    """Written seconds and minutes first, an old alarm in this hour and a new one an hour
    on (an extension) would pass through "now", and a shutdown alarm would fire."""
    regs, sets, rtc = witty
    from tools import recovery_boot as rb
    from datetime import datetime
    d = datetime.fromtimestamp(rtc["t"])
    old = [rb._bcd(v) for v in (0, (d.minute + 30) % 60, d.hour, d.day)]
    for r, v in zip(rb.ALARM2_REGS, old):
        regs[r] = v
    target = rtc["t"] + 3600                         # same second and minute, next hour
    seen = []
    real_set = rb.i2c_set
    monkeypatch.setattr(rb, "i2c_set", lambda r, v: (real_set(r, v), seen.append([regs.get(x, 0) for x in rb.ALARM2_REGS])))
    rd._set_alarm(rb.ALARM2_REGS, target)
    cur = d.day * 86400 + d.hour * 3600 + d.minute * 60 + d.second
    dec = lambda v: [(x >> 4) * 10 + (x & 15) for x in v]
    hits = [v for v in seen[:-1] if dec(v)[3] and 0 <= cur - (dec(v)[3] * 86400 + dec(v)[2] * 3600
                                                          + dec(v)[1] * 60 + dec(v)[0]) < 2]
    assert not hits


def test_a_session_from_the_previous_release_is_counted_by_uptime(node, wall):
    rd.start(30)
    st = _state()
    for k in ("until_mono", "until_boot", "cap_boot", "start_uptime"):
        st.pop(k, None)                              # as the previous release wrote it
    rd._write_json(rd.STATE_FILE, st)
    rd.tick()
    assert _state()["until_boot"] == "boot-A"
    wall["s"] = -6 * 3600                            # a backward step no longer stretches it
    node.uptime += 31 * 60
    rd.tick()
    assert _state() is None


def test_an_unreadable_rtc_falls_back_to_a_cleared_alarm(node, witty, monkeypatch):
    from tools import recovery_boot as rb
    def bad():
        raise ValueError("RTC reads 2000-01-01 00:00:05, before 2026: it was reset")
    monkeypatch.setattr(rb, "rtc_now", bad)
    rd.start(60)
    node.suspend.assert_called_once()


def test_stop_clears_the_backstop_before_rearming(node, witty):
    rd.start(60)
    order = []
    node.suspend.side_effect = lambda: order.append("clear")
    node.rearm.side_effect = lambda: order.append("rearm")
    rd.stop()
    assert order == ["clear", "rearm"]


def test_a_stop_during_a_tick_is_not_undone_by_the_alarms(node, witty, monkeypatch):
    regs, sets, rtc = witty
    rd.start(60)
    node.uptime += 30
    rtc["t"] += 30
    from tools import recovery_boot as rb
    rd._set_alarm(rb.ALARM2_REGS, rtc["t"] + 120)  # off: a tick would put the backstop back
    real_boot, calls = rd._boot_id, {"n": 0}

    def boot_id():
        calls["n"] += 1
        if calls["n"] == 2:                        # after tick released its lock: "End remote debug"
            rd.stop()
        return real_boot()
    monkeypatch.setattr(rd, "_boot_id", boot_id)
    n = len(sets)
    rd.tick()
    assert _state() is None
    assert len(sets) == n                          # the stopped session's backstop not written


def test_emergency_modes_startup_alarm_is_left_alone(node, witty, tmp_path):
    regs, sets, rtc = witty
    from tools import recovery_boot as rb
    _emergency(tmp_path)
    rd.start(60)
    rd._set_alarm(rb.ALARM1_REGS, rtc["t"] + 900)  # emergency mode's next capture
    node.uptime += 30
    rtc["t"] += 30
    rd.tick()
    assert _alarm(regs, 1, rtc["t"]) == pytest.approx(rtc["t"] + 870, abs=1)
