"""tools/wake_gate.py: a wake starts only the captures it needs (#354, #359)."""
import json

from tools import wake_gate
from tools.lock_utils import CellularUsers


def _gate(tmp_path, **cfg):
    path = str(tmp_path / "gate.json")
    base = {"shutdown_iteration_limit": 2}
    base.update(cfg)
    kw = dict(path=path, boot_id="boot-a", read_config=lambda: base)
    return path, kw


def _starts(n, kw):
    return [wake_gate.start(**kw)[0] for _ in range(n)]


def test_starts_the_limit_then_skips(tmp_path):
    path, kw = _gate(tmp_path)
    wake_gate.reset(path=path, boot_id="boot-a", read_config=kw["read_config"])
    assert _starts(4, kw) == [True, True, False, False]


def test_skip_marker():
    assert wake_gate.is_skip(wake_gate.SKIP)
    assert not wake_gate.is_skip("/home/pi/SU-WaterCam/images/20261202-080000")
    assert not wake_gate.is_skip(None) and not wake_gate.is_skip({"skip": True})


def test_emergency_and_auto_shutdown_off_always_capture(tmp_path):
    for cfg in ({"emergency_mode": True}, {"auto_shutdown_enabled": False}):
        path, kw = _gate(tmp_path, **cfg)
        wake_gate.reset(path=path, boot_id="boot-a", read_config=kw["read_config"])
        assert _starts(5, kw) == [True] * 5


def test_allow_one_more_after_a_kept_awake_iteration(tmp_path):
    path, kw = _gate(tmp_path)
    wake_gate.reset(path=path, boot_id="boot-a", read_config=kw["read_config"])
    assert _starts(3, kw) == [True, True, False]
    wake_gate.allow_one_more(**kw)            # iteration 2 kept awake (remote session)
    wake_gate.allow_one_more(**kw)            # asked twice: still only one more
    assert _starts(2, kw) == [True, False]


def test_restart_within_a_boot_starts_only_the_owed_captures(tmp_path):
    path, kw = _gate(tmp_path, iteration_count=1)
    wake_gate.reset(path=path, boot_id="boot-a", read_config=kw["read_config"])
    assert _starts(2, kw) == [True, False]
    # already at the limit (a failed shutdown): one more, whose shutdown check runs again
    path, kw = _gate(tmp_path, iteration_count=2)
    wake_gate.reset(path=path, boot_id="boot-a", read_config=kw["read_config"])
    assert _starts(2, kw) == [True, False]


def test_a_stuck_capture_lets_one_more_start(tmp_path):
    path, kw = _gate(tmp_path, shutdown_iteration_limit=3)
    wake_gate.reset(path=path, boot_id="boot-a", read_config=kw["read_config"])
    t = [1000.0]
    clock = lambda: t[0]                                       # noqa: E731
    assert [wake_gate.start(clock=clock, **kw)[0] for _ in range(3)] == [True] * 3
    wake_gate.arrived(path=path, boot_id="boot-a", clock=clock)
    wake_gate.arrived(path=path, boot_id="boot-a", clock=clock)  # capture 3 hangs
    t[0] += wake_gate.STUCK_S - 1
    assert wake_gate.start(clock=clock, **kw)[0] is False
    t[0] += 1
    capture, why = wake_gate.start(clock=clock, **kw)
    assert capture and "shut down" in why
    assert wake_gate.start(clock=clock, **kw)[0] is False      # one at a time


def test_waiting_after_every_capture_finished_is_not_stuck(tmp_path):
    path, kw = _gate(tmp_path)
    wake_gate.reset(path=path, boot_id="boot-a", read_config=kw["read_config"])
    t = [1000.0]
    clock = lambda: t[0]                                       # noqa: E731
    for _ in range(2):
        wake_gate.start(clock=clock, **kw)
        wake_gate.arrived(path=path, boot_id="boot-a", clock=clock)
    t[0] += 3600                                               # the GPS window wait
    assert wake_gate.start(clock=clock, **kw)[0] is False


def test_an_earlier_versions_state_is_not_stuck_at_once(tmp_path):
    path, kw = _gate(tmp_path)
    with open(path, "w") as f:      # no "last": written before the stuck check existed
        json.dump({"boot_id": "boot-a", "base": 0, "started": 2, "arrived": 1, "extra": 0}, f)
    t = [5000.0]
    clock = lambda: t[0]                                       # noqa: E731
    assert wake_gate.start(clock=clock, **kw)[0] is False
    t[0] += wake_gate.STUCK_S
    assert wake_gate.start(clock=clock, **kw)[0] is True


def test_arrival_after_a_lost_state_counts_from_iteration_count(tmp_path):
    path, kw = _gate(tmp_path, iteration_count=2)              # the file vanished at the limit
    wake_gate.arrived(path=path, boot_id="boot-a", read_config=kw["read_config"])
    assert wake_gate.start(**kw)[0] is True                     # at least one, as after a restart
    assert wake_gate.start(**kw)[0] is False


def test_lost_state_counts_from_iteration_count(tmp_path):
    path, kw = _gate(tmp_path, iteration_count=1)              # no reset: the file vanished
    assert _starts(2, kw) == [True, False]


def test_state_from_another_boot_counts_as_empty(tmp_path):
    path, kw = _gate(tmp_path)
    with open(path, "w") as f:
        json.dump({"boot_id": "boot-old", "base": 0, "started": 9, "arrived": 9, "extra": 0}, f)
    assert _starts(3, kw) == [True, True, False]


def test_unreadable_state_or_config_lets_the_capture_go_ahead(tmp_path):
    path, kw = _gate(tmp_path)
    with open(path, "w") as f:
        f.write("{not json")
    assert wake_gate.start(**kw)[0] is True

    def broken():
        raise OSError("no config")
    assert wake_gate.start(path=path, boot_id="boot-a", read_config=broken)[0] is True


def test_more_uploads_expected(tmp_path):
    path, kw = _gate(tmp_path)
    wake_gate.reset(path=path, boot_id="boot-a", read_config=kw["read_config"])
    _starts(2, kw)
    assert wake_gate.more_uploads_expected(**kw) is True     # iteration 1's upload
    wake_gate.arrived(path=path, boot_id="boot-a")
    assert wake_gate.more_uploads_expected(**kw) is False    # iteration 2's upload is the last
    path, kw = _gate(tmp_path, emergency_mode=True)
    assert wake_gate.more_uploads_expected(**kw) is False    # sleeps between captures


def test_count_upload_last_without_waiting_for_shutdown(tmp_path):
    path, kw = _gate(tmp_path)
    wake_gate.reset(path=path, boot_id="boot-a", read_config=kw["read_config"])
    _starts(2, kw)
    assert wake_gate.count_upload(**kw) is False     # iteration 1's upload
    # iteration 1's call_shutdown hasn't run yet (slow upload): still the last
    assert wake_gate.count_upload(**kw) is True
    path, kw = _gate(tmp_path, emergency_mode=True)
    assert wake_gate.count_upload(**kw) is True      # open gate: every upload is the last


def test_limit_one_never_keeps_cellular_up(tmp_path):
    path, kw = _gate(tmp_path, shutdown_iteration_limit=1)
    wake_gate.reset(path=path, boot_id="boot-a", read_config=kw["read_config"])
    assert _starts(2, kw) == [True, False]
    assert wake_gate.more_uploads_expected(**kw) is False


def test_leave_keep_up_leaves_the_teardown_owed(tmp_path):
    kw = dict(lock_path=str(tmp_path / "users.lock"), owed_path=str(tmp_path / "owed"))
    first, second = CellularUsers(**kw), CellularUsers(**kw)
    first.join()
    first.leave_keep_up(started=True)           # iteration 1 brought it up, keeps it up
    assert (tmp_path / "owed").exists()
    down = []
    second.join()                               # iteration 2 used it, is the last
    assert second.leave(False, teardown=lambda: down.append(1)) is True
    assert down == [1] and not (tmp_path / "owed").exists()


def test_take_down_owed_cellular(tmp_path, monkeypatch):
    from tools import lock_utils, transmit_ip
    monkeypatch.setattr(lock_utils, "CELLULAR_USERS_LOCK", str(tmp_path / "users.lock"))
    monkeypatch.setattr(lock_utils, "CELLULAR_TEARDOWN_OWED", str(tmp_path / "owed"))
    downs = []
    monkeypatch.setattr(transmit_ip, "cellular_down", lambda c: downs.append(c))
    assert transmit_ip.take_down_owed_cellular("Quectel") is False   # nothing owed
    (tmp_path / "owed").write_text("")
    assert transmit_ip.take_down_owed_cellular("Quectel") is True
    assert downs == ["Quectel"] and not (tmp_path / "owed").exists()
    assert transmit_ip.take_down_owed_cellular("") is False


# --- in the graph (ticktalk_main) -------------------------------------------------------

def test_get_time_returns_skip_without_a_directory(tmp_path, monkeypatch):
    from test_capture_quality import _plain_get_time
    monkeypatch.setenv("WATERCAM_REPO", str(tmp_path))
    monkeypatch.setattr(wake_gate, "start", lambda: (False, "this wake's 2 capture(s) have started"))
    assert _plain_get_time()(None) == wake_gate.SKIP
    assert not (tmp_path / "images").exists()


def test_skipped_iteration_passes_through_without_work(tmp_path):
    import ticktalk_main as tm
    import tt_take_photos as tp
    S = wake_gate.SKIP
    assert tp.take_two_photos.__wrapped__(None, S) is None
    assert tp.flir.__wrapped__(S) is None
    assert tm.coregistration.__wrapped__(S, None, None) == S
    assert tm.segformer.__wrapped__(S, S) == S
    assert tm.compress_bitmap.__wrapped__(S) == S
    assert tm.lora_token_with_tracker.__wrapped__(S, {}, S) == S
    out = tm.ip_uplink_transmit.__wrapped__(S, {}, S)
    assert out["skip"] is True and out["success"] is False


def test_call_shutdown_neither_counts_nor_waits_for_a_skipped_iteration():
    from unittest.mock import MagicMock, patch
    import ticktalk_main as tm
    mgr = MagicMock()
    with patch("tools.lora_runtime_integration.get_runtime_manager", return_value=mgr):
        assert tm.call_shutdown.__wrapped__({"status": "skipped", "skip": True, "success": False}) == "skipped"
    mgr.atomic_increment_iteration_count.assert_not_called()


def _mgr(count, limit=2):
    from unittest.mock import MagicMock
    mgr = MagicMock()
    mgr.atomic_increment_iteration_count.return_value = {
        "iteration_count": count, "auto_shutdown_enabled": True,
        "shutdown_iteration_limit": limit, "emergency_mode": False}
    return mgr


def test_kept_awake_at_the_limit_lets_one_more_start():
    from unittest.mock import patch
    import ticktalk_main as tm
    calls = []
    with patch("tools.lora_runtime_integration.get_runtime_manager", return_value=_mgr(2)), \
         patch("tools.last_downlink_check.check", return_value={"keep_awake": True, "why": "remote session"}), \
         patch.object(wake_gate, "allow_one_more", lambda: calls.append(1)):
        assert tm.call_shutdown.__wrapped__({"status": "ok"}) == "kept_awake_by_downlink"
    assert calls == [1]


def test_shutdown_takes_owed_cellular_down_before_the_gps_wait():
    from unittest.mock import patch
    import ticktalk_main as tm
    order = []
    with patch("tools.lora_runtime_integration.get_runtime_manager", return_value=_mgr(2)), \
         patch("tools.last_downlink_check.check", return_value={}), \
         patch("tools.transmit_ip.take_down_owed_cellular", side_effect=lambda c: order.append("down") or True), \
         patch("tools.gps_window.wait_until_done", side_effect=lambda: order.append("gps") or None), \
         patch("subprocess.call", return_value=0):
        try:
            tm.call_shutdown.__wrapped__({"status": "ok"})
        except SystemExit as e:
            assert e.code == 0
    assert order == ["down", "gps"]


def test_a_failed_count_is_not_an_arrival():
    from unittest.mock import patch
    import ticktalk_main as tm
    calls = []
    with patch("tools.lora_runtime_integration.get_runtime_manager", side_effect=RuntimeError("busy")), \
         patch.object(wake_gate, "arrived", lambda: calls.append(1)):
        tm.call_shutdown.__wrapped__({"status": "ok"})
    assert calls == []
