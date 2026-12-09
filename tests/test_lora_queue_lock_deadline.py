"""The LoRa queue lock has a deadline: a holder that hung must not hang the caller."""
import fcntl
import os
import threading
import time

from tools import lora_store_forward as lsf


def _hold(queue_dir):
    os.makedirs(queue_dir, exist_ok=True)
    fd = os.open(os.path.join(queue_dir, lsf.LOCK_NAME), os.O_RDWR | os.O_CREAT, 0o644)
    fcntl.flock(fd, fcntl.LOCK_EX)
    return fd


def _run_with_timeout(fn, timeout_s):
    out = {}
    t = threading.Thread(target=lambda: out.setdefault("r", fn()), daemon=True)
    t.start()
    t.join(timeout_s)
    return t.is_alive(), out.get("r")


def test_enqueue_goes_ahead_when_lock_held(tmp_path, monkeypatch, caplog):
    q = str(tmp_path / "q")
    monkeypatch.setattr(lsf, "LOCK_WAIT_S", 0.5)
    fd = _hold(q)
    try:
        t0 = time.monotonic()
        hung, ok = _run_with_timeout(lambda: lsf.enqueue("aa", None, 1000.0, queue_dir=q), 5)
        assert not hung, "enqueue waited past the deadline"
        assert ok is True
        assert 0.4 <= time.monotonic() - t0 < 5
        assert lsf.queue_depth(q) == 1
        assert "still held" in caplog.text
    finally:
        os.close(fd)


def test_remove_and_supersede_go_ahead_when_lock_held(tmp_path, monkeypatch):
    q = str(tmp_path / "q")
    assert lsf.enqueue("aa", "bb", 1000.0, queue_dir=q)
    monkeypatch.setattr(lsf, "LOCK_WAIT_S", 0.3)
    fd = _hold(q)
    try:
        hung, n = _run_with_timeout(lambda: lsf.supersede_bitmaps(2000.0, queue_dir=q), 5)
        assert not hung and n == 1
        hung, n = _run_with_timeout(lambda: lsf.remove_delivered([1000], queue_dir=q), 5)
        assert not hung and n == 1
    finally:
        os.close(fd)


def test_lock_taken_without_wait_when_free(tmp_path):
    q = str(tmp_path / "q")
    t0 = time.monotonic()
    assert lsf.enqueue("aa", None, 1000.0, queue_dir=q)
    assert time.monotonic() - t0 < lsf.LOCK_WAIT_S


def test_flock_error_goes_ahead_without_the_lock(tmp_path, monkeypatch):
    q = str(tmp_path / "q")
    assert lsf.enqueue("aa", "bb", 1000.0, queue_dir=q)

    def boom(fd, op):
        raise OSError(37, "No locks available")
    monkeypatch.setattr(lsf.fcntl, "flock", boom)
    # flock failing outright is treated like a missing lock file: go without
    assert lsf.enqueue("cc", None, 1500.0, queue_dir=q)
    assert lsf.supersede_bitmaps(2000.0, queue_dir=q) == 1
    assert lsf.remove_delivered([1000], queue_dir=q) == 1
    assert lsf.queue_depth(q) == 1
