"""tools/safe_restart.py: a restart arms the Witty Pi startup alarm, then halts."""
import os
import re
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from tools import recovery_boot as rb  # noqa: E402
from tools import safe_restart as sr  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RTC = 1_800_000_000.0


@pytest.fixture
def events(monkeypatch):
    ev = []
    monkeypatch.setattr(rb, "rtc_now", lambda: RTC)
    monkeypatch.setattr(rb, "arm_startup", lambda wake, clear_shutdown=True: ev.append(("arm", wake)))
    return ev


def _runner(ev, rc=0):
    def run(cmd, timeout=30):
        ev.append(("run", tuple(cmd)))
        return (rc(cmd) if callable(rc) else rc), ""
    return run


def test_arms_on_the_rtc_then_halts(events):
    assert sr.power_cycle(run=_runner(events), log=lambda m: None)
    assert events == [("arm", RTC + 120), ("run", ("doas", "/usr/sbin/shutdown", "-h", "now"))]


def test_delay_has_a_floor(events):
    sr.power_cycle(delay_s=5, run=_runner(events), log=lambda m: None)
    assert events[0] == ("arm", RTC + sr.MIN_DELAY_S)


def test_falls_back_to_sudo_halt(events):
    run = _runner(events, rc=lambda cmd: 1 if cmd[0] == "doas" else 0)
    assert sr.power_cycle(run=run, log=lambda m: None)
    assert events[-1] == ("run", ("sudo", "-n", "/usr/sbin/shutdown", "-h", "now"))


@pytest.mark.parametrize("where", ["rtc", "arm"])
def test_no_halt_without_an_armed_alarm(monkeypatch, where):
    ev = []
    def boom(*a, **k):
        raise RuntimeError("i2c")
    monkeypatch.setattr(rb, "rtc_now", boom if where == "rtc" else (lambda: RTC))
    monkeypatch.setattr(rb, "arm_startup", boom)
    assert not sr.power_cycle(run=_runner(ev), log=lambda m: None)
    assert ev == []


def test_halt_failure_is_reported(events):
    msgs = []
    assert not sr.power_cycle(run=_runner(events, rc=1), log=msgs.append)
    assert "could not halt" in msgs[-1]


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
