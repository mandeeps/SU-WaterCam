"""tools/clock_lock.py: one clock step at a time."""
import threading

from tools import clock_lock


def test_a_second_holder_waits_and_gives_up_after_its_wait():
    with clock_lock.held() as first:
        assert first
        got = []
        t = threading.Thread(target=lambda: got.append(clock_lock.held(wait_s=0.3).__enter__()))
        t.start()
        t.join(3)
        assert got == [False]                      # went ahead without it


def test_the_lock_is_free_again_afterwards():
    with clock_lock.held() as a:
        assert a
    with clock_lock.held(wait_s=0) as b:
        assert b


def test_an_unopenable_lock_file_does_not_block_the_step(monkeypatch, tmp_path):
    monkeypatch.setattr(clock_lock, "LOCK_FILE", str(tmp_path / "missing-dir" / "lock"))
    with clock_lock.held(wait_s=0) as got:
        assert got is False


def test_going_ahead_without_the_lock_is_logged(monkeypatch, tmp_path, caplog):
    monkeypatch.setattr(clock_lock, "LOCK_FILE", str(tmp_path / "missing-dir" / "lock"))
    with caplog.at_level("WARNING", logger="tools.clock_lock"):
        with clock_lock.held("GPS", wait_s=0):
            pass
    assert "GPS: clock lock" in caplog.text and "going ahead without it" in caplog.text


def test_a_read_only_lock_file_still_locks(tmp_path, monkeypatch):
    # PR #424 review: a lock file root created first (644) gave pi EACCES on open("a")
    import os
    from tools import clock_lock
    lock = tmp_path / "lock"
    lock.write_text("")
    os.chmod(lock, 0o444)
    monkeypatch.setattr(clock_lock, "LOCK_FILE", str(lock))
    with clock_lock.held("test") as got:
        assert got is True


def test_an_existing_lock_file_is_opened_without_create(tmp_path, monkeypatch):
    # Review of df7f5a9: O_CREAT on another user's file in the sticky /tmp is refused
    # (fs.protected_regular); stand-in: an open with O_CREAT of an existing file fails
    import os
    from tools import clock_lock
    lock = tmp_path / "lock"
    lock.write_text("")
    monkeypatch.setattr(clock_lock, "LOCK_FILE", str(lock))
    real_open = os.open

    def open_(path, flags, *a):
        if flags & os.O_CREAT and os.path.exists(path):
            raise PermissionError(13, "protected_regular", path)
        return real_open(path, flags, *a)
    monkeypatch.setattr(clock_lock.os, "open", open_)
    with clock_lock.held("test") as got:
        assert got is True


def test_undone_server_step_guards(tmp_path, monkeypatch):
    # Review of b08036f: the guards had no tests (steps of a minute or less, older than 3 days,
    # negative steps)
    import json
    from tools import clock_lock
    monkeypatch.setattr(clock_lock, "SERVER_STEP", str(tmp_path / "step.json"))
    monkeypatch.setattr(clock_lock.time, "time", lambda: 2_000_000_000.0)

    def saved(step, true_age):
        # "t" read on the clock the step set, `step` off the time now
        (tmp_path / "step.json").write_text(json.dumps({"step": step, "t": 2_000_000_000 - true_age + step}))
    saved(60, 3600)
    assert clock_lock.undone_server_step(-60) is None
    saved(-7200, 3600)
    assert clock_lock.undone_server_step(7200) == -7200
    saved(-2 * 86400, 3.1 * 86400)
    assert clock_lock.undone_server_step(2 * 86400) is None
    saved(-2 * 86400, 2.9 * 86400)
    assert clock_lock.undone_server_step(2 * 86400) == -2 * 86400
