"""tools/usb_power.py: USB on through doas; holders shared between processes (#380)."""
import fcntl
import os
import threading
import time
from unittest.mock import MagicMock, patch

from tools import usb_power

#: A pid that can't exist (above the kernel's pid_max)
DEAD_PID = "999999999"


def test_turns_both_hubs_on_through_doas():
    with patch("tools.usb_power.subprocess.run", return_value=MagicMock(returncode=0)) as run:
        assert usb_power.usb_power_on() is True
    assert [c.args[0] for c in run.call_args_list] == [
        ["doas", "/usr/sbin/uhubctl", "-l", "1-1", "-a", "on"],
        ["doas", "/usr/sbin/uhubctl", "-l", "2", "-a", "on"],
    ]


def _record_switches(monkeypatch):
    switched = []
    monkeypatch.setattr(usb_power, "_switch", lambda a: switched.append(a) or True)
    monkeypatch.setattr("tools.cellular_usage.sample", lambda *a, **k: None)
    return switched


def test_acquire_switches_on_again_after_another_process_turned_usb_off(monkeypatch):
    """#380 part 2: no per-process "already on" short-cut. Another process's last
    release turned USB off; this process's next acquire must switch it on again."""
    switched = _record_switches(monkeypatch)
    assert usb_power.acquire("cellular") is True
    # Another process's last release() turns USB off here (and records it in
    # the shared marker): nothing in this process's memory sees it.
    usb_power._mark_on(False)
    switched.clear()
    assert usb_power.acquire("cellular") is True
    assert switched == ["on"]


def test_prune_turns_usb_off_when_only_a_dead_holder_is_left(monkeypatch):
    """#380 part 1: the last live holder released while another was live; that one
    then died without releasing. prune() finds no live holder and turns USB off."""
    switched = _record_switches(monkeypatch)
    usb_power.acquire("gps")
    with open(os.path.join(usb_power.HOLDERS_DIR, "audio"), "w") as f:
        f.write(DEAD_PID)
    os.unlink(os.path.join(usb_power.HOLDERS_DIR, "gps"))   # gps ended without release()
    switched.clear()
    assert usb_power.prune() is True
    assert switched == ["off"]
    assert usb_power.holders() == []
    assert usb_power.prune() is False      # already off: no second switch or sample
    assert switched == ["off"]


def test_prune_leaves_usb_on_for_a_live_holder(monkeypatch):
    switched = _record_switches(monkeypatch)
    usb_power.acquire("gps")
    switched.clear()
    assert usb_power.prune() is False
    assert switched == []


def test_prune_does_nothing_when_usb_was_never_turned_on(monkeypatch):
    switched = _record_switches(monkeypatch)
    assert usb_power.prune() is False
    assert switched == []


def test_prune_samples_cellular_usage_before_the_switch(monkeypatch):
    order = []
    monkeypatch.setattr(usb_power, "_switch", lambda a: order.append(a) or True)
    monkeypatch.setattr("tools.cellular_usage.sample", lambda *a, **k: order.append("sample"))
    usb_power.acquire("gps")
    os.unlink(os.path.join(usb_power.HOLDERS_DIR, "gps"))
    order.clear()
    assert usb_power.prune() is True
    assert order == ["sample", "off"]


def test_prune_never_raises(monkeypatch):
    monkeypatch.setattr(usb_power, "holders", MagicMock(side_effect=RuntimeError("boom")))
    assert usb_power.prune() is False


def test_release_waits_for_an_acquire_in_progress(monkeypatch):
    """A release that would turn USB off waits while another process holds the
    holders lock (an acquire writing its holder and switching on), then sees
    that holder and leaves USB on."""
    switched = _record_switches(monkeypatch)
    usb_power.acquire("gps")
    other = os.open(usb_power.HOLDERS_DIR + ".lock", os.O_RDWR)
    fcntl.flock(other, fcntl.LOCK_EX)      # the other process's acquire is under way
    result = {}
    t = threading.Thread(target=lambda: result.setdefault("off", usb_power.release("gps")))
    t.start()
    time.sleep(0.3)
    assert "off" not in result             # still waiting for the lock
    with open(os.path.join(usb_power.HOLDERS_DIR, "cellular"), "w") as f:
        f.write(str(os.getpid()))
    os.close(other)                        # its acquire is done
    t.join(5)
    assert result == {"off": False}
    assert "off" not in switched


def test_a_stuck_lock_holder_does_not_block_for_good(monkeypatch):
    switched = _record_switches(monkeypatch)
    monkeypatch.setattr(usb_power, "LOCK_WAIT_S", 0.3)
    os.makedirs(os.path.dirname(usb_power.HOLDERS_DIR), exist_ok=True)
    other = os.open(usb_power.HOLDERS_DIR + ".lock", os.O_CREAT | os.O_RDWR)
    fcntl.flock(other, fcntl.LOCK_EX)
    try:
        assert usb_power.acquire("gps") is True
    finally:
        os.close(other)
    assert switched == ["on"]


def test_lock_file_made_by_the_other_user_is_used_read_only(monkeypatch):
    """Root's remote session made the lock file and pi can't open it to write: a
    read-only descriptor locks just as well."""
    lock = usb_power.HOLDERS_DIR + ".lock"
    os.makedirs(os.path.dirname(lock), exist_ok=True)
    open(lock, "w").close()
    real_open = os.open
    lock_opens = []

    def no_write(path, flags, *a):
        if path == lock:
            lock_opens.append(flags)
            if flags & (os.O_RDWR | os.O_WRONLY):
                raise PermissionError(13, "Permission denied")
        return real_open(path, flags, *a)

    switched = _record_switches(monkeypatch)
    monkeypatch.setattr(usb_power.os, "open", no_write)
    assert usb_power.acquire("gps") is True
    assert lock_opens[-1] == os.O_RDONLY and switched == ["on"]


def test_missing_doas_rule_or_uhubctl_is_harmless():
    with patch("tools.usb_power.subprocess.run", return_value=MagicMock(returncode=1)):
        assert usb_power.usb_power_on() is False
    with patch("tools.usb_power.subprocess.run", side_effect=FileNotFoundError("doas")):
        assert usb_power.usb_power_on() is False


def test_wait_for(tmp_path):
    (tmp_path / "card0").touch()
    assert usb_power.wait_for(str(tmp_path / "card*"), 0) is True
    assert usb_power.wait_for(str(tmp_path / "nope*"), 0) is False


def test_root_switches_usb_without_doas(monkeypatch):
    """A root caller (field_setup.py under sudo): doas refuses root, so uhubctl runs directly."""
    monkeypatch.setattr(usb_power.os, "geteuid", lambda: 0)
    with patch("tools.usb_power.subprocess.run", return_value=MagicMock(returncode=0)) as run:
        assert usb_power.usb_power_on() is True
    assert [c.args[0] for c in run.call_args_list] == [
        ["/usr/sbin/uhubctl", "-l", "1-1", "-a", "on"],
        ["/usr/sbin/uhubctl", "-l", "2", "-a", "on"],
    ]


def test_off_is_recorded_in_a_marker_the_other_user_made(monkeypatch):
    """root's remote session turned USB on and made the marker; pi can't delete
    it in sticky /tmp, so the off state is written into it. A later prune()
    then neither switches nor samples again."""
    switched = _record_switches(monkeypatch)
    usb_power.acquire("gps")
    real_unlink = os.unlink
    monkeypatch.setattr(usb_power.os, "unlink",
                        lambda p: (_ for _ in ()).throw(PermissionError(1, "not owner"))
                        if p == usb_power._on_marker() else real_unlink(p))
    real_open = os.open
    monkeypatch.setattr(usb_power.os, "open",
                        lambda p, flags, *a: (_ for _ in ()).throw(PermissionError(13, "protected"))
                        if p == usb_power._on_marker() and flags & os.O_CREAT else real_open(p, flags, *a))
    assert usb_power.release("gps") is True
    switched.clear()
    assert usb_power.prune() is False
    assert switched == []


def test_a_holder_with_an_end_time_outlives_its_process(monkeypatch):
    """The remote session's holder is taken by a tick process that exits at once
    (remote-debug.service is a oneshot): it counts until its end time."""
    switched = _record_switches(monkeypatch)
    now = time.time()
    usb_power.acquire("remote-session", until=now + 600)
    with open(os.path.join(usb_power.HOLDERS_DIR, "remote-session")) as f:
        assert f.read() == f"until {now + 600:.0f}"
    usb_power.acquire("gps")
    assert usb_power.release("gps") is False       # the session still holds it
    assert usb_power.holders() == ["remote-session"]
    monkeypatch.setattr(usb_power.time, "time", lambda: now + 601)
    assert usb_power.holders() == []                # lapsed
    switched.clear()
    assert usb_power.prune() is True and switched == ["off"]


def test_extend_moves_the_end_time_without_switching(monkeypatch):
    switched = _record_switches(monkeypatch)
    now = time.time()
    assert usb_power.extend("remote-session", now + 60) is False   # not held: nothing
    assert usb_power.holders() == []
    usb_power.acquire("remote-session", until=now - 1)
    switched.clear()
    assert usb_power.extend("remote-session", now + 600) is True
    assert usb_power.holders() == ["remote-session"] and switched == []


def test_the_same_holder_again_does_not_switch_while_usb_is_on(monkeypatch):
    """acquire("audio") runs every iteration: no uhubctl while nobody turned USB
    off; after another process's last release it switches again."""
    switched = _record_switches(monkeypatch)
    usb_power.acquire("audio")
    usb_power.acquire("audio")
    assert switched == ["on"]
    usb_power._mark_on(False)        # another process's last release
    usb_power.acquire("audio")
    assert switched == ["on", "on"]
