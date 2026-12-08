"""tools/cellular_warmup.py: modem powered at wake start on cellular-only units."""
import json
import os
from unittest.mock import patch

import pytest

from tools import cellular_warmup as cw


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(cw, "MARKER", str(tmp_path / "marker"))
    monkeypatch.setattr(cw, "FINISHED", str(tmp_path / "finished"))
    monkeypatch.setattr(cw, "REGISTER_WAIT_S", 0)
    monkeypatch.setattr(cw, "_modem_state", lambda *a: "")
    holders = tmp_path / "holders"
    monkeypatch.setattr("tools.usb_power.HOLDERS_DIR", str(holders))
    switched = []
    monkeypatch.setattr("tools.usb_power._switch", lambda a: switched.append(a) or True)
    monkeypatch.setattr("tools.lock_utils.POWER_LOCK", str(tmp_path / "power.lock"))
    cfg = tmp_path / "runtime_config.json"

    def write(**ip):
        base = {"enabled": True, "cellular_warmup": True, "cellular_connection": "Quectel"}
        base.update(ip)
        cfg.write_text(json.dumps({"ip_upload": base}))
        return str(cfg)

    status = {"exists": True, "active": False, "autoconnect": False}
    p1 = patch("tools.transmit_ip.cellular_status", side_effect=lambda c: status)
    p2 = patch("tools.transmit_ip.wifi_connected", return_value=False)
    p1.start(); wifi = p2.start()
    yield {"write": write, "switched": switched, "holders": holders, "status": status, "wifi": wifi}
    p1.stop(); p2.stop()


def test_off_by_default(env):
    assert cw.start(env["write"](cellular_warmup=False), wait=True) == "off"
    assert env["switched"] == []


def test_powers_modem_once_per_boot(env):
    path = env["write"]()
    assert cw.start(path, wait=True) == "started"
    assert env["switched"] == ["on"]
    assert (env["holders"] / cw.HOLDER).exists()
    assert cw.start(path, wait=True) == "already done this boot"
    assert env["switched"] == ["on"]


@pytest.mark.parametrize("why,setup", [
    ("wifi connected", lambda e: setattr(e["wifi"], "return_value", True)),
    ("connection missing or autoconnects", lambda e: e["status"].update(autoconnect=True)),
    ("connection missing or autoconnects", lambda e: e["status"].update(exists=False)),
])
def test_skipped(env, why, setup):
    setup(env)
    assert cw.start(env["write"](), wait=True) == why
    assert env["switched"] == []


def test_skipped_when_ip_upload_disabled(env):
    assert cw.start(env["write"](enabled=False), wait=True) == "ip upload disabled"


def test_finish_turns_usb_off_when_cellular_unused(env):
    cw.start(env["write"](), wait=True)
    with patch("tools.cellular_usage.sample"):
        assert cw.finish() is True
    assert env["switched"] == ["on", "off"]


def test_finish_leaves_usb_on_while_cellular_holds_it(env):
    from tools.usb_power import acquire
    cw.start(env["write"](), wait=True)
    acquire("cellular")
    assert cw.finish() is False
    assert "off" not in env["switched"]


def test_finish_turns_usb_off_when_only_a_dead_holder_is_left(env):
    """#380: the upload is done and the only holder left is one whose process
    ended without releasing: USB goes off."""
    import os
    from tools import usb_power
    usb_power.acquire("cellular")
    with open(os.path.join(usb_power.HOLDERS_DIR, "cellular"), "w") as f:
        f.write("999999999")
    env["switched"].clear()
    with patch("tools.cellular_usage.sample"):
        assert cw.finish() is True
    assert env["switched"] == ["off"]


def test_finish_without_hold_never_switches(env):
    assert cw.finish() is False
    assert env["switched"] == []


def test_failed_power_on_lets_the_next_iteration_retry(env, monkeypatch):
    monkeypatch.setattr("tools.usb_power._switch", lambda a: False)
    path = env["write"]()
    assert cw.start(path, wait=True) == "started"
    assert not os.path.exists(cw.MARKER)
    monkeypatch.setattr("tools.usb_power._switch", lambda a: env["switched"].append(a) or True)
    assert cw.start(path, wait=True) == "started"
    assert os.path.exists(cw.MARKER)


def test_wait_ends_when_registered(monkeypatch):
    states = iter(["", "disabled", "enabling", "searching", "registered", "connected"])
    monkeypatch.setattr(cw, "_modem_state", lambda *a: next(states))
    monkeypatch.setattr(cw, "POLL_S", 0)
    assert cw._wait_registered(30) == "registered"


def test_wait_ends_on_failure(monkeypatch):
    monkeypatch.setattr(cw, "_modem_state", lambda *a: "failed")
    assert cw._wait_registered(30) == "failed"


def test_wait_capped(monkeypatch):
    clock = iter([0.0, 10.0, 70.0])
    monkeypatch.setattr(cw.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(cw, "POLL_S", 0)
    monkeypatch.setattr(cw, "_modem_state", lambda *a: "searching")
    assert cw._wait_registered(60) == "searching"


def test_modem_state_parsed(monkeypatch):
    from types import SimpleNamespace
    out = "modem.generic.model : EC25\nmodem.generic.state                 : registered\n"
    monkeypatch.setattr("subprocess.run", lambda *a, **k: SimpleNamespace(stdout=out))
    assert cw._modem_state() == "registered"


def test_no_power_on_after_the_upload_finished(env):
    """A warm-up thread that got the power lock only after the upload ended stays off."""
    path = env["write"]()
    open(cw.MARKER, "w").close()        # start() ran; its thread waited for the lock
    cw.finish()                         # the upload ended first
    cw._power_on()
    assert env["switched"] == []
    assert not (env["holders"] / cw.HOLDER).exists()


def test_no_turn_on_the_lock_means_no_power_on(env, monkeypatch):
    import contextlib

    @contextlib.contextmanager
    def no_turn(what, wait_s=30, poll_s=0.5):
        yield False
    monkeypatch.setattr("tools.lock_utils.upload_power_turn", no_turn)
    env["write"]()
    open(cw.MARKER, "w").close()
    cw._power_on()
    assert env["switched"] == []


def test_wait_stops_when_the_upload_finished(monkeypatch, tmp_path):
    monkeypatch.setattr(cw, "FINISHED", str(tmp_path / "done"))
    monkeypatch.setattr(cw, "POLL_S", 0)
    monkeypatch.setattr(cw, "_modem_state", lambda *a: "searching")
    open(cw.FINISHED, "w").close()
    assert cw._wait_registered(30) == "searching"


def test_finish_between_check_and_acquire_gives_usb_back(env, monkeypatch):
    from tools import usb_power
    env["write"]()
    real_acquire = usb_power.acquire

    def acquire_then_finished(name):
        ok = real_acquire(name)
        open(cw.FINISHED, "w").close()      # finish() ran meanwhile
        return ok
    monkeypatch.setattr("tools.usb_power.acquire", acquire_then_finished)
    with patch("tools.cellular_usage.sample"):
        cw._power_on()
    assert not (env["holders"] / cw.HOLDER).exists()
    assert env["switched"][-1] == "off"


def test_no_query_once_the_deadline_passed(monkeypatch, tmp_path):
    # The deadline passes during the poll sleep: no further ModemManager query
    # (it would hold the power lock past the deadline).
    clock = iter([0, 1, 2, 11, 12, 13])
    calls = []
    monkeypatch.setattr(cw.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(cw, "POLL_S", 0)
    monkeypatch.setattr(cw, "FINISHED", str(tmp_path / "finished"))
    monkeypatch.setattr(cw, "_modem_state", lambda *a: calls.append(a) or "searching")
    assert cw._wait_registered(10) == "searching"
    assert len(calls) == 1


def test_poll_sleep_never_runs_past_the_deadline(monkeypatch, tmp_path):
    # A query returning with 0.5 s left must not then sleep the full POLL_S
    clock = iter([0, 9, 9.5, 9.5, 10, 10, 10])
    sleeps = []
    monkeypatch.setattr(cw.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(cw.time, "sleep", sleeps.append)
    monkeypatch.setattr(cw, "POLL_S", 2)
    monkeypatch.setattr(cw, "FINISHED", str(tmp_path / "finished"))
    monkeypatch.setattr(cw, "_modem_state", lambda *a: "searching")
    cw._wait_registered(10)
    assert sleeps and max(sleeps) <= 0.5
