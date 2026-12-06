"""tools/lock_utils.py power_exclusive / PowerHold: heavy steps and cellular take turns."""
import multiprocessing as mp
import time

from tools import lock_utils


def _hold(path, seconds, started):
    lock_utils.POWER_LOCK = path
    with lock_utils.power_exclusive("holder", 5):
        started.set()
        time.sleep(seconds)


def test_second_step_waits_for_the_first(tmp_path, monkeypatch):
    path = str(tmp_path / "power.lock")
    monkeypatch.setattr(lock_utils, "POWER_LOCK", path)
    started = mp.Event()
    p = mp.Process(target=_hold, args=(path, 1.5, started))
    p.start()
    assert started.wait(5)
    t0 = time.monotonic()
    with lock_utils.power_exclusive("segmentation", 10):
        waited = time.monotonic() - t0
    p.join(5)
    assert 1.0 <= waited < 5


def test_goes_ahead_after_the_timeout(tmp_path, monkeypatch, capsys):
    path = str(tmp_path / "power.lock")
    monkeypatch.setattr(lock_utils, "POWER_LOCK", path)
    started = mp.Event()
    p = mp.Process(target=_hold, args=(path, 4, started))
    p.start()
    assert started.wait(5)
    t0 = time.monotonic()
    ran = False
    with lock_utils.power_exclusive("segmentation", 1):
        ran = True
    assert ran and time.monotonic() - t0 < 3
    assert "going ahead" in capsys.readouterr().out
    p.join(6)


def test_power_hold_acquires_once_and_releases(tmp_path, monkeypatch):
    path = str(tmp_path / "power.lock")
    monkeypatch.setattr(lock_utils, "POWER_LOCK", path)
    hold = lock_utils.PowerHold()
    hold.acquire("cellular upload", 1)
    hold.acquire("cellular upload", 1)          # second call is a no-op, not a self-deadlock
    hold.release()
    hold.release()                              # idempotent
    with lock_utils.power_exclusive("segmentation", 1):
        pass                                    # free again


# ── Capture leases and the upload's turn (#381) ─────────────────────────────
import fcntl
import threading
import time as _t

from tools import lock_utils as _lu


def test_capture_lease_lifecycle():
    assert not _lu.capture_active()
    _lu.capture_lease_start("images/a")
    assert _lu.capture_active()
    _lu.capture_lease_end("images/a")
    assert not _lu.capture_active()


def test_stale_lease_ignored_and_removed(monkeypatch):
    _lu.capture_lease_start("images/b")
    up = _lu._uptime()
    monkeypatch.setattr(_lu, "_uptime", lambda: up + _lu.CAPTURE_LEASE_MAX_S + 1)
    assert not _lu.capture_active()
    import os
    assert os.listdir(_lu.CAPTURE_LEASE_DIR) == []


def test_upload_waits_for_capture_then_takes_the_lock():
    _lu.capture_lease_start("images/c")
    threading.Timer(0.6, _lu.capture_lease_end, args=("images/c",)).start()
    t0 = _t.monotonic()
    with _lu.upload_power_turn("test POST", wait_s=5, poll_s=0.05):
        waited = _t.monotonic() - t0
        fd = open(_lu.POWER_LOCK, "a")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            held_by_us = False
        except BlockingIOError:
            held_by_us = True
        fd.close()
    assert 0.5 <= waited < 3 and held_by_us


def test_upload_goes_ahead_when_a_capture_never_finishes(capsys):
    _lu.capture_lease_start("images/d")
    t0 = _t.monotonic()
    with _lu.upload_power_turn("test POST", wait_s=0.5, poll_s=0.05):
        pass
    assert _t.monotonic() - t0 < 2
    assert "going ahead" in capsys.readouterr().out


def test_turn_yields_whether_the_lock_is_held():
    with _lu.upload_power_turn("free", wait_s=1) as held:
        assert held is True
    _lu.capture_lease_start("images/e")
    with _lu.upload_power_turn("blocked", wait_s=0.3, poll_s=0.05) as held:
        assert held is False


def test_short_awake_window_gets_a_smaller_margin():
    from types import SimpleNamespace
    from unittest.mock import patch
    from tools import transmit_ip as tip
    for awake, want in ((10, 180), (5, 120), (2, 120)):
        with patch("tools.schedule_control.current", return_value=SimpleNamespace(awake=awake)):
            assert tip.wake_margin_s(get_param=lambda n, d=None: d) == want
