"""tools/safe_restart.py: a restart arms the Witty Pi startup alarm, then halts.

Every command goes through a fake runner that only records it; nothing runs."""
import os
import re
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from tools import recovery_boot as rb  # noqa: E402
from tools import safe_restart as sr  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RTC = 1_800_000_000.0
STOP = ("doas", "/usr/bin/systemctl", "stop", "ticktalk.service")
HALT = ("doas", "/usr/sbin/shutdown", "-h", "now")


@pytest.fixture
def events(monkeypatch):
    ev = []
    monkeypatch.setattr(rb, "rtc_now", lambda: RTC)
    monkeypatch.setattr(rb, "arm_startup", lambda wake, clear_shutdown=True: ev.append(("arm", wake)))
    monkeypatch.setattr(sr, "_daemon_ready", lambda timeout_s=0: True)
    return ev


def _runner(ev, rc=0):
    def run(cmd, timeout=30):
        ev.append(("run", tuple(cmd)))
        return (rc(cmd) if callable(rc) else rc), ""
    return run


def _halts(ev):
    return [e for e in ev if e[0] == "run" and "/usr/sbin/shutdown" in e[1]]


def test_stops_ticktalk_arms_on_the_rtc_then_halts(events):
    assert sr.power_cycle(run=_runner(events), log=lambda m: None)
    actions = [e for e in events if not (e[0] == "run" and "is-active" in e[1])]
    assert actions == [("run", STOP), ("arm", RTC + 240), ("run", HALT)]


def test_delay_has_a_floor(events):
    sr.power_cycle(delay_s=5, run=_runner(events), log=lambda m: None)
    assert ("arm", RTC + sr.MIN_DELAY_S) in events


def test_falls_back_to_sudo(events):
    run = _runner(events, rc=lambda cmd: 1 if cmd[0] == "doas" else 0)
    assert sr.power_cycle(run=run, log=lambda m: None)
    assert ("run", ("sudo", "-n", "/usr/bin/systemctl", "stop", "ticktalk.service")) in events
    assert events[-1] == ("run", ("sudo", "-n", "/usr/sbin/shutdown", "-h", "now"))


@pytest.mark.parametrize("where", ["rtc", "arm"])
def test_no_halt_without_an_armed_alarm(monkeypatch, where):
    ev = []
    def boom(*a, **k):
        raise RuntimeError("i2c")
    monkeypatch.setattr(rb, "rtc_now", boom if where == "rtc" else (lambda: RTC))
    monkeypatch.setattr(rb, "arm_startup", boom)
    monkeypatch.setattr(sr, "_daemon_ready", lambda timeout_s=0: True)
    assert not sr.power_cycle(run=_runner(ev), log=lambda m: None)
    assert _halts(ev) == []


def test_nothing_happens_before_the_wittypi_daemon_is_ready(events):
    msgs = []
    assert not sr.power_cycle(run=_runner(events), log=msgs.append, ready=lambda: False)
    assert events == []
    assert "not reported ready" in msgs[-1]


def test_daemon_ready_is_false_without_the_boot_mark(monkeypatch):
    monkeypatch.setattr(rb.ws, "boot_offset", lambda *a: None)
    assert sr._daemon_ready() is False


def test_no_alarm_or_halt_when_ticktalk_will_not_stop(events):
    msgs = []
    run = _runner(events, rc=lambda cmd: 1 if "stop" in cmd else 0)
    assert not sr.power_cycle(run=run, log=msgs.append)
    assert [e for e in events if e[0] == "arm"] == [] and _halts(events) == []
    assert "could not stop ticktalk" in msgs[-1]


def test_halt_failure_is_reported(events):
    msgs = []
    run = _runner(events, rc=lambda cmd: 0 if "stop" in cmd else 1)
    assert not sr.power_cycle(run=run, log=msgs.append)
    assert "could not halt" in msgs[-1]


def test_stop_command_matches_the_doas_rule():
    with open(os.path.join(ROOT, "config", "doas.conf")) as f:
        rules = f.read()
    assert "permit nopass :pi as root cmd /usr/bin/systemctl args stop ticktalk.service" in rules
    assert list(STOP) == sr.STOP_TICKTALK_CMDS[0]


# A morning slot only: if ensure_next_wake replaced the restart alarm, the unit
# would sleep until 08:00
SCHEDULE = """BEGIN 2026-01-01 08:00:00
END   2035-07-31 23:59:59
ON    M15
OFF   H23 M45
"""


@pytest.mark.parametrize("schedule", [SCHEDULE, None])
@pytest.mark.parametrize("halt_after_s", [5, 30, 55, 90, 115])
def test_the_shutdown_hook_keeps_the_restart_alarm(events, schedule, halt_after_s):
    """wittypi-next-wake.service runs ensure_next_wake at shutdown: it must leave
    the alarm alone, not replace it with the next slot (or the fallback wake)."""
    from tools import ensure_next_wake as enw
    sr.power_cycle(run=_runner(events), log=lambda m: None)
    (wake,) = [e[1] for e in events if e[0] == "arm"]
    rearm, why = enw.decide(RTC + halt_after_s, wake, schedule)
    assert rearm is None, why


def test_delay_floor_clears_the_shutdown_hook_margin():
    from tools import ensure_next_wake as enw
    assert sr.MIN_DELAY_S >= enw.MARGIN_S + 60


def test_no_node_code_reboots():
    """Node code must never reboot: the Witty Pi cuts power when the Pi goes down."""
    bad = re.compile(r'shutdown["\',\s]+-r\b|shutdown["\',\s]+--reboot|systemctl["\',\s]+reboot'
                     r'|\[\s*["\'](/usr)?(/s?bin/)?reboot["\']|\binit["\',\s]+6\b')
    hits = []
    for dirpath, dirs, files in os.walk(ROOT):
        dirs[:] = [d for d in dirs if d not in (".git", "venv", ".venv", "node_modules", "tests", "docs")]
        for name in files:
            if not name.endswith((".py", ".sh", ".service", ".conf")):
                continue
            path = os.path.join(dirpath, name)
            with open(path, errors="replace") as f:
                for n, line in enumerate(f, 1):
                    if bad.search(line):
                        hits.append(f"{os.path.relpath(path, ROOT)}:{n}: {line.strip()}")
    assert not hits, hits


def _systemd(ev, stop_rc, state_before="active", state_after="active", doas_rc=None):
    """A fake runner for stop_ticktalk: is-active answers state_before, then state_after."""
    states = [state_before]
    def run(cmd, timeout=30):
        ev.append(("run", tuple(cmd)))
        if "is-active" in cmd:
            return 0, (states.pop(0) if states else state_after)
        if "stop" in cmd:
            if cmd[0] == "doas" and doas_rc is not None:
                return doas_rc, ""
            return stop_rc, ""
        return 0, ""
    return run


def _stops(ev):
    return [e for e in ev if e[0] == "run" and "stop" in e[1]]


def _starts(ev):
    return [e for e in ev if e[0] == "run" and "start" in e[1]]


def test_a_stop_that_times_out_is_not_repeated_and_ticktalk_is_started_again():
    ev = []
    assert not sr.stop_ticktalk(_systemd(ev, stop_rc=None), log=lambda m: None)
    assert len(_stops(ev)) == 1                    # no sudo stop joining the same job
    assert _starts(ev) == [("run", tuple(sr.START_TICKTALK_CMDS[0]))]


def test_doas_refused_falls_back_to_sudo_stop():
    ev = []
    assert sr.stop_ticktalk(_systemd(ev, stop_rc=0, doas_rc=1), log=lambda m: None)
    assert [e[1][0] for e in _stops(ev)] == ["doas", "sudo"] and _starts(ev) == []


def test_a_stop_that_finished_late_counts():
    ev = []
    assert sr.stop_ticktalk(_systemd(ev, stop_rc=None, state_after="inactive"), log=lambda m: None)
    assert _starts(ev) == []


def test_ticktalk_not_running_before_is_not_started():
    ev = []
    assert not sr.stop_ticktalk(_systemd(ev, stop_rc=1, state_before="inactive", state_after="activating"),
                                log=lambda m: None)
    assert _starts(ev) == []


def test_the_stop_waits_past_ticktalks_stop_timeout():
    with open(os.path.join(ROOT, "config", "ticktalk.service")) as f:
        m = re.search(r"^TimeoutStopSec=(\d+)$", f.read(), re.M)
    assert m and sr.STOP_WAIT_S > int(m.group(1))


def test_start_command_matches_the_doas_rule():
    with open(os.path.join(ROOT, "config", "doas.conf")) as f:
        rules = f.read()
    assert ("permit nopass :pi as root cmd /usr/bin/systemctl args "
            + " ".join(sr.START_TICKTALK_CMDS[0][2:])) in rules



def _running_runner(ev, halt_rc=0):
    """ticktalk is running; the halt answers halt_rc."""
    def run(cmd, timeout=30):
        ev.append(("run", tuple(cmd)))
        if "is-active" in cmd:
            return 0, "active"
        if "/usr/sbin/shutdown" in cmd:
            return halt_rc, ""
        return 0, ""
    return run


def test_ticktalk_is_started_again_when_the_halt_fails(events):
    assert not sr.power_cycle(run=_running_runner(events, halt_rc=1), log=lambda m: None)
    assert _starts(events) == [("run", tuple(sr.START_TICKTALK_CMDS[0]))]


def test_ticktalk_is_started_again_when_the_alarm_cannot_be_armed(monkeypatch, events):
    def boom(*a, **k):
        raise RuntimeError("i2c")
    monkeypatch.setattr(rb, "arm_startup", boom)
    assert not sr.power_cycle(run=_running_runner(events), log=lambda m: None)
    assert _halts(events) == [] and len(_starts(events)) == 1


def test_a_halt_that_starts_does_not_start_ticktalk(events):
    assert sr.power_cycle(run=_running_runner(events), log=lambda m: None)
    assert _starts(events) == []


def _fake_subprocess(monkeypatch, ev, missing=(), timeout_on=()):
    """subprocess.run stand-in: records, never runs. Commands whose first word is in
    missing raise FileNotFoundError (not installed); in timeout_on, TimeoutExpired."""
    import subprocess

    def fake(cmd, **kw):
        ev.append(("run", tuple(cmd)))
        if cmd[0] in missing:
            raise FileNotFoundError(2, "No such file or directory", cmd[0])
        if cmd[0] in timeout_on:
            raise subprocess.TimeoutExpired(cmd, kw.get("timeout"))
        out = "active" if "is-active" in cmd else ""
        return subprocess.CompletedProcess(cmd, 0, out, "")
    monkeypatch.setattr(sr.subprocess, "run", fake)


def test_run_tells_a_missing_command_from_a_timeout(monkeypatch):
    ev = []
    _fake_subprocess(monkeypatch, ev, missing=("doas",), timeout_on=("sudo",))
    assert sr._run(["doas", "true"])[0] == sr.NOT_STARTED
    assert sr._run(["sudo", "true"])[0] is None


def test_remote_debug_run_tells_a_missing_command_from_a_timeout(monkeypatch):
    from tools import remote_debug as rd
    ev = []
    _fake_subprocess(monkeypatch, ev, missing=("doas",), timeout_on=("sudo",))
    assert rd._run(["doas", "true"])[0] == 127
    assert rd._run(["sudo", "true"])[0] is None


def test_without_doas_the_restart_uses_sudo(monkeypatch, events):
    """No doas on the unit: the ticktalk stop and the halt go through sudo -n."""
    _fake_subprocess(monkeypatch, events, missing=("doas",))
    assert sr.power_cycle(log=lambda m: None)
    assert ("run", tuple(sr.STOP_TICKTALK_CMDS[1])) in events
    assert _halts(events)[-1] == ("run", tuple(sr.HALT_CMDS[1]))


def _slow_halt_runner(ev, state):
    """ticktalk running; the doas halt times out; systemd reports state."""
    def run(cmd, timeout=30):
        ev.append(("run", tuple(cmd)))
        if "is-active" in cmd:
            return 0, "active"
        if "is-system-running" in cmd:
            return 1, state
        if tuple(cmd) == HALT:
            return None, "timed out"
        return 0, ""
    return run


def test_a_slow_halt_that_has_started_counts_as_started(events):
    msgs = []
    assert sr.power_cycle(run=_slow_halt_runner(events, "stopping"), log=msgs.append)
    assert _halts(events) == [("run", HALT)]          # no second halt via sudo
    assert _starts(events) == []                       # ticktalk not started again
    assert "shutdown has started" in msgs[-1]


def test_a_slow_halt_that_has_not_started_tries_sudo(events):
    assert sr.power_cycle(run=_slow_halt_runner(events, "running"), log=lambda m: None)
    assert _halts(events) == [("run", HALT), ("run", tuple(sr.HALT_CMDS[1]))]
