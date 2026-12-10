"""Pose levels (tools/pose_monitor.py), the GPS window (tools/gps_window.py) and
USB holders (tools/usb_power.py)."""
import json
import math
import os
import time
from unittest.mock import MagicMock, patch

import pytest

from tools import gps_window, pose_monitor as pm, usb_power
from tools.transmit_ip import apply_downlink_command, parse_downlink_frame

G0 = [0.0, 0.0, 9.81]
# The real functions, kept before conftest's autouse fixture stubs them per test
REAL_RUN_WINDOW = gps_window.run_window
REAL_RELEASE = usb_power.release


def _g(tilt_deg, noise=0.0):
    t = math.radians(tilt_deg + noise)
    return [9.81 * math.sin(t), 0.0, 9.81 * math.cos(t)]


def _samples(tilt_deg, spread=0.0, mag=0, q=(1.0, 0.0, 0.0, 0.0)):
    return [{"gravity": _g(tilt_deg, spread * (i / 4)), "quaternion": q, "calibration_status": (3, 3, 3, mag)}
            for i in range(5)]


def _with_reference():
    state = {}
    for _ in range(pm.REFERENCE_CAPTURES):
        r = pm.assess(_samples(0), state)
    assert r["note"] == "reference set" and state["level"] == pm.OK
    return state


def test_reference_needs_stable_captures():
    state = {}
    assert pm.assess(_samples(0), state)["level"] == pm.NO_REFERENCE
    assert pm.assess(_samples(2), state)["level"] == pm.NO_REFERENCE      # not stable yet
    pm.assess(_samples(2), state)
    assert pm.assess(_samples(2), state)["level"] == pm.OK                 # 3 stable in a row


def test_small_noise_stays_ok():
    state = _with_reference()
    for _ in range(10):
        assert pm.assess(_samples(0.6), state)["level"] == pm.OK


def test_one_degree_needs_three_captures_in_a_row():
    state = _with_reference()
    assert pm.assess(_samples(1.2), state)["level"] == pm.OK
    assert pm.assess(_samples(1.2), state)["level"] == pm.OK
    assert pm.assess(_samples(0.2), state)["level"] == pm.OK              # the run is broken
    for _ in range(2):
        pm.assess(_samples(1.2), state)
    assert pm.assess(_samples(1.2), state)["level"] == pm.GEOREF


def test_a_single_glitch_raises_nothing():
    state = _with_reference()
    assert pm.assess(_samples(12), state)["level"] == pm.OK               # one reading 12 deg off
    assert pm.assess(_samples(0.1), state)["level"] == pm.OK


def test_knock_needs_two_captures_and_asks_for_a_gps_fix():
    state = _with_reference()
    assert pm.assess(_samples(12), state)["level"] == pm.OK
    assert pm.assess(_samples(12), state)["level"] == pm.KNOCKED
    assert state["gps_wakes"] == 1


def test_bench_drift_is_not_a_knock():
    # 005 on the bench, 2026-10-28: 8 deg of tilt for hours
    state = _with_reference()
    for _ in range(5):
        pm.assess(_samples(8), state)
    assert state["level"] == pm.GEOREF and not state.get("gps_wakes")


def test_removal_is_immediate():
    state = _with_reference()
    r = pm.assess(_samples(25), state)
    assert r["level"] == pm.REMOVED and state["gps_wakes"] == pm.GPS_WAKES_AFTER_REMOVED


def test_handling_spread_is_removal():
    state = _with_reference()
    assert pm.assess(_samples(0, spread=4), state)["level"] == pm.REMOVED


def test_gps_move_is_removal():
    state = _with_reference()
    assert pm.assess(_samples(0), state, gps_moved=True)["level"] == pm.REMOVED


def test_levels_are_sticky_until_reset(tmp_path):
    state = _with_reference()
    pm.assess(_samples(25), state)
    assert pm.assess(_samples(0), state)["level"] == pm.REMOVED


def test_heading_only_counts_with_full_magnetometer():
    state = {}
    q0 = (1.0, 0.0, 0.0, 0.0)
    for _ in range(3):
        pm.assess(_samples(0, mag=3, q=q0), state)
    turned = (math.cos(math.radians(2.5)), 0.0, 0.0, math.sin(math.radians(2.5)))   # 5 deg about z
    for _ in range(3):
        r = pm.assess(_samples(0, mag=3, q=turned), state)
    assert r["level"] == pm.GEOREF
    state2 = {}
    for _ in range(3):
        pm.assess(_samples(0, mag=1, q=q0), state2)
    for _ in range(3):
        r = pm.assess(_samples(0, mag=1, q=turned), state2)
    assert r["level"] == pm.OK and r["rotation"] is None


def _settled(tilt_deg, q, age=90.0, mag=0):
    """Readings with saved mag offsets loaded, `age` s after the fusion started."""
    return [dict(s, fusion_age_s=age, mag_offsets_loaded=True) for s in _samples(tilt_deg, mag=mag, q=q)]


def _yaw(deg):
    return (math.cos(math.radians(deg / 2)), 0.0, 0.0, math.sin(math.radians(deg / 2)))


def test_heading_counts_once_the_fusion_has_settled_with_offsets_loaded():
    # 006: the status register says mag 0 all deployment, but a minute in the heading is right
    state = {}
    for _ in range(3):
        pm.assess(_settled(0, _yaw(0)), state)
    assert state["reference"]["heading_ok"]
    for _ in range(3):
        r = pm.assess(_settled(0, _yaw(5)), state)
    assert r["level"] == pm.GEOREF and r["rotation"] == pytest.approx(5, abs=0.01)


def test_start_up_headings_are_not_compared():
    # a few seconds after start-up the heading can be ~130 deg off: it must not read as a knock
    state = {}
    for _ in range(3):
        pm.assess(_settled(0, _yaw(0)), state)
    for _ in range(4):
        r = pm.assess(_settled(0, _yaw(130), age=5.0), state)
    assert r["level"] == pm.OK and r["rotation"] is None
    no_offsets = [dict(s, mag_offsets_loaded=False) for s in _settled(0, _yaw(130))]
    for _ in range(4):
        r = pm.assess(no_offsets, state)
    assert r["level"] == pm.OK and r["rotation"] is None


def test_a_reference_without_heading_takes_the_first_trusted_one():
    state = {}
    for _ in range(3):
        pm.assess(_settled(0, _yaw(0), age=5.0), state)        # adopted a few seconds after start-up
    assert not state["reference"]["heading_ok"]
    r = pm.assess(_settled(0, _yaw(40)), state)               # first settled reading: becomes the heading
    assert r["rotation"] == pytest.approx(0, abs=0.01) and state["reference"]["heading_ok"]
    for _ in range(2):
        r = pm.assess(_settled(0, _yaw(40 + 30)), state)
    assert r["level"] == pm.KNOCKED


def test_an_old_state_with_mag_full_false_takes_a_heading():
    state = {"level": pm.OK, "reference": {"gravity": G0, "quaternion": [1.0, 0, 0, 0], "mag_full": False}}
    pm.assess(_settled(0, _yaw(90)), state)
    assert state["reference"]["heading_ok"] and state["reference"]["quaternion"] == list(_yaw(90))


def test_garbled_readings_are_dropped():
    state = _with_reference()
    garbled = _samples(0)
    garbled[2] = dict(garbled[2], gravity=[1.76, -4.28, -319.04])     # 006, 2026-11-01
    r = pm.assess(garbled, state)
    assert r["level"] == pm.OK and r["tilt"] == pytest.approx(0, abs=0.01)
    all_bad = [dict(s, gravity=[1.75, 323.19, 8.53]) for s in _samples(0)]
    r = pm.assess(all_bad, state)
    assert r["level"] == pm.OK and r["note"] == "IMU readings garbled"


def test_check_reads_once_per_capture_and_reset(tmp_path):
    path = str(tmp_path / "pose.json")
    for i in range(3):
        pm.check(f"cap{i}", path=path, samples=_samples(0))
    first = pm.check("cap9", path=path, samples=_samples(0))
    assert pm.check("cap9", path=path, samples=_samples(40)) is first     # same capture: same result
    pm.reset(path=path)
    assert pm._load(path)["level"] == pm.NO_REFERENCE


def test_fields():
    assert pm.fields({"level": 1, "tilt": 1.234}) == {"pose_level": 1, "pose_tilt_tenths": 12}
    assert pm.fields({"level": 255, "tilt": None}) == {"pose_level": 255}


# ── GPS window ───────────────────────────────────────────────────────────────

@pytest.fixture
def cache(monkeypatch):
    from tools import get_gps
    entry = {}
    monkeypatch.setattr(get_gps, "_read_cache", lambda: dict(entry) if entry else None)
    monkeypatch.setattr(gps_window, "_interval_h", lambda: 24)
    return entry


def test_due_reasons(cache):
    assert gps_window.reasons() == ["no fix yet"]
    cache.update(gps_lat=1.0, gps_lon=2.0, fix_time=time.time() - 3600)
    assert gps_window.reasons() == []
    assert gps_window.reasons(requested=True) == ["requested by the server"]
    assert gps_window.reasons(pose_wake=True) == ["knocked or removed"]
    cache["fix_time"] = time.time() - 25 * 3600
    assert gps_window.reasons()[0].startswith("last fix 25 h ago")


def test_a_fix_in_the_future_means_the_clock_is_wrong(cache, monkeypatch):
    # 010, 2026-12-09: the RTC lost a day, so the last fix (and the last try)
    # looked hours old or in the future, and no window ran until the server's
    # correction got through. A fix more than the slack ahead of the clock is due
    monkeypatch.setattr(gps_window, "last_attempt", lambda path=None: time.time() + 22 * 3600)
    cache.update(gps_lat=1.0, gps_lon=2.0, fix_time=time.time() + 22 * 3600)
    assert gps_window.reasons() == ["last fix is in the future (clock wrong?)"]
    # A small backward step after a fix (a clock correction) isn't a wrong clock
    monkeypatch.setattr(gps_window, "last_attempt", lambda path=None: time.time() + 60)
    cache["fix_time"] = time.time() + 60
    assert gps_window.reasons() == []


def test_future_fix_slack_boundary(cache, monkeypatch):
    now = 2_000_000_000.0
    monkeypatch.setattr(gps_window, "last_attempt", lambda path=None: now + 400)
    cache.update(gps_lat=1.0, gps_lon=2.0, fix_time=now + 299)
    assert gps_window.reasons(now=now) == []
    cache["fix_time"] = now + 301
    assert gps_window.reasons(now=now) == ["last fix is in the future (clock wrong?)"]


@pytest.mark.parametrize("source,offset,applied", [
    ("server", 0.6, False), ("server", 60, False), ("server", 3600, True), ("server", -86400, True),
    ("lora", 5, True), ("", 5, True), ("network", 3600, False), ("gps", 3600, False)])
def test_gps_overrides_the_server_only_when_far_off(monkeypatch, tmp_path, source, offset, applied):
    (tmp_path / "src").write_text(source)
    monkeypatch.setattr(gps_window, "TIME_SOURCE", str(tmp_path / "src"))
    now = 2_000_000_000.0
    from datetime import datetime, timezone
    packet = MagicMock(time=datetime.fromtimestamp(now + offset, timezone.utc).isoformat())
    with patch("tools.gps_window.time.time", return_value=now), \
         patch("tools.gps_window.time.monotonic", return_value=100.0), \
         patch("tools.gps_window.subprocess.run", return_value=MagicMock(returncode=0)) as run, \
         patch("tools.lora_time.log_event"):
        gps_window._set_clock_from(packet)       # (monotonic fixed: the 60 s boundary is exact)
    assert run.called == applied


def test_a_large_gps_step_re_arms_the_witty_pi(monkeypatch, tmp_path):
    from datetime import datetime, timezone
    from tools import ensure_next_wake
    (tmp_path / "src").write_text("")
    monkeypatch.setattr(gps_window, "TIME_SOURCE", str(tmp_path / "src"))
    steps = []
    monkeypatch.setattr(ensure_next_wake, "rearm_after_step", lambda off: steps.append(off))
    now = 2_000_000_000.0
    for off in (30, 86400):
        packet = MagicMock(time=datetime.fromtimestamp(now + off, timezone.utc).isoformat())
        with patch("tools.gps_window.time.time", return_value=now), \
             patch("tools.gps_window.subprocess.run", return_value=MagicMock(returncode=0)), \
             patch("tools.lora_time.log_event"):
            gps_window._set_clock_from(packet)
    assert steps == [pytest.approx(86400)]                        # 30 s: alarms fine


def test_window_holds_usb_only_while_it_runs(monkeypatch):
    monkeypatch.setattr(gps_window, "run_window", REAL_RUN_WINDOW)
    calls = []
    monkeypatch.setattr(usb_power, "acquire", lambda n: calls.append(("on", n)) or True)
    monkeypatch.setattr(usb_power, "release", lambda n: calls.append(("off", n)) or True)
    monkeypatch.setattr(usb_power, "wait_for", lambda *a: True)
    monkeypatch.setattr(gps_window, "_wait_for_fix", lambda t: {"location": {"gps_lat": 1.0, "gps_lon": 2.0},
                                                                  "packet": MagicMock(time=None)})
    assert gps_window.run_window(["test"])
    assert calls == [("on", "gps"), ("off", "gps")]


def test_window_runs_once_per_boot(monkeypatch, tmp_path, cache):
    monkeypatch.setattr(gps_window, "BOOT_MARK", str(tmp_path / "mark"))
    monkeypatch.setattr(gps_window, "REQUEST_FILE", str(tmp_path / "req.json"))
    ran = []
    monkeypatch.setattr(gps_window, "run_window", lambda why, **kw: ran.append(why) or True)
    with patch("tools.pose_monitor.take_gps_wake", return_value=False):
        assert gps_window.start_if_due(background=False) == ["no fix yet"]
        assert gps_window.start_if_due(background=False) is None
    assert len(ran) == 1


def test_gps_skips_gpsd_with_the_modem_off(monkeypatch):
    from tools import get_gps
    monkeypatch.setattr(get_gps, "GNSS_DEVICE", "/nonexistent/ttyUSB1")
    monkeypatch.setattr(get_gps, "_ensure_connected", MagicMock(side_effect=AssertionError("asked gpsd")))
    monkeypatch.setattr(get_gps, "cached_fix", lambda: ({"gps_lat": 1.0, "gps_lon": 2.0}, 7200.0))
    loc, packet = get_gps.get_location_with_retry()
    assert loc["gps_lat"] == 1.0 and packet is None and get_gps.last_fix["source"] == "cached"


# ── USB holders ──────────────────────────────────────────────────────────────

def test_last_release_turns_usb_off(monkeypatch, tmp_path):
    monkeypatch.setattr(usb_power, "HOLDERS_DIR", str(tmp_path / "usb"))
    monkeypatch.setattr(usb_power, "release", REAL_RELEASE)
    switched = []
    monkeypatch.setattr(usb_power, "_switch", lambda a: switched.append(a) or True)
    usb_power.acquire("gps")
    usb_power.acquire("cellular")
    assert switched == ["on", "on"]                 # every acquire switches (#380)
    assert usb_power.release("gps") is False        # cellular still holds it
    assert usb_power.release("cellular") is True
    assert switched == ["on", "on", "off"]


# ── downlinks ────────────────────────────────────────────────────────────────

def test_gps_fix_and_pose_reset_downlinks(monkeypatch):
    with patch("tools.gps_window.request") as req, patch("tools.pose_monitor.reset") as reset:
        parts = parse_downlink_frame(bytes.fromhex("1999199a"))
        out = apply_downlink_command({"parts": parts}, set_param_fn=lambda k, v: None)
    req.assert_called_once()
    reset.assert_called_once()
    assert out["applied"] == ["gps_fix_requested", "pose_reference_reset"] and not out["skipped"]


def test_a_holder_whose_process_ended_does_not_keep_usb_on(monkeypatch, tmp_path):
    monkeypatch.setattr(usb_power, "HOLDERS_DIR", str(tmp_path / "usb"))
    monkeypatch.setattr(usb_power, "release", REAL_RELEASE)
    switched = []
    monkeypatch.setattr(usb_power, "_switch", lambda a: switched.append(a) or True)
    (tmp_path / "usb").mkdir()
    (tmp_path / "usb" / "audio").write_text("999999999")      # a pid that can't exist
    usb_power.acquire("gps")
    assert usb_power.holders() == ["gps"]
    assert usb_power.release("gps") is True and switched[-1] == "off"


# ── Once a day, as long as the wake allows (2026-10-28) ──

def test_a_failed_try_waits_a_day(cache, monkeypatch):
    now = time.time()
    cache.update(gps_lat=1.0, gps_lon=2.0, fix_time=now - 30 * 3600)
    assert gps_window.reasons(now=now)
    gps_window._record_attempt(now - 3600)                       # tried (and failed) an hour ago
    assert gps_window.reasons(now=now) == []
    assert gps_window.reasons(now=now, pose_wake=True) == ["knocked or removed"]
    assert gps_window.reasons(now=now, requested=True) == ["requested by the server"]
    assert gps_window.reasons(now=now + 22.8 * 3600)             # 23.8 h after the try: due again
    gps_window._record_attempt(now + 3600)                       # a try "in the future": clock was wrong
    assert gps_window.reasons(now=now)


def test_the_daily_try_does_not_drift_to_the_second_capture(cache):
    # 006: yesterday's fix came at 10:56, so 10:55 today was 1 min short of 24 h
    now = time.time()
    cache.update(gps_lat=1.0, gps_lon=2.0, fix_time=now - (24 * 3600 - 60))
    gps_window._record_attempt(now - (24 * 3600 - 90))
    assert gps_window.reasons(now=now)


def test_the_daily_try_does_not_creep_to_the_wake_before(cache):
    # hourly wakes: the wake an hour earlier is 23 h after yesterday's try
    now = time.time()
    cache.update(gps_lat=1.0, gps_lon=2.0, fix_time=now - 23 * 3600 - 5)
    gps_window._record_attempt(now - 23 * 3600 - 5)
    assert gps_window.reasons(now=now) == []


def test_window_length_follows_the_wake():
    assert gps_window.window_s(uptime_s=25, awake_min=10) == gps_window.FIX_TIMEOUT_S
    assert gps_window.window_s(uptime_s=25, awake_min=5) == 5 * 60 - gps_window.SHUTDOWN_MARGIN_S - 25
    assert gps_window.window_s(uptime_s=290, awake_min=5) == 0
    assert gps_window.window_s(uptime_s=3600, awake_min=5) == gps_window.FIX_TIMEOUT_S  # always on


def test_too_little_wake_left_keeps_the_request(monkeypatch, cache):
    monkeypatch.setattr(gps_window, "_uptime_s", lambda: 280.0)
    monkeypatch.setattr(gps_window, "window_s", lambda *a, **k: 10.0)
    gps_window.request()
    with patch("tools.pose_monitor.take_gps_wake", return_value=False) as take:
        assert gps_window.start_if_due(background=False) is None
        take.assert_not_called()
    assert os.path.exists(gps_window.REQUEST_FILE)
    assert gps_window.last_attempt() is None


def test_shutdown_waits_for_the_window(monkeypatch, cache):
    ran = []
    monkeypatch.setattr(gps_window, "run_window", lambda why, **kw: ran.append(kw["timeout_s"]) or True)
    with patch("tools.pose_monitor.take_gps_wake", return_value=False):
        assert gps_window.start_if_due(background=False) == ["no fix yet"]
    assert ran and gps_window.last_attempt() is not None
    assert gps_window.wait_until_done() is None                  # done: nothing to wait for

    with open(gps_window.BOOT_MARK, "w") as f:                    # a window still running
        json.dump({"at": 0, "deadline": 100.0}, f)
    clock = [50.0]

    def sleep(s):
        clock[0] += s
        if clock[0] >= 60:
            gps_window._mark({"done": True})
    assert gps_window.wait_until_done(now=lambda: clock[0], sleep=sleep) == "window ended"
    with open(gps_window.BOOT_MARK, "w") as f:                    # one that never says it's done
        json.dump({"at": 0, "deadline": 100.0}, f)
    clock[0] = 50.0
    assert gps_window.wait_until_done(now=lambda: clock[0], sleep=lambda s: clock.__setitem__(0, clock[0] + s)) \
        == "deadline passed"
    assert clock[0] >= 110
    os.unlink(gps_window.BOOT_MARK)
    assert gps_window.wait_until_done() is None                  # no window this boot


# ── Longer window, back-off after failures (2026-10-29) ──

def test_failures_are_counted_and_a_fix_resets_them(cache):
    now = time.time()
    for n in (1, 2):
        gps_window._record_attempt(now)
        gps_window._record_result(False)
        assert gps_window.failed_tries() == n
    gps_window._record_attempt(now)
    assert gps_window.failed_tries() == 2           # a new try keeps the count
    gps_window._record_result(True)
    assert gps_window.failed_tries() == 0


def test_after_three_failures_the_try_waits_three_days(cache):
    now = time.time()
    cache.update(gps_lat=1.0, gps_lon=2.0, fix_time=now - 5 * 24 * 3600)
    for _ in range(gps_window.BACKOFF_AFTER):
        gps_window._record_attempt(now)
        gps_window._record_result(False)
    assert gps_window.reasons(now=now + 24 * 3600) == []          # a day later: not yet
    assert gps_window.reasons(now=now + 71 * 3600) == []          # the hourly wake before: not yet
    assert gps_window.reasons(now=now + 72 * 3600)                # three days later: due
    assert gps_window.reasons(now=now + 3600, pose_wake=True) == ["knocked or removed"]


def test_two_failures_still_try_daily(cache):
    now = time.time()
    cache.update(gps_lat=1.0, gps_lon=2.0, fix_time=now - 5 * 24 * 3600)
    for _ in range(gps_window.BACKOFF_AFTER - 1):
        gps_window._record_attempt(now)
        gps_window._record_result(False)
    assert gps_window.reasons(now=now + 24 * 3600)


def test_the_window_result_is_recorded(cache, monkeypatch, tmp_path):
    monkeypatch.setattr(gps_window, "BOOT_MARK", str(tmp_path / "mark2"))
    monkeypatch.setattr(gps_window, "REQUEST_FILE", str(tmp_path / "req2.json"))
    monkeypatch.setattr(gps_window, "window_s", lambda: 400.0)
    monkeypatch.setattr(gps_window, "run_window", lambda why, **kw: False)
    with patch("tools.pose_monitor.take_gps_wake", return_value=False):
        assert gps_window.start_if_due(background=False) == ["no fix yet"]
    assert gps_window.failed_tries() == 1


def _start(monkeypatch, tmp_path, sleeping, knocked=False, requested=False):
    """start_if_due() on a wake that does or doesn't emergency-sleep; returns (reasons, windows run)."""
    monkeypatch.setattr(gps_window, "BOOT_MARK", str(tmp_path / "mark"))
    monkeypatch.setattr(gps_window, "REQUEST_FILE", str(tmp_path / "req.json"))
    ran = []
    monkeypatch.setattr(gps_window, "run_window", lambda why, **kw: ran.append(why) or True)
    if requested:
        gps_window.request()
    with patch("tools.emergency_sleep.expected", return_value=sleeping), \
            patch("tools.pose_monitor.take_gps_wake", return_value=knocked):
        return gps_window.start_if_due(background=False), ran


def test_an_emergency_sleep_wake_leaves_the_daily_fix_for_later(monkeypatch, tmp_path, cache):
    why, ran = _start(monkeypatch, tmp_path, sleeping=True)
    assert why is None and ran == []
    assert gps_window.last_attempt() is None          # still due at the next normal wake
    assert gps_window.reasons() == ["no fix yet"]


def test_a_normal_wake_still_takes_the_daily_fix(monkeypatch, tmp_path, cache):
    why, ran = _start(monkeypatch, tmp_path, sleeping=False)
    assert why == ["no fix yet"] and len(ran) == 1


def test_a_knock_on_an_emergency_sleep_wake_still_gets_a_fix(monkeypatch, tmp_path, cache):
    why, ran = _start(monkeypatch, tmp_path, sleeping=True, knocked=True)
    assert why == ["knocked or removed"] and len(ran) == 1


def test_a_server_request_on_an_emergency_sleep_wake_still_gets_a_fix(monkeypatch, tmp_path, cache):
    why, ran = _start(monkeypatch, tmp_path, sleeping=True, requested=True)
    assert why == ["requested by the server"] and len(ran) == 1


def test_a_gps_step_clears_a_refused_server_time(monkeypatch, tmp_path):
    # Review of 1d379aa: a refusal GPS had answered could still be "confirmed" at the next boot
    from datetime import datetime, timezone
    from tools import ensure_next_wake
    (tmp_path / "src").write_text("")
    monkeypatch.setattr(gps_window, "TIME_SOURCE", str(tmp_path / "src"))
    refused = tmp_path / "clock_refused.json"
    refused.write_text('{"boot": "b1", "offset": 90000.0}')
    monkeypatch.setattr(gps_window, "CLOCK_REFUSED", str(refused))
    monkeypatch.setattr(ensure_next_wake, "rearm_after_step", lambda off: None)
    now = 2_000_000_000.0
    packet = MagicMock(time=datetime.fromtimestamp(now + 3600, timezone.utc).isoformat())
    with patch("tools.gps_window.time.time", return_value=now), \
         patch("tools.gps_window.subprocess.run", return_value=MagicMock(returncode=0)), \
         patch("tools.lora_time.log_event"):
        gps_window._set_clock_from(packet)
    assert not refused.exists()


def test_a_fix_that_agrees_with_the_clock_clears_a_refused_server_time(monkeypatch, tmp_path):
    # PR #424 review: the refusal outlived a fix that agreed with the clock, so a wrong server's
    # same offset was applied at the next boot by the second-boot rule
    from datetime import datetime, timezone
    (tmp_path / "src").write_text("")
    monkeypatch.setattr(gps_window, "TIME_SOURCE", str(tmp_path / "src"))
    refused = tmp_path / "clock_refused.json"
    refused.write_text('{"boot": "b1", "offset": 90000.0, "t": 2000000000}')
    monkeypatch.setattr(gps_window, "CLOCK_REFUSED", str(refused))
    now = 2_000_000_000.0
    packet = MagicMock(time=datetime.fromtimestamp(now + 0.5, timezone.utc).isoformat())
    with patch("tools.gps_window.time.time", return_value=now), \
         patch("tools.gps_window.subprocess.run", return_value=MagicMock(returncode=0)) as run, \
         patch("tools.lora_time.log_event"):
        gps_window._set_clock_from(packet)
    assert not run.called          # the clock was right: nothing set
    assert not refused.exists()


def test_a_failed_gps_step_keeps_a_refused_server_time(monkeypatch, tmp_path):
    # Review of f29db70: the refusal was cleared before the step, so a failed step lost it and
    # a right server time 36 h off could no longer be confirmed at the next boot
    from datetime import datetime, timezone
    (tmp_path / "src").write_text("")
    monkeypatch.setattr(gps_window, "TIME_SOURCE", str(tmp_path / "src"))
    refused = tmp_path / "clock_refused.json"
    refused.write_text('{"boot": "b1", "offset": 129600.0, "t": 2000000000}')
    monkeypatch.setattr(gps_window, "CLOCK_REFUSED", str(refused))
    now = 2_000_000_000.0
    packet = MagicMock(time=datetime.fromtimestamp(now + 129600, timezone.utc).isoformat())
    with patch("tools.gps_window.time.time", return_value=now), \
         patch("tools.gps_window.subprocess.run", return_value=MagicMock(returncode=1, stderr="no")) as run, \
         patch("tools.lora_time.log_event"):
        gps_window._set_clock_from(packet)
    assert run.called and refused.exists()


def test_a_gps_step_that_times_out_keeps_a_refused_server_time(monkeypatch, tmp_path):
    # Review of 83dea2e: the raising path (helper timeout) was not pinned by a test
    import subprocess
    from datetime import datetime, timezone
    (tmp_path / "src").write_text("")
    monkeypatch.setattr(gps_window, "TIME_SOURCE", str(tmp_path / "src"))
    refused = tmp_path / "clock_refused.json"
    refused.write_text('{"boot": "b1", "offset": 129600.0, "t": 2000000000}')
    monkeypatch.setattr(gps_window, "CLOCK_REFUSED", str(refused))
    now = 2_000_000_000.0
    packet = MagicMock(time=datetime.fromtimestamp(now + 129600, timezone.utc).isoformat())
    with patch("tools.gps_window.time.time", return_value=now), \
         patch("tools.gps_window.subprocess.run", side_effect=subprocess.TimeoutExpired("doas", 15)) as run, \
         patch("tools.lora_time.log_event"):
        gps_window._set_clock_from(packet)
    assert run.called and refused.exists()


def _fix_against(monkeypatch, tmp_path, source, time_from, ahead):
    """A GPS fix `ahead` s off a clock set from `source` (network time from `time_from`)."""
    from datetime import datetime, timezone
    from tools import clock_lock
    (tmp_path / "src").write_text(source)
    monkeypatch.setattr(gps_window, "TIME_SOURCE", str(tmp_path / "src"))
    if time_from is not None:
        (tmp_path / "from").write_text(time_from + "\n")
    monkeypatch.setattr(gps_window, "TIME_FROM", str(tmp_path / "from"))
    monkeypatch.setattr(clock_lock, "boot_id", lambda: "boot-1")
    from tools import ensure_next_wake
    monkeypatch.setattr(ensure_next_wake, "rearm_after_step", lambda off: None)
    now = 2_000_000_000.0
    packet = MagicMock(time=datetime.fromtimestamp(now + ahead, timezone.utc).isoformat())
    with patch("tools.gps_window.time.time", return_value=now), \
         patch("tools.gps_window.subprocess.run", return_value=MagicMock(returncode=0)) as run, \
         patch("tools.lora_time.log_event"):
        gps_window._set_clock_from(packet)
    return run.called, clock_lock.gps_agreed_this_boot()


def test_a_fix_far_off_network_time_from_our_server_wins(monkeypatch, tmp_path):
    # PR #424 review: after a wrong server step, network time asks the same server and agrees with
    # the wrong clock; GPS skipped it, so the clock could not recover
    assert _fix_against(monkeypatch, tmp_path, "network", "api", 25 * 3600) == (True, True)


def test_a_fix_that_steps_a_server_set_clock_back_overrules_its_offset(monkeypatch, tmp_path):
    # User 12-10 (PR #424 review): the next boots' same server time must not step it again
    from tools import clock_lock
    assert _fix_against(monkeypatch, tmp_path, "server", None, -2 * 86400) == (True, True)
    monkeypatch.setattr(clock_lock.time, "time", lambda: 2_000_000_000.0)
    assert clock_lock.vetoed(2 * 86400 + 30) and not clock_lock.vetoed(-2 * 86400)


def test_a_fix_that_agrees_turns_a_refused_server_offset_into_a_veto(monkeypatch, tmp_path):
    # Review of df7f5a9: else the next boots' second-boot rule could apply it if their fix is late
    from tools import clock_lock
    refused = tmp_path / "clock_refused.json"
    refused.write_text('{"boot": "boot-1", "offset": 90000.0, "t": 2000000000}')
    monkeypatch.setattr(gps_window, "CLOCK_REFUSED", str(refused))
    assert _fix_against(monkeypatch, tmp_path, "", None, 0.5) == (False, True)
    monkeypatch.setattr(clock_lock.time, "time", lambda: 2_000_000_000.0)
    assert clock_lock.vetoed(90000.0) and not refused.exists()


def test_a_refusal_from_an_earlier_boot_is_not_turned_into_a_veto(monkeypatch, tmp_path):
    # Review of c42d767: it may have been the clock's own error, corrected since (LoRa time)
    from tools import clock_lock
    refused = tmp_path / "clock_refused.json"
    refused.write_text('{"boot": "boot-0", "offset": 108000.0, "t": 2000000000}')
    monkeypatch.setattr(gps_window, "CLOCK_REFUSED", str(refused))
    assert _fix_against(monkeypatch, tmp_path, "", None, 0.5) == (False, True)
    monkeypatch.setattr(clock_lock.time, "time", lambda: 2_000_000_000.0)
    assert not clock_lock.vetoed(108000.0)


def test_a_fix_that_undoes_an_earlier_boots_server_step_vetoes_it(monkeypatch, tmp_path):
    # Review of clock-overrule: the RTC carried a wrong server step over a reboot (source "")
    from tools import clock_lock
    monkeypatch.setattr(clock_lock.time, "time", lambda: 2_000_000_000.0 + 7200 - 3600)
    clock_lock.save_server_step(7200)          # an hour ago, on the clock it set 2 h fast
    assert _fix_against(monkeypatch, tmp_path, "", None, -7200) == (True, True)
    monkeypatch.setattr(clock_lock.time, "time", lambda: 2_000_000_000.0)
    assert clock_lock.vetoed(7200)


def test_a_fix_that_does_not_undo_the_last_server_step_vetoes_nothing(monkeypatch, tmp_path):
    from tools import clock_lock
    monkeypatch.setattr(clock_lock.time, "time", lambda: 2_000_000_000.0)
    clock_lock.save_server_step(7200)
    assert _fix_against(monkeypatch, tmp_path, "", None, -3 * 3600) == (True, True)
    assert not clock_lock.vetoed(7200) and not clock_lock.vetoed(3 * 3600)


def test_a_fix_far_off_public_network_time_is_left(monkeypatch, tmp_path):
    assert _fix_against(monkeypatch, tmp_path, "network", "www.google.com", 25 * 3600) == (False, False)


def test_a_fix_far_off_network_time_of_unknown_origin_is_left(monkeypatch, tmp_path):
    assert _fix_against(monkeypatch, tmp_path, "network", None, 25 * 3600) == (False, False)


def test_a_fix_within_a_minute_of_network_time_from_our_server_agrees(monkeypatch, tmp_path):
    assert _fix_against(monkeypatch, tmp_path, "network", "api", 30) == (False, True)


def test_a_fix_that_agrees_with_the_clock_is_marked_for_this_boot(monkeypatch, tmp_path):
    assert _fix_against(monkeypatch, tmp_path, "", None, 0.5) == (False, True)


def test_a_fix_far_off_an_earlier_gps_step_is_left_unmarked(monkeypatch, tmp_path):
    assert _fix_against(monkeypatch, tmp_path, "gps", None, 25 * 3600) == (False, False)


def test_a_gps_step_waits_for_a_clock_step_in_progress(monkeypatch, tmp_path):
    # The server's step holds the lock; GPS reads the source only after it, and leaves a
    # server time that its fix agrees with
    import threading
    from datetime import datetime, timezone
    from tools import clock_lock
    src = tmp_path / "src"
    src.write_text("")
    monkeypatch.setattr(gps_window, "TIME_SOURCE", str(src))
    now = 2_000_000_000.0
    packet = MagicMock(time=datetime.fromtimestamp(now + 30, timezone.utc).isoformat())
    calls = []
    with patch("tools.gps_window.time.time", return_value=now), \
         patch("tools.gps_window.subprocess.run", side_effect=lambda *a, **k: calls.append(a) or MagicMock(returncode=0)), \
         patch("tools.lora_time.log_event"):
        with clock_lock.held():
            worker = threading.Thread(target=gps_window._set_clock_from, args=(packet,))
            worker.start()
            worker.join(0.5)
            assert worker.is_alive()
            src.write_text("server")               # the server's step finished meanwhile
        worker.join(5)
    assert calls == []


def test_a_fix_that_waited_for_the_lock_is_carried_forward(monkeypatch, tmp_path):
    # Review of 97996e7: the fix's time was applied as it was before the wait (up to 30 s old)
    import threading
    import time as real_time
    from datetime import datetime, timezone
    from tools import clock_lock, ensure_next_wake
    (tmp_path / "src").write_text("")
    monkeypatch.setattr(gps_window, "TIME_SOURCE", str(tmp_path / "src"))
    monkeypatch.setattr(ensure_next_wake, "rearm_after_step", lambda off: None)
    now = 2_000_000_000.0
    packet = MagicMock(time=datetime.fromtimestamp(now + 3600, timezone.utc).isoformat())
    calls = []
    with patch("tools.gps_window.time.time", return_value=now), \
         patch("tools.gps_window.subprocess.run", side_effect=lambda cmd, **k: calls.append(cmd) or MagicMock(returncode=0)), \
         patch("tools.lora_time.log_event"):
        with clock_lock.held():
            worker = threading.Thread(target=gps_window._set_clock_from, args=(packet,))
            worker.start()
            real_time.sleep(1.3)                   # the server's step holds the lock this long
        worker.join(5)
    assert calls and calls[0][-2] == str(int(now + 3601))      # the fix, 1.3 s later
