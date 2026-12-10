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
    assert events == [("arm", RTC + 180), ("run", ("doas", "/usr/sbin/shutdown", "-h", "now"))]


# A morning slot only: if ensure_next_wake replaced the restart alarm, the unit
# would sleep until 08:00
SCHEDULE = """BEGIN 2026-01-01 08:00:00
END   2035-07-31 23:59:59
ON    M15
OFF   H23 M45
"""


@pytest.mark.parametrize("schedule", [SCHEDULE, None])
@pytest.mark.parametrize("halt_after_s", [5, 30, 55])
def test_the_shutdown_hook_keeps_the_restart_alarm(events, schedule, halt_after_s):
    """wittypi-next-wake.service runs ensure_next_wake at shutdown: it must leave
    the alarm alone, not replace it with the next slot (or the fallback wake)."""
    from tools import ensure_next_wake as enw
    sr.power_cycle(run=_runner(events), log=lambda m: None)
    wake = events[0][1]
    rearm, why = enw.decide(RTC + halt_after_s, wake, schedule)
    assert rearm is None, why


def test_delay_floor_clears_the_shutdown_hook_margin():
    from tools import ensure_next_wake as enw
    assert sr.MIN_DELAY_S >= enw.MARGIN_S + 60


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
