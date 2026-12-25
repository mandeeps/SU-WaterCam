"""tools/field_setup.py: the guided field installation, against fake commands.

Nothing here touches a real unit: every command goes through a fake runner,
which answers by command and records what was run, so the tests can check that
a dry run changes nothing and that each step makes exactly the changes it says.
"""
import json
import os
import re
import subprocess
import sys

import pytest
from PIL import Image

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools"))
import field_setup as cli  # noqa: E402
import field_setup_steps as fs  # noqa: E402

#: Commands that change the unit. None may run in a dry run.
MUTATING = ("sudo", "set_parameter", "--reset", "--rejoin", "--set-from-latest", "connection modify",
            "connection up", "connection down", "--save-correction", "--mode calibrate", "systemd-run",
            "last_downlink_check", "flood_baseline.py --set", "i2cset", "save_parameters", "set_shutdown_at")


class FakeRunner:
    """Answers commands by the first matching rule: (substring, stdout, returncode)."""

    def __init__(self, rules=(), default=("", 0)):
        self.rules = list(rules)
        self.default = default
        self.calls = []

    def __call__(self, argv, **kw):
        cmd = " ".join(str(a) for a in argv)
        self.calls.append(cmd)
        for sub, out, rc in self.rules:
            if sub in cmd:
                out = out(argv) if callable(out) else out
                return subprocess.CompletedProcess(argv, rc, out, "")
        return subprocess.CompletedProcess(argv, self.default[1], self.default[0], "")

    def ran(self, sub):
        return [c for c in self.calls if sub in c]


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(fs, "SESSIONS_DIR", str(tmp_path / "field_setup"))
    repo = tmp_path / "repo"
    (repo / "config").mkdir(parents=True)
    (repo / "runtime_config.json").write_text(json.dumps({"ip_upload": {"device_id": "watercam-099"}}))
    (repo / "config" / "camera_calibration.json").write_text(json.dumps(
        {"K": [[1, 0, 1], [0, 1, 1], [0, 0, 1]], "D": [[0, 0, 0, 0, 0]], "img_size": [2592, 1944]}))
    (repo / "bno055_calibration.json").write_text("{}")     # the bench IMU calibration
    monkeypatch.setattr(fs, "REPO", str(repo))
    monkeypatch.setattr(fs, "CONFIG", str(repo / "runtime_config.json"))
    monkeypatch.setattr(fs, "CALIBRATION", str(repo / "config" / "camera_calibration.json"))
    monkeypatch.setattr(fs, "HOLD_FLAG", str(tmp_path / "hold-awake"))
    monkeypatch.setattr(fs, "WITTYPI_LOG", str(tmp_path / "wittyPi.log"))
    monkeypatch.setattr(fs, "POWERLOG", str(tmp_path / "powerlog.csv"))
    monkeypatch.setattr(fs.time, "sleep", lambda s: None)
    # Never the real server: no clock comparison, and a transmitter that reaches nothing
    monkeypatch.setattr(fs, "clock_offset_s", lambda: 0.0)
    from tools import transmit_ip

    class NoServer:
        server_url, device_id = "", ""

        def is_reachable(self, *a, **k):
            return False

        def wait_reachable(self, *a, **k):
            return False

        def _auth_headers(self):
            return {}
    monkeypatch.setattr(transmit_ip, "IPTransmitter", NoServer)
    # The unit is in its wanted zone (tools/timezone_setting.py), read from files here
    from tools import timezone_setting as tz
    zoneinfo = tmp_path / "zoneinfo"
    for name in ("America/New_York", "America/Chicago", "Etc/UTC"):
        (zoneinfo / name).parent.mkdir(parents=True, exist_ok=True)
        (zoneinfo / name).write_text("TZif")
    (tmp_path / "localtime").symlink_to(zoneinfo / "America/New_York")
    (tmp_path / "timezone").write_text("America/New_York\n")
    monkeypatch.setattr(tz, "ZONEINFO", str(zoneinfo))
    monkeypatch.setattr(tz, "LOCALTIME", str(tmp_path / "localtime"))
    monkeypatch.setattr(tz, "WANTED_FILE", str(tmp_path / "timezone"))
    monkeypatch.setattr(fs, "WITTYPI_DIR", str(tmp_path / "wittypi"))
    return tmp_path


def ctx_for(answers, runner, dry_run=False, upload=False):
    ui = fs.ScriptedUI(answers)
    session = fs.Session.new(dry_run=dry_run)
    return fs.Context(ui, session, dry_run=dry_run, upload=upload, runner=runner), ui


NODE = [
    ("node_version.py", "software: v2026.11.1 (commit abcd1234)\n", 0),
    ("is-enabled ticktalk", "enabled\n", 0),
    ("is-active ticktalk", "inactive\n", 0),
    ("--active", "Pixel hotspot:802-11-wireless\ntailscale0:tun\n", 0),
    ("vcgencmd get_throttled", "throttled=0x0\n", 0),
    ("p.reading(p.REG_VOUT)", "4.96\n", 0),
    ("lora_health", json.dumps({"healthy": True, "margin_db": 9.5, "gateways": 2}) + "\n", 0),
]


# ── the record and the plumbing ─────────────────────────────────────────────

def test_session_resumes_the_latest_unfinished_real_session(env):
    done = fs.Session.new()
    done.data["finished"] = "x"
    done.save()
    fs.Session.new(dry_run=True)
    pending = fs.Session.new()
    pending.data["steps"]["start"] = {"status": "pass"}
    pending.save()
    found = fs.Session.latest_unfinished()
    assert found is not None and found.path == pending.path


def test_a_dry_run_says_what_it_would_change_and_changes_nothing(env):
    runner = FakeRunner(NODE)
    ctx, ui = ctx_for(["y"], runner, dry_run=True)
    result = fs.step_start(ctx)
    assert result.status == "pass"
    assert not [c for c in runner.calls if any(m in c for m in MUTATING)]
    assert any("(dry run) would" in line for line in ui.output)
    assert ctx.session.data["changes"] and all(c["dry_run"] for c in ctx.session.data["changes"])


def test_start_holds_the_unit_and_remembers_how_it_was(env):
    runner = FakeRunner(NODE)
    ctx, _ = ctx_for(["y"], runner)
    result = fs.step_start(ctx)
    assert result.status == "pass"
    assert result.values["setup_connection"] == "Pixel hotspot"
    assert runner.ran("set_parameter('hold_awake', True)")
    assert runner.ran("sudo systemctl disable ticktalk")
    assert ctx.session.values["initial"] == {"ticktalk_enabled": True, "hold_awake": None, "hold_flag": False}


def test_quitting_early_puts_the_unit_back(env):
    (env / "repo" / "runtime_config.json").write_text(json.dumps({"hold_awake": True}))
    runner = FakeRunner(NODE)
    ctx, _ = ctx_for([], runner)
    ctx.session.values["initial"] = {"ticktalk_enabled": True, "hold_awake": None, "hold_flag": False}
    fs.restore_normal(ctx)
    assert runner.ran("set_parameter('hold_awake', False)")
    assert runner.ran("sudo systemctl enable ticktalk")


def test_new_site_no_keeps_what_the_unit_learned(env):
    runner = FakeRunner(NODE)
    ctx, _ = ctx_for(["n"], runner)
    assert fs.step_new_site(ctx).status == "skip"
    assert not runner.ran("--reset")


def test_new_site_yes_backs_up_then_resets(env, monkeypatch):
    from tools import flood_baseline, gps_home
    home = env / "gps_home.json"
    home.write_text("{}")
    monkeypatch.setattr(gps_home, "HOME_PATH", str(home))
    monkeypatch.setattr(flood_baseline, "DEFAULT_STATE_PATH", str(env / "flood_state.json"))
    runner = FakeRunner(NODE)
    ctx, _ = ctx_for(["y"], runner)
    assert fs.step_new_site(ctx).status == "pass"
    assert (env / "field_setup" / os.path.basename(ctx.session.path) / "backup" / "gps_home.json").exists()
    for tool in ("gps_home.py --reset", "flood_baseline.py --reset", "registration_orientation.py --forget"):
        assert runner.ran(tool), tool


def test_wiggle_fails_on_a_dip_and_passes_when_steady(env, monkeypatch):
    monkeypatch.setattr(fs, "WIGGLE_S", 0.05)
    (env / "repo" / "runtime_config.json").write_text(json.dumps({"hold_awake": True}))   # bench mode
    ctx, _ = ctx_for([""], FakeRunner(NODE))
    assert fs.step_wiggle(ctx).status == "pass"

    flags = iter(["throttled=0x0\n", "throttled=0x50005\n"])
    dipping = FakeRunner([("vcgencmd", lambda a: next(flags, "throttled=0x50005\n"), 0)] + NODE)
    ctx, _ = ctx_for([""], dipping)
    r = fs.step_wiggle(ctx)
    assert r.status == "fail" and "dipped" in r.message

    low = FakeRunner([("p.reading(p.REG_VOUT)", "4.52\n", 0)] + NODE)
    ctx, _ = ctx_for([""], low)
    r = fs.step_wiggle(ctx)
    assert r.status == "fail" and "4.52" in r.message


def test_power_at_the_mount_catches_a_restart_while_mounting(env):
    (env / "wittyPi.log").write_text("System starts up\n")
    ctx, _ = ctx_for(["", "2.5", "", "post", "", "n"], FakeRunner(NODE))
    fs.step_mount(ctx)                              # the baseline: one restart logged, this boot
    assert ctx.session.values["restarts_before_mount"] == 1
    assert fs.step_power_mount(ctx).status == "pass"
    (env / "wittyPi.log").write_text("System starts up\nSystem starts up\n")
    assert fs.step_power_mount(ctx).status == "fail"


def test_magnetometer_reads_the_last_calibration_status(env):
    runner = FakeRunner([("--mode log", "cal=2/3/3/2\ncal=3/3/2/3\n", 124)] + NODE)
    ctx, _ = ctx_for(["y", ""], runner)              # still loose; at a clear spot
    r = fs.step_magnetometer(ctx)
    assert r.status == "pass" and r.values["imu_cal"] == {"sys": 3, "gyro": 3, "accel": 2, "mag": 3}
    runner = FakeRunner([("--mode log", "cal=3/3/3/1\n", 124)] + NODE)
    ctx, _ = ctx_for(["y", ""], runner)
    assert fs.step_magnetometer(ctx).status == "warn"


def test_magnetometer_needs_the_bench_imu_calibration_first(env):
    os.remove(env / "repo" / "bno055_calibration.json")
    runner = FakeRunner(NODE)
    ctx, _ = ctx_for([""], runner)
    r = fs.step_magnetometer(ctx)
    assert r.status == "fail" and "never been calibrated" in r.message and "1.7" in r.message
    assert not runner.ran("bno055_calibration.py")       # no figure-eight for nothing


def test_bearing():
    assert fs.bearing_deg(0, 0, 0, 1) == pytest.approx(90.0)
    assert fs.bearing_deg(0, 0, 1, 0) == pytest.approx(0.0)
    assert fs.bearing_deg(43.0, -76.0, 42.99, -76.0) == pytest.approx(180.0)


def test_heading_is_skipped_without_rtk(env):
    ctx, _ = ctx_for([], FakeRunner(NODE))
    ctx.session.values["site"] = {"camera_lat": None}
    r = fs.step_heading(ctx)
    assert r.status == "skip" and r.values["pose"] == "provisional"


# ── the reference photo ─────────────────────────────────────────────────────

def _camera(size, color=None, pattern=True):
    def take(argv):
        out = argv[-1]
        img = Image.new("RGB", size, color or (120, 140, 110))
        if pattern:
            px = img.load()
            for x in range(0, size[0], 16):
                for y in range(size[1]):
                    px[x, y] = (250, 250, 250)
        img.save(out)
        return ""
    return take


def test_reference_photo_passes_and_flags_problems(env):
    good = FakeRunner([("take_reference_photo.py", _camera((2592, 1944)), 0)] + NODE)
    ctx, _ = ctx_for([], good)
    r = fs.step_reference_photo(ctx)
    assert r.status == "pass", r.message
    assert r.values["reference_photo_size"] == [2592, 1944]
    # taken by the pipeline-style helper (filter in, exposure locked), not rpicam-still
    assert len(good.ran("take_reference_photo.py")) == 1
    assert not good.ran("rpicam-still") and not good.ran("pinctrl")

    small = FakeRunner([("take_reference_photo.py", _camera((1640, 1232)), 0)] + NODE)
    ctx, _ = ctx_for([], small)
    r = fs.step_reference_photo(ctx)
    assert r.status == "warn" and "1640x1232" in r.message

    dark = FakeRunner([("take_reference_photo.py", _camera((2592, 1944), (3, 3, 3), pattern=False), 0)] + NODE)
    ctx, _ = ctx_for([], dark)
    r = fs.step_reference_photo(ctx)
    assert r.status == "warn" and "black" in r.message


def test_reference_photo_records_the_exposure_and_reports_a_camera_error(env):
    shot = json.dumps({"path": "x", "size": [2592, 1944], "exposure_us": 3000, "analogue_gain": 1.0})

    def take(argv):
        _camera((2592, 1944))(argv)
        return shot + "\n"
    ctx, _ = ctx_for([], FakeRunner([("take_reference_photo.py", take, 0)] + NODE))
    r = fs.step_reference_photo(ctx)
    assert r.values["reference_photo_exposure_us"] == 3000 and r.values["reference_photo_gain"] == 1.0

    broken = FakeRunner([("take_reference_photo.py", "", 1)] + NODE)
    ctx, _ = ctx_for([], broken)
    assert fs.step_reference_photo(ctx).status == "fail"


def test_reference_photo_helper_uses_the_pipeline_camera_setup(tmp_path, monkeypatch):
    """tools/take_reference_photo.py: filter in, warmup, exposure locked, pin released."""
    import types
    log = []

    class Cam:
        def create_still_configuration(self, main):
            log.append(("config", main))
            return "cfg"

        def configure(self, c):
            log.append("configure")

        def start(self):
            log.append("start")

        def capture_metadata(self):
            return {"ColourGains": (1.5, 1.8), "ExposureTime": 3000, "AnalogueGain": 1.0}

        def set_controls(self, c):
            log.append(("controls", c))

        def capture_file(self, path):
            log.append(("capture", path))

        def stop(self):
            log.append("stop")

        def close(self):
            log.append("close")

    class Pin:
        def __init__(self, n):
            log.append(("pin", n))

        def off(self):
            log.append("pin low")

        def close(self):
            log.append("pin released")
    monkeypatch.setitem(sys.modules, "picamera2", types.SimpleNamespace(Picamera2=Cam))
    monkeypatch.setitem(sys.modules, "gpiozero", types.SimpleNamespace(LED=Pin))
    from tools import take_reference_photo as trp
    monkeypatch.setattr(trp.time, "sleep", lambda s: None)
    out = str(tmp_path / "r.jpg")
    info = trp.take(out)
    assert ("config", {"format": "RGB888", "size": (2592, 1944)}) in log
    assert ("pin", 21) in log and log.index("pin low") < log.index(("capture", out))
    ctrl = [c for c in log if isinstance(c, tuple) and c[0] == "controls"][0][1]
    assert ctrl["AeEnable"] is False and ctrl["ExposureTime"] == 3000 and ctrl["AwbEnable"] is False
    assert log.index(("controls", ctrl)) < log.index(("capture", out))
    assert log[-1] == "pin released" and info["exposure_us"] == 3000

    monkeypatch.setattr(trp, "take", lambda p: (_ for _ in ()).throw(RuntimeError("no camera")))
    assert trp.main([out]) == 1 and trp.main([]) == 2


def test_reference_photo_refuses_while_the_capture_service_runs(env):
    busy = FakeRunner([("is-active ticktalk", "active\n", 0)] + NODE)
    ctx, _ = ctx_for([], busy)
    assert fs.step_reference_photo(ctx).status == "fail"
    assert not busy.ran("take_reference_photo.py")


class FakeTx:
    def __init__(self, url="http://watercam-api.example.ts.net:8000", trusted=True):
        self.server_url, self.device_id, self._trusted = url, "watercam-099", trusted

    def _auth_headers(self):
        return {"Authorization": "Bearer wct_x"} if self._trusted else {}


def test_upload_sends_the_photo_and_calibration_with_the_units_token(env, monkeypatch):
    from tools import transmit_ip
    import requests
    sent = []

    class R:
        def __init__(self, code):
            self.status_code = code

    monkeypatch.setattr(transmit_ip, "IPTransmitter", lambda: FakeTx())
    monkeypatch.setattr(requests, "post", lambda url, **kw: sent.append(("POST", url, kw["headers"])) or R(200))
    monkeypatch.setattr(requests, "put", lambda url, **kw: sent.append(("PUT", url, kw["json"])) or R(200))
    photo = env / "p.jpg"
    Image.new("RGB", (8, 8)).save(photo)
    ctx, _ = ctx_for([], FakeRunner(NODE), upload=True)
    out = fs.upload_reference(ctx, str(photo))
    assert out["photo"] and out["calibration"]
    assert sent[0][:2] == ("POST", "http://watercam-api.example.ts.net:8000/ip/devices/watercam-099/reference-photo")
    assert sent[0][2] == {"Authorization": "Bearer wct_x"}
    assert sent[1][0] == "PUT" and set(sent[1][2]) == {"K", "D", "img_size"}

    # An older server: the photo is kept, and the person is told to upload it by hand
    monkeypatch.setattr(requests, "post", lambda url, **kw: R(404))
    monkeypatch.setattr(requests, "put", lambda url, **kw: R(404))
    out = fs.upload_reference(ctx, str(photo))
    assert not out["photo"] and "doesn't take photos from units yet" in out["message"]


def test_upload_never_sends_the_token_to_an_untrusted_server(env, monkeypatch):
    from tools import transmit_ip
    import requests
    monkeypatch.setattr(transmit_ip, "IPTransmitter", lambda: FakeTx("http://203.0.113.5:8000", trusted=False))
    monkeypatch.setattr(requests, "post", lambda *a, **k: pytest.fail("must not post"))
    photo = env / "p.jpg"
    Image.new("RGB", (8, 8)).save(photo)
    ctx, _ = ctx_for([], FakeRunner(NODE), upload=True)
    out = fs.upload_reference(ctx, str(photo))
    assert not out["photo"] and "https or tailnet" in out["message"]


# ── the first capture ───────────────────────────────────────────────────────

def _capture_dir(tmp, status="done", journal="IP uplink OK: 21 channels\n", doas="shutdown -h now\n",
                 captures=True, lora=("a", "b")):
    out = tmp / "capture"
    out.mkdir()
    (out / "result.json").write_text(json.dumps({"status": status, "reason": "" if status == "done" else "x"}))
    (out / "wake.journal").write_text(journal)
    (out / "doas.log").write_text(doas)
    (out / "lora_last_sent.before").write_text(lora[0])
    (out / "lora_last_sent.after").write_text(lora[1])
    if captures:
        cap = tmp / "images" / "20261110-120000"
        cap.mkdir(parents=True)
        (cap / "registration_check.json").write_text(json.dumps({"status": "adopted"}))
        (out / "captures.txt").write_text(str(cap) + "\n")
    return str(out)


def test_check_capture_reads_a_good_wake(tmp_path):
    res = fs.check_capture(_capture_dir(tmp_path))
    assert res["ok"] and res["registration"] == "adopted" and res["ip_uplinks"] == 1 and res["lora_sent"]


@pytest.mark.parametrize("kw, problem", [
    ({"status": "error"}, "x"),
    ({"captures": False}, "no capture"),
    ({"journal": "", "lora": ("a", "a")}, "nothing was sent"),
    ({"journal": "IP uplink OK\nTraceback (most recent call last):\n"}, "error(s)"),
    ({"doas": "probe\n"}, "before its normal end"),
])
def test_check_capture_names_what_went_wrong(tmp_path, kw, problem):
    res = fs.check_capture(_capture_dir(tmp_path, **kw))
    assert not res["ok"] and problem in res["problem"]


# ── the background Wi-Fi test ───────────────────────────────────────────────

def test_a_clock_far_off_is_set_from_network_time(env, monkeypatch):
    wittypi = env / "wittypi"
    wittypi.mkdir()
    (wittypi / "syncTime.sh").write_text("#!/bin/bash\n")
    monkeypatch.setattr(fs, "WITTYPI_DIR", str(wittypi))
    offsets = iter([600.0, 0.4])
    monkeypatch.setattr(fs, "clock_offset_s", lambda: next(offsets))
    runner = FakeRunner(NODE)
    ctx, _ = ctx_for(["y", "y"], runner)            # hotspot: yes; set the clock: yes
    r = fs.step_start(ctx)
    assert r.status == "pass" and r.values["clock_offset_s"] == 0.4
    assert runner.ran(f"sudo bash {wittypi}/syncTime.sh")

    monkeypatch.setattr(fs, "clock_offset_s", lambda: 600.0)    # still off: a warning
    ctx, _ = ctx_for(["y", "n"], FakeRunner(NODE))
    r = fs.step_start(ctx)
    assert r.status == "warn" and "600 s off" in r.message


def test_a_warning_carries_on_and_a_failure_repeats(env, monkeypatch):
    calls = {"n": 0}

    def flaky(ctx):
        calls["n"] += 1
        return fs.StepResult("fail" if calls["n"] == 1 else "warn", "x")
    ctx, ui = ctx_for(["", ""], FakeRunner(NODE))   # Enter at both prompts
    assert cli.run_step(ctx, fs.Step("t", "A", "test", flaky), 0) == "warn"
    assert calls["n"] == 2                          # the failure repeated, the warning carried on


def test_wifi_job_always_comes_back_to_the_setup_network(tmp_path, monkeypatch):
    job = tmp_path / "wifi"
    job.mkdir()
    (job / "job.json").write_text(json.dumps({"setup": "Pixel hotspot", "site": "SiteNet"}))
    calls = []

    def run(argv, **kw):
        calls.append(" ".join(argv))
        if "up" in argv and "SiteNet" in argv:
            raise RuntimeError("radio fell over")
        return subprocess.CompletedProcess(argv, 0, "", "")
    monkeypatch.setattr(fs.subprocess, "run", run)
    monkeypatch.setattr(fs.time, "sleep", lambda s: None)
    assert fs.wifi_test_job(str(job)) == 1
    res = json.loads((job / "result.json").read_text())
    assert res["setup_restored"] and not res["ok"] and "radio fell over" in res["reason"]
    assert calls[-1].endswith("connection up Pixel hotspot")


def test_wifi_job_reports_a_reachable_site_network(tmp_path, monkeypatch):
    from tools import transmit_ip
    job = tmp_path / "wifi"
    job.mkdir()
    (job / "job.json").write_text(json.dumps({"setup": "Pixel hotspot", "site": "SiteNet"}))
    monkeypatch.setattr(fs.subprocess, "run", lambda argv, **kw: subprocess.CompletedProcess(
        argv, 0, "*:67\n" if "IN-USE,SIGNAL" in argv else "", ""))
    monkeypatch.setattr(fs.time, "sleep", lambda s: None)

    class Tx:
        def wait_reachable(self, s):
            return True
    monkeypatch.setattr(transmit_ip, "IPTransmitter", Tx)
    assert fs.wifi_test_job(str(job)) == 0
    res = json.loads((job / "result.json").read_text())
    assert res["ok"] and res["signal"] == 67 and res["setup_restored"]


# ── the whole thing, as a rehearsal ─────────────────────────────────────────

def test_a_full_dry_run_rehearsal_changes_nothing(env, monkeypatch):
    # Default ON off: finish would set it, so the dry run must say so and not run i2cset
    regs = {7: 0, 17: 0, 21: 70, 41: 0, 47: 10}
    runner = FakeRunner([("take_reference_photo.py", _camera((2592, 1944)), 0), ("--mode log", "cal=3/3/3/3\n", 124),
                         ("connection show", "Pixel hotspot:802-11-wireless\n", 0),
                         ("armed_startup", _readback(), 0)]          # the zone step's RTC read-back
                        + _wittypi_rules(regs) + NODE)
    monkeypatch.setattr(fs, "WIGGLE_S", 0.05)
    real_init = fs.Context.__init__

    def init(self, ui, session, **kw):
        kw["runner"] = runner
        real_init(self, ui, session, **kw)
    monkeypatch.setattr(fs.Context, "__init__", init)
    answers = ["y",                         # start: that's my hotspot
               "n",                         # not a new site
               "y", "",                     # magnetometer: still loose, at a clear spot
               "",                          # coverage: at the spot
               "", "2.5", "45", "wood post", "", "n",   # mount
               "y", "y", "y",               # connectivity: rejoin, cellular check, start it
               "y", "y"]                    # finish: schedule saved, hotspot off
    f = env / "answers.txt"
    f.write_text("\n".join(answers) + "\n")
    assert cli.main(["--dry-run", "--answers", str(f)]) == 0
    assert not [c for c in runner.calls if any(m in c for m in MUTATING)]
    session = fs.Session.load(sorted((env / "field_setup").iterdir())[-1])
    statuses = {k: v["status"] for k, v in session.data["steps"].items()}
    assert set(statuses) == set(fs.STEP_IDS)
    assert "fail" not in statuses.values(), statuses
    assert session.values["site"]["mount_height_m"] == 2.5
    assert regs[17] == 0 and not runner.ran("i2cset")
    assert [c for c in session.data["changes"] if "Default ON" in c["what"] and c["dry_run"]]


# ── the final check reads the Witty Pi alarms with i2cget on PATH ────────────

def test_finish_reads_the_alarms_with_usr_sbin_on_path(env, monkeypatch):
    # pi's PATH has no /usr/sbin, where i2cget lives: without it every alarm read
    # failed and filled the Witty Pi log with "I2C read ... failed" (005, 2026-11)
    wittypi = env / "wittypi"
    wittypi.mkdir()
    monkeypatch.setattr(fs, "WITTYPI_DIR", str(wittypi))
    runner = FakeRunner(NODE + [("get_startup_time", "startup 14 08:00:00\nshutdown 00 00:00:00\n", 0)])
    ctx, ui = ctx_for(["n"], runner)                # no schedule saved on the dashboard just now
    fs.step_finish(ctx)
    calls = runner.ran("get_startup_time")
    assert len(calls) == 1
    assert "/usr/sbin" in calls[0] and str(wittypi) in calls[0]
    assert "~/wittypi" not in calls[0]


# ── finish turns on recovery boot and the Witty Pi settings, without asking ──

def _wittypi_rules(regs):
    """i2cget answers from regs; i2cset writes into it, as the board would."""
    def get(argv):
        return f"0x{regs[int(argv[-1])]:02x}\n"

    def put(argv):
        regs[int(argv[-2])] = int(argv[-1])
        return ""
    return [("i2cget", get, 0), ("i2cset", put, 0)]


def test_finish_enables_recovery_and_fixes_the_wittypi_settings(env, monkeypatch):
    wittypi = env / "wittypi"
    wittypi.mkdir()
    monkeypatch.setattr(fs, "WITTYPI_DIR", str(wittypi))
    regs = {7: 0, 17: 0, 21: 70, 41: 1, 47: 0}
    runner = FakeRunner(_wittypi_rules(regs) + [("is-enabled wittypi-recovery", "disabled\n", 1)] + NODE)
    ctx, ui = ctx_for(["n", "n"], runner)          # no schedule saved just now; keep the hotspot
    fs.step_finish(ctx)
    assert runner.ran("sudo systemctl enable wittypi-recovery.service")
    assert regs == {7: 0, 17: 1, 21: 70, 41: 0, 47: 10}
    assert all(c.startswith("/usr/sbin/i2cset -y 1 0x08 ") for c in runner.ran("i2cset"))
    assert not [line for line in ui.output if "recovery" in line.lower() and "?" in line]


def test_finish_fails_while_the_wittypi_is_wrong_or_recovery_is_off(env, monkeypatch):
    wittypi = env / "wittypi"
    wittypi.mkdir()
    monkeypatch.setattr(fs, "WITTYPI_DIR", str(wittypi))
    regs = {7: 0, 17: 0, 21: 70, 41: 0, 47: 10}
    rules = [("i2cget", lambda argv: f"0x{regs[int(argv[-1])]:02x}\n", 0), ("i2cset", "", 1),  # write fails
             ("is-enabled wittypi-recovery", "disabled\n", 1), ("set_parameter", "", 0)] + NODE
    ctx, _ = ctx_for(["n", "n"], FakeRunner(rules))
    res = fs.step_finish(ctx)
    assert res.status == "fail"
    assert "Default ON" in res.message and "wittypi-recovery" in res.message


def test_finish_only_notes_a_delay_that_did_not_take(env, monkeypatch):
    # The delays matter less than Default ON: a board that won't keep one mustn't block the install
    wittypi = env / "wittypi"
    wittypi.mkdir()
    monkeypatch.setattr(fs, "WITTYPI_DIR", str(wittypi))
    regs = {7: 0, 17: 1, 21: 70, 41: 0, 47: 0}
    rules = [("i2cget", lambda argv: f"0x{regs[int(argv[-1])]:02x}\n", 0), ("i2cset", "", 1),
             ("is-enabled", "enabled\n", 0)] + NODE
    ctx, ui = ctx_for(["n", "n"], FakeRunner(rules))
    res = fs.step_finish(ctx)
    assert "Witty Pi" not in res.message
    assert any("Default ON delay" in line and "tell the team" in line for line in ui.output)


# ── a rerun after the Wi-Fi test dropped the session ─────────────────────────

def test_rerun_shows_the_earlier_wifi_test_instead_of_starting_another(env):
    runner = FakeRunner([("--active", "Pixel hotspot:802-11-wireless\n", 0),
                         ("NAME,TYPE", "Pixel hotspot:802-11-wireless\nsite:802-11-wireless\n", 0)] + NODE)
    ctx, ui = ctx_for([""], runner)                 # Enter: keep the earlier result
    ctx.session.values["setup_connection"] = "Pixel hotspot"
    job = os.path.join(ctx.session.path, "wifi_test")
    os.makedirs(job)
    with open(os.path.join(job, "job.json"), "w") as f:
        json.dump({"setup": "Pixel hotspot", "site": "site"}, f)
    with open(os.path.join(job, "result.json"), "w") as f:
        json.dump({"site": "site", "ok": True, "setup_restored": True}, f)
    res = fs._site_wifi_test(ctx)
    assert res["ok"] is True
    assert not runner.ran("systemd-run")
    assert any("reaches the server" in line for line in ui.output)


def test_rerun_doesnt_offer_the_lora_rejoin_again(env):
    ctx, ui = ctx_for([], FakeRunner(NODE))
    ctx.session.values["lora_rejoined"] = True
    asked = []
    ui.yes_no = lambda prompt, default=None: (asked.append((prompt, default)), False)[1]
    ui.number = lambda *a, **k: 1
    fs.step_connectivity(ctx)
    rejoin = [d for p, d in asked if "Rejoin" in p]
    assert rejoin == [False]


@pytest.fixture(autouse=True)
def _no_i2c_retry_pause(monkeypatch):
    from tools import wittypi_settings
    monkeypatch.setattr(wittypi_settings, "READ_PAUSE_S", 0)


def test_finish_turns_recovery_boot_back_on_in_runtime_config(env, monkeypatch):
    # The bench switch (guide 1.9): readiness_check fails a deployed unit with it off
    cfg = env / "repo" / "runtime_config.json"
    cfg.write_text(json.dumps({"recovery_boot": {"enabled": False, "min_delay_minutes": 120}}))
    wittypi = env / "wittypi"
    wittypi.mkdir()
    monkeypatch.setattr(fs, "WITTYPI_DIR", str(wittypi))
    regs = {7: 0, 17: 1, 21: 70, 41: 0, 47: 10}
    runner = FakeRunner(_wittypi_rules(regs) + [("is-enabled", "enabled\n", 0)] + NODE)
    ctx, _ = ctx_for(["n", "n"], runner)
    res = fs.step_finish(ctx)
    cmd = runner.ran("save_parameters")
    assert len(cmd) == 1 and "'enabled': True" in cmd[0] and "'min_delay_minutes': 120" in cmd[0]
    assert "recovery_boot" in res.message           # the fake runner didn't write it: still off


def test_quitting_a_unit_shipped_held_says_to_power_off_not_restore(env, monkeypatch, capsys):
    # Pre-deployment mode (guide 1.14): restoring the initial state would leave it held
    (env / "repo" / "runtime_config.json").write_text(json.dumps({"hold_awake": True}))
    runner = FakeRunner([("is-enabled ticktalk", "disabled\n", 1)] + NODE)
    real_init = fs.Context.__init__

    def init(self, ui, session, **kw):
        kw["runner"] = runner
        real_init(self, ui, session, **kw)
    monkeypatch.setattr(fs.Context, "__init__", init)
    f = env / "answers.txt"
    f.write_text("q\n")                             # quit at the first question
    cli.main(["--answers", str(f)])
    out = capsys.readouterr().out
    assert "sudo poweroff" in out and "--step finish" in out
    assert "Put it back on its normal schedule" not in out
    assert not runner.ran("sudo systemctl enable ticktalk")


def test_a_dry_run_finish_doesnt_write_recovery_boot(env, monkeypatch):
    (env / "repo" / "runtime_config.json").write_text(json.dumps({"recovery_boot": {"enabled": False}}))
    wittypi = env / "wittypi"
    wittypi.mkdir()
    monkeypatch.setattr(fs, "WITTYPI_DIR", str(wittypi))
    regs = {7: 0, 17: 1, 21: 70, 41: 0, 47: 10}
    runner = FakeRunner(_wittypi_rules(regs) + [("is-enabled", "enabled\n", 0)] + NODE)
    ctx, _ = ctx_for(["n", "n"], runner, dry_run=True)
    fs.step_finish(ctx)
    assert runner.ran("save_parameters") == []
    assert [c for c in ctx.session.data["changes"] if "recovery boot back on" in c["what"] and c["dry_run"]]


def test_finish_passes_once_recovery_boot_is_written(env, monkeypatch):
    cfg = env / "repo" / "runtime_config.json"
    cfg.write_text(json.dumps({"recovery_boot": {"enabled": False, "min_delay_minutes": 120}}))
    wittypi = env / "wittypi"
    wittypi.mkdir()
    monkeypatch.setattr(fs, "WITTYPI_DIR", str(wittypi))
    regs = {7: 0, 17: 1, 21: 70, 41: 0, 47: 10}

    def run_the_write(argv):
        # Run the generated one-liner's dict as save_parameters(merge=True) would
        import ast
        code = argv[-1]
        new = ast.literal_eval(code[code.index("{'recovery_boot'"):code.rindex("}") + 1])
        data = json.loads(cfg.read_text())
        data.update(new)
        cfg.write_text(json.dumps(data))
        return ""
    runner = FakeRunner([("save_parameters", run_the_write, 0)] + _wittypi_rules(regs)
                        + [("is-enabled", "enabled\n", 0)] + NODE)
    ctx, _ = ctx_for(["n", "n"], runner)
    res = fs.step_finish(ctx)
    assert json.loads(cfg.read_text())["recovery_boot"] == {"enabled": True, "min_delay_minutes": 120}
    assert res.status == "pass", res.message


# ── a GPS-only health failure, and the grace after finish ────────────────────

def test_health_with_only_the_gps_failing_is_a_warning(env):
    runner = FakeRunner([("initial_health_check.py", "", fs.HEALTH_GPS_ONLY)] + NODE)
    ctx, _ = ctx_for([], runner)
    res = fs.step_health(ctx)
    assert res.status == "warn" and "GPS" in res.message
    assert runner.ran("--gps-soft")
    runner = FakeRunner([("initial_health_check.py", "", 1)] + NODE)
    ctx, _ = ctx_for([], runner)
    assert fs.step_health(ctx).status == "fail"


def test_finish_leaves_a_grace_and_moves_the_shutdown_time(env, monkeypatch):
    from tools import max_awake
    grace = env / "max_awake_grace.json"
    monkeypatch.setattr(max_awake, "GRACE_STATE", str(grace))
    wittypi = env / "wittypi"
    wittypi.mkdir()
    monkeypatch.setattr(fs, "WITTYPI_DIR", str(wittypi))
    regs = {7: 0, 17: 1, 21: 70, 41: 0, 47: 10}
    runner = FakeRunner(_wittypi_rules(regs) + [("is-enabled", "enabled\n", 0),
                                                ("is-active max-awake.timer", "active\n", 0)] + NODE)
    ctx, ui = ctx_for(["n", "n"], runner)
    fs.step_finish(ctx)
    left = max_awake.grace_left_min(json.loads(grace.read_text()), __import__("time").time())
    assert left is not None and fs.FINISH_GRACE_MIN - 1 < left <= fs.FINISH_GRACE_MIN
    assert runner.ran("set_shutdown_at")
    assert any("stays on about" in line for line in ui.output)


def test_finish_keeps_the_witty_pi_shutdown_without_the_max_awake_timer(env, monkeypatch):
    from tools import max_awake
    grace = env / "max_awake_grace.json"
    monkeypatch.setattr(max_awake, "GRACE_STATE", str(grace))
    wittypi = env / "wittypi"
    wittypi.mkdir()
    monkeypatch.setattr(fs, "WITTYPI_DIR", str(wittypi))
    regs = {7: 0, 17: 1, 21: 70, 41: 0, 47: 10}
    runner = FakeRunner(_wittypi_rules(regs) + [("is-enabled max-awake.timer", "disabled\n", 1),
                                                ("is-enabled", "enabled\n", 0)] + NODE)
    ctx, _ = ctx_for(["n", "n"], runner)
    fs.step_finish(ctx)
    assert not grace.exists() and not runner.ran("set_shutdown_at")


@pytest.fixture(autouse=True)
def _grace_file_in_tmp(tmp_path, monkeypatch):
    # finish writes the max-awake grace: never into the repo's data/
    from tools import max_awake
    monkeypatch.setattr(max_awake, "GRACE_STATE", str(tmp_path / "max_awake_grace.json"))


def test_start_shows_the_release_without_a_doubled_label(env):
    ctx, ui = ctx_for(["y"], FakeRunner(NODE))
    fs.step_start(ctx)
    assert any("Software: v2026.11.1" in line for line in ui.output)
    assert not any("software: software" in line.lower() for line in ui.output)


def test_gps_only_with_under_voltage_now_is_still_a_power_failure(env):
    runner = FakeRunner([("initial_health_check.py", "", fs.HEALTH_GPS_ONLY),
                         ("vcgencmd get_throttled", "throttled=0x50001\n", 0)] + NODE)
    ctx, _ = ctx_for([], runner)
    res = fs.step_health(ctx)
    assert res.status == "fail" and "under-voltage" in res.message


def _finish_env(env, monkeypatch, cfg=None, extra=()):
    wittypi = env / "wittypi"
    wittypi.mkdir(exist_ok=True)
    monkeypatch.setattr(fs, "WITTYPI_DIR", str(wittypi))
    if cfg is not None:
        (env / "repo" / "runtime_config.json").write_text(json.dumps(cfg))
    regs = {7: 0, 17: 1, 21: 70, 41: 0, 47: 10}
    return FakeRunner(list(extra) + _wittypi_rules(regs) + [("is-enabled", "enabled\n", 0),
                                                           ("is-active max-awake.timer", "active\n", 0)] + NODE)


def test_no_grace_when_max_awake_minutes_is_zero(env, monkeypatch):
    from tools import max_awake
    runner = _finish_env(env, monkeypatch, cfg={"max_awake_minutes": 0})
    ctx, _ = ctx_for(["n", "n"], runner)
    fs.step_finish(ctx)
    assert not os.path.exists(max_awake.GRACE_STATE) and not runner.ran("set_shutdown_at")


def test_no_grace_when_finish_fails(env, monkeypatch):
    from tools import max_awake
    runner = _finish_env(env, monkeypatch, extra=[("is-enabled ticktalk", "disabled\n", 1)])
    ctx, _ = ctx_for(["n", "n"], runner)
    assert fs.step_finish(ctx).status == "fail"
    assert not os.path.exists(max_awake.GRACE_STATE) and not runner.ran("set_shutdown_at")


def test_a_dry_run_finish_leaves_no_grace(env, monkeypatch):
    from tools import max_awake
    runner = _finish_env(env, monkeypatch)
    ctx, ui = ctx_for(["n", "n"], runner, dry_run=True)
    fs.step_finish(ctx)
    assert not os.path.exists(max_awake.GRACE_STATE) and not runner.ran("set_shutdown_at")
    assert any("(dry run) the unit would stay on" in line for line in ui.output)


def test_finish_warns_when_the_shutdown_time_cant_be_moved(env, monkeypatch):
    runner = _finish_env(env, monkeypatch, extra=[("set_shutdown_at", "", 1)])
    ctx, ui = ctx_for(["n", "n"], runner)
    fs.step_finish(ctx)
    assert any("Could not move the Witty Pi's shutdown time" in line for line in ui.output)
    assert not any("stays on about" in line for line in ui.output)


def test_grace_needs_the_timer_running_not_only_enabled(env, monkeypatch):
    from tools import max_awake
    runner = _finish_env(env, monkeypatch, extra=[("is-active max-awake.timer", "inactive\n", 3)])
    ctx, _ = ctx_for(["n", "n"], runner)
    fs.step_finish(ctx)
    assert not os.path.exists(max_awake.GRACE_STATE) and not runner.ran("set_shutdown_at")


def test_grace_and_exit_code_constants_agree():
    from tools import initial_health_check as hc, max_awake
    assert fs.FINISH_GRACE_MIN <= max_awake.GRACE_MAX_MIN
    assert fs.HEALTH_GPS_ONLY == hc.EXIT_GPS_ONLY


def test_no_grace_in_emergency_mode(env, monkeypatch):
    from tools import max_awake
    runner = _finish_env(env, monkeypatch, cfg={"emergency_mode": True})
    ctx, ui = ctx_for(["n", "n"], runner)
    fs.step_finish(ctx)
    assert not os.path.exists(max_awake.GRACE_STATE) and not runner.ran("set_shutdown_at")


# ── finish: hotspot autoconnect needs privileges; parked schedule; old model (#358) ──

WPI = "BEGIN 2026-01-01 08:00:00\nEND 2026-01-01 18:00:00\nON M30\nOFF M30\n"


def _setup_name(ctx, name="Setup hotspot"):
    ctx.session.values["setup_connection"] = name


def test_finish_turns_off_hotspot_autoconnect_with_sudo(env, monkeypatch):
    runner = _finish_env(env, monkeypatch)
    ctx, _ = ctx_for(["n", "y"], runner)
    _setup_name(ctx)
    fs.step_finish(ctx)
    assert runner.ran("sudo -n nmcli connection modify Setup hotspot connection.autoconnect no")


def test_finish_reports_missing_privileges_as_not_done_with_the_command(env, monkeypatch):
    class Denied(FakeRunner):
        def __call__(self, argv, **kw):
            if "nmcli" in argv:
                self.calls.append(" ".join(argv))
                return subprocess.CompletedProcess(argv, 4, "", "Error: Insufficient privileges.")
            return super().__call__(argv, **kw)
    base = _finish_env(env, monkeypatch)
    runner = Denied(base.rules)
    ctx, ui = ctx_for(["n", "y"], runner)
    _setup_name(ctx, "Site hotspot")
    fs.step_finish(ctx)
    out = "\n".join(ui.output)
    assert "not done (needs privileges)" in out and "FAILED: turn off autoconnect" not in out
    assert "run: nmcli connection modify 'Site hotspot' connection.autoconnect no" in out
    assert [c for c in ctx.session.data["changes"] if c.get("not_done") == "needs privileges"]


def test_other_failures_are_still_reported_as_failed(env):
    runner = FakeRunner([("nmcli", "", 1)])
    ctx, ui = ctx_for([], runner)
    assert not ctx.change("do a thing", ["sudo", "nmcli", "x"], privilege_hint=True)
    assert any("FAILED: do a thing" in line for line in ui.output)


def test_finish_offers_to_restore_the_parked_schedule(env, monkeypatch):
    runner = _finish_env(env, monkeypatch)
    (env / "wittypi" / "schedule.wpi.deploy").write_text(WPI)
    ctx, ui = ctx_for(["n", "y", "n"], runner)       # no dashboard schedule; restore; no hotspot
    res = fs.step_finish(ctx)
    assert (env / "wittypi" / "schedule.wpi").read_text() == WPI
    assert (env / "wittypi" / "schedule.wpi.deploy").exists()      # the parked copy stays
    assert res.values["schedule"] == "restored" and "NO wake schedule" not in "\n".join(ui.output)


def test_finish_leaves_the_schedule_alone_when_one_is_installed(env, monkeypatch):
    runner = _finish_env(env, monkeypatch)
    mine = "# the dashboard's\n" + WPI
    (env / "wittypi" / "schedule.wpi").write_text(mine)
    (env / "wittypi" / "schedule.wpi.deploy").write_text(WPI)
    ctx, ui = ctx_for(["n", "n"], runner)
    res = fs.step_finish(ctx)
    assert (env / "wittypi" / "schedule.wpi").read_text() == mine
    assert res.values["schedule"] == "installed" and not any("Restore the parked" in o for o in ui.output)


def test_finish_treats_a_damaged_installed_schedule_as_missing(env, monkeypatch):
    runner = _finish_env(env, monkeypatch)
    (env / "wittypi" / "schedule.wpi").write_text("")
    (env / "wittypi" / "schedule.wpi.deploy").write_text(WPI)
    ctx, ui = ctx_for(["n", "y", "n"], runner)       # no dashboard schedule; restore; no hotspot
    res = fs.step_finish(ctx)
    assert any("empty or damaged" in o for o in ui.output)
    assert res.values["schedule"] == "restored" and (env / "wittypi" / "schedule.wpi").read_text() == WPI


def test_a_failure_with_no_detail_is_reported_as_failed(env):
    runner = FakeRunner([("nmcli", "", 1)])
    ctx, ui = ctx_for([], runner)
    assert not ctx.change("do a thing", ["sudo", "nmcli", "x"], privilege_hint=True)
    assert any("FAILED: do a thing" in line for line in ui.output)


def test_finish_says_clearly_when_the_unit_ends_with_no_schedule(env, monkeypatch):
    runner = _finish_env(env, monkeypatch)
    ctx, ui = ctx_for(["n", "n"], runner)
    res = fs.step_finish(ctx)
    out = "\n".join(ui.output)
    assert res.values["schedule"] == "none" and "NO wake schedule" in out and "NO wake schedule" not in res.message
    assert "no wake schedule" in res.message.lower()

    # declining the restore ends the same way, and a damaged parked file isn't offered
    (env / "wittypi" / "schedule.wpi.deploy").write_text(WPI)
    ctx, ui = ctx_for(["n", "n", "n"], runner)
    assert fs.step_finish(ctx).values["schedule"] == "none"
    assert not (env / "wittypi" / "schedule.wpi").exists()
    (env / "wittypi" / "schedule.wpi.deploy").write_text("")
    ctx, ui = ctx_for(["n", "n"], runner)
    assert fs.step_finish(ctx).values["schedule"] == "none"
    assert any("can't be used" in o for o in ui.output)


def test_a_dry_run_finish_restores_nothing(env, monkeypatch):
    runner = _finish_env(env, monkeypatch)
    (env / "wittypi" / "schedule.wpi.deploy").write_text(WPI)
    ctx, ui = ctx_for(["n", "y", "n"], runner, dry_run=True)
    fs.step_finish(ctx)
    assert not (env / "wittypi" / "schedule.wpi").exists()
    assert any("(dry run) would restore the parked schedule" in o for o in ui.output)


def _model(monkeypatch, tmp_path, info):
    from tools import node_version
    path = tmp_path / "model.json"
    if info is not None:
        path.write_text(json.dumps(info))
    monkeypatch.setattr(node_version, "MODEL_INFO_PATH", str(path))


def test_old_5band_model_is_detected_from_the_daemons_record(env, monkeypatch):
    ctx, _ = ctx_for([], FakeRunner(NODE))
    _model(monkeypatch, env, {"name": "segformer_5band_int8.onnx", "sha256": "ab", "bands": 5})
    assert "old 5-band" in fs.old_model_warning(ctx)
    # a renamed file that still declares nothing and reads 5 bands
    _model(monkeypatch, env, {"name": "model.onnx", "sha256": "ab", "bands": 5})
    assert fs.old_model_warning(ctx)
    # a model that declares its name, or reads RGB, is not flagged
    _model(monkeypatch, env, {"name": "type_pool.onnx", "sha256": "ab", "bands": 3, "model_name": "type_pool"})
    assert fs.old_model_warning(ctx) is None
    _model(monkeypatch, env, {"name": "segformer_5band_new.onnx", "sha256": "ab", "bands": 5,
                              "model_name": "five_band_v2", "model_version": "2"})
    assert fs.old_model_warning(ctx) is None
    _model(monkeypatch, env, {"name": "rgb.onnx", "sha256": "ab", "bands": 3})
    assert fs.old_model_warning(ctx) is None


def test_old_model_falls_back_to_the_service_command(env, monkeypatch):
    _model(monkeypatch, env, None)                    # no model.json
    show = "{ path=/usr/bin/python ; argv[]=/usr/bin/python segformer_daemon.py --model %s --socket /run/x ; }\n"
    old = FakeRunner([("show segformer_daemon", show % "/home/pi/segformer_5band/segformer_5band_int8.onnx", 0)])
    ctx, _ = ctx_for([], old)
    assert fs.old_model_warning(ctx)
    new = FakeRunner([("show segformer_daemon", show % "/home/pi/models/type_pool.onnx", 0)])
    ctx, _ = ctx_for([], new)
    assert fs.old_model_warning(ctx) is None
    ctx, _ = ctx_for([], FakeRunner([]))              # nothing to read: no warning
    assert fs.old_model_warning(ctx) is None


def test_finish_and_first_capture_warn_about_the_old_model(env, monkeypatch):
    _model(monkeypatch, env, {"name": "segformer_5band_int8.onnx", "sha256": "ab", "bands": 5})
    runner = _finish_env(env, monkeypatch)
    ctx, ui = ctx_for(["n", "n"], runner)
    res = fs.step_finish(ctx)
    assert res.status == "pass" and "old 5-band model" in res.message
    assert any("WARNING: The segmentation model is the old 5-band" in o for o in ui.output)


def test_first_capture_warns_about_the_old_model(env, monkeypatch):
    _model(monkeypatch, env, {"name": "segformer_5band_int8.onnx", "sha256": "ab", "bands": 5})

    def held(argv):
        os.makedirs(argv[-1], exist_ok=True)
        open(os.path.join(argv[-1], "result.json"), "w").write("{}")
        return ""
    monkeypatch.setattr(fs, "check_capture", lambda out: {"ok": True, "problem": "", "lines": []})
    runner = FakeRunner([("held_capture.sh", held, 0), ("is-active", "active\n", 0),
                         ("flood_baseline.py --show", "baseline 10%\n", 0)] + NODE)
    ctx, ui = ctx_for(["y"], runner)
    res = fs.step_first_capture(ctx)
    assert res.status == "pass" and "old 5-band" in res.values["model_warning"]
    assert any("WARNING: The segmentation model is the old 5-band" in o for o in ui.output)


# ── cellular MTU check (tools/cellular_mtu_check.py; documentation CELLULAR_MTU.md) ──

def test_the_confirm_command_checks_status_first_then_sends_with_the_code_then_reports(env):
    cmd = fs.mtu_confirm_command("ufo-01-01-099.example.ts.net", "abc123")
    status, transfer, report = cmd.split(" && ")
    assert status.startswith("ssh pi@ufo-01-01-099.example.ts.net '") and status.endswith(" status'")
    assert transfer.startswith("n=$(head -c 262144 /dev/urandom | ssh pi@ufo-01-01-099.example.ts.net '")
    assert transfer.endswith(" confirm abc123' | wc -c)")
    assert report.startswith('ssh pi@ufo-01-01-099.example.ts.net "') and report.endswith(' received abc123 $n"')


def test_the_confirm_command_runs_in_a_shell(env, tmp_path):
    """The whole command, with ssh replaced by a script that runs the unit's side
    locally: the laptop's count reaches the unit."""
    import shutil
    if not shutil.which("sh"):
        pytest.skip("no sh")
    log = tmp_path / "ssh.log"
    fake = tmp_path / "bin" / "ssh"
    fake.parent.mkdir()
    fake.write_text('#!/bin/sh\nshift\necho "$*" >> %s\ncase "$*" in\n'
                    '  *" status") echo ready ;;\n'
                    '  *" confirm "*) head -c 262144 >/dev/null; head -c 262144 /dev/zero ;;\n'
                    'esac\n' % log)
    fake.chmod(0o755)
    cmd = fs.mtu_confirm_command("unit.example.ts.net", "abc123")
    r = subprocess.run(["sh", "-c", cmd], capture_output=True, text=True,
                       env={**os.environ, "PATH": f"{fake.parent}:{os.environ['PATH']}"}, timeout=30)
    assert r.returncode == 0, r.stderr
    last = log.read_text().splitlines()[-1].split()
    assert last[-3:] == ["received", "abc123", "262144"]


def _mtu_result(best=1430, confirm_ok=True, direct=False, complete=True):
    return {"server_ok": True, "setup": "hotspot", "restore": {"setup_restored": True},
            "sweep": {"best": best, "complete": complete, "direct": direct, "stop": "x"},
            "confirm": {"ok": confirm_ok, "reason": "the confirm from your laptop wasn't done in time"}}


def test_a_confirmed_size_is_saved_to_the_profile(env):
    runner = FakeRunner([("-g gsm.mtu", "1500\n", 0)])
    ctx, ui = ctx_for([], runner)
    assert fs._apply_mtu_result(ctx, "Quectel", _mtu_result())[0] == "pass"
    assert runner.ran("sudo -n nmcli connection modify Quectel gsm.mtu 1430")


def test_an_unconfirmed_size_is_not_saved(env):
    runner = FakeRunner([("-g gsm.mtu", "1420\n", 0)])
    ctx, ui = ctx_for([], runner)
    status, msg = fs._apply_mtu_result(ctx, "Quectel", _mtu_result(confirm_ok=False))
    assert status == "fail" and "wasn't done" in msg
    assert not runner.ran("modify Quectel gsm.mtu")


@pytest.mark.parametrize("current,saved", [("auto", "1460"), ("1500", "1460"), ("1420", None)])
def test_a_direct_path_caps_the_profile_but_keeps_a_value_under_the_cap(env, current, saved):
    runner = FakeRunner([("-g gsm.mtu", current + "\n", 0)])
    ctx, ui = ctx_for([], runner)
    status, _ = fs._apply_mtu_result(ctx, "Quectel", _mtu_result(best=1380, direct=True, complete=False))
    assert status == "warn"
    assert bool(runner.ran("modify Quectel gsm.mtu")) == bool(saved)
    if saved:
        assert runner.ran(f"modify Quectel gsm.mtu {saved}")


def test_the_check_starts_as_root_and_stores_only_the_codes_hash(env, monkeypatch):
    from tools import cellular_mtu_check as mtu

    monkeypatch.setattr(mtu, "STATE_DIR", str(env / "state"))

    def started(argv):
        unit = argv[-1]
        os.makedirs(mtu.state_dir(unit))
        with open(mtu.result_path(unit), "w") as f:
            json.dump(_mtu_result(), f)
        return ""
    runner = FakeRunner([("tailscale status --json", json.dumps({"Self": {"DNSName": "ufo-099.example.ts.net."}}), 0),
                         ("cellular_mtu_check.py job", started, 0)])
    ctx, ui = ctx_for(["y"], runner)
    ctx.session.values["setup_connection"] = "hotspot"
    res = fs._cellular_mtu_test(ctx, "Quectel")
    assert res["sweep"]["best"] == 1430
    start = runner.ran("systemd-run")[0]
    assert "User=pi" not in start and "RuntimeMaxSec=%d" % mtu.JOB_KILL_S in start
    assert "TimeoutStopSec=%d" % mtu.JOB_STOP_S in start
    unit = ctx.session.values["mtu_job_unit"]
    assert mtu.UNIT_RE.match(unit) and start.endswith(f"mtu_check {unit}") and f"--unit={unit}" in start
    spec = json.load(open(os.path.join(ctx.session.path, "mtu_check", "job.json")))
    nonce = re.search(r"confirm ([0-9a-f]+)'", ctx.session.values["mtu_confirm_command"]).group(1)
    assert spec == {"conn": "Quectel", "setup": "hotspot", "nonce_hash": mtu.nonce_hash(nonce)}
    assert any("ssh pi@ufo-099.example.ts.net true" in o for o in ui.output)


def test_a_rerun_shows_the_running_check_instead_of_starting_another(env, monkeypatch):
    from tools import cellular_mtu_check as mtu
    monkeypatch.setattr(mtu, "STATE_DIR", str(env / "state"))
    ctx, ui = ctx_for(["n"], FakeRunner([("systemctl is-active field-setup-mtu-1-ab", "active\n", 0)]))
    ctx.session.values["mtu_job_unit"] = "field-setup-mtu-1-ab"
    ctx.session.values["mtu_confirm_command"] = "ssh pi@x 'status' && ..."
    monkeypatch.setattr(fs, "wait_mtu_result", lambda c, unit: {"waited": unit})
    assert fs._cellular_mtu_test(ctx, "Quectel") == {"waited": "field-setup-mtu-1-ab"}
    assert not ctx._run.ran("systemd-run")
    assert any("still running" in o for o in ui.output) and any("ssh pi@x" in o for o in ui.output)


def test_a_check_that_ended_without_a_result_is_reported_and_can_start_again(env, monkeypatch):
    from tools import cellular_mtu_check as mtu
    monkeypatch.setattr(mtu, "STATE_DIR", str(env / "state"))
    ctx, ui = ctx_for([], FakeRunner([("systemctl is-active", "inactive\n", 3)]))
    res = fs.wait_mtu_result(ctx, "field-setup-mtu-1-ab")
    assert res["no_result"] and "without a result" in res["error"]
    assert mtu.decide(res, "1420")[:2] == ("fail", None)
    # On a rerun, starting again is the default
    asked = []
    ctx.ui.yes_no = lambda prompt, default=None: asked.append((prompt, default)) or False
    ctx.session.values["mtu_job_unit"] = "field-setup-mtu-1-ab"
    assert fs._cellular_mtu_test(ctx, "Quectel")["no_result"]
    assert asked[0][0].strip().startswith("Check cellular again") and asked[0][1] is True


def test_a_slow_systemctl_answer_isnt_taken_for_an_ended_check(env):
    ctx, ui = ctx_for([], FakeRunner([("systemctl is-active", "", 124)]))
    assert fs._mtu_job_running(ctx, "field-setup-mtu-1-ab")
    ctx, ui = ctx_for([], FakeRunner([("systemctl is-active", "inactive\n", 3)]))
    assert not fs._mtu_job_running(ctx, "field-setup-mtu-1-ab")


def test_a_check_that_couldnt_start_doesnt_leave_the_rerun_waiting(env, monkeypatch):
    from tools import cellular_mtu_check as mtu
    monkeypatch.setattr(mtu, "STATE_DIR", str(env / "state"))
    runner = FakeRunner([("systemd-run", "", 1)])
    ctx, ui = ctx_for(["y"], runner)
    res = fs._cellular_mtu_test(ctx, "Quectel")
    assert res == {"error": "the background check couldn't be started"}
    assert "mtu_job_unit" not in ctx.session.values
    assert not runner.ran("systemctl is-active")


def test_a_profile_that_cant_be_changed_fails_the_step(env):
    runner = FakeRunner([("-g gsm.mtu", "1500\n", 0), ("connection modify", "", 1)])
    ctx, ui = ctx_for([], runner)
    status, msg = fs._apply_mtu_result(ctx, "Quectel", _mtu_result())
    assert status == "fail" and "couldn't be changed" in msg


def test_a_check_that_stopped_before_cellular_says_not_tested(env, monkeypatch):
    ctx, ui = ctx_for([], FakeRunner(NODE + [("-g gsm.mtu", "1420\n", 0)]))
    ui.yes_no = lambda prompt, default=None: "Check cellular" in prompt
    monkeypatch.setattr(fs, "_site_wifi_test", lambda c: {"site": "site", "ok": True})
    monkeypatch.setattr(fs, "_cellular_mtu_test", lambda c, conn: {"error": "the app (ticktalk) is running"})
    res = fs.step_connectivity(ctx)
    assert any("Cellular: not tested" in o for o in ui.output)
    assert not any("did not reach the server" in o for o in ui.output)
    assert res.values["connectivity"]["cellular"] is None


def test_a_failed_mtu_check_fails_the_connectivity_step(env, monkeypatch):
    ctx, ui = ctx_for([], FakeRunner(NODE + [("-g gsm.mtu", "1420\n", 0)]))
    ui.yes_no = lambda prompt, default=None: "Check cellular" in prompt
    monkeypatch.setattr(fs, "_site_wifi_test", lambda c: {"site": "site", "ok": True})
    monkeypatch.setattr(fs, "_cellular_mtu_test", lambda c, conn: _mtu_result(confirm_ok=False))
    res = fs.step_connectivity(ctx)
    assert res.status == "fail" and "Cellular MTU:" in res.message
    assert res.values["connectivity"]["cellular_mtu"]["status"] == "fail"


def test_declining_the_mtu_check_warns_that_cellular_is_untested(env, monkeypatch):
    ctx, ui = ctx_for([], FakeRunner(NODE))
    ui.yes_no = lambda prompt, default=None: False
    monkeypatch.setattr(fs, "_site_wifi_test", lambda c: {"site": "site", "ok": True})
    monkeypatch.setattr(fs, "lora_assess", lambda c, **k: {"healthy": True, "margin_db": 10, "gateways": 1})
    res = fs.step_connectivity(ctx)
    assert res.status == "warn" and "not checked" in res.message


# ── resume, and starting over without losing finished steps (007, 2026-12-06) ─

class Args:
    dry_run = False
    new = False


def _unfinished(done=("start", "health", "new_site"), running=None):
    old = fs.Session.new()
    for i in done:
        old.data["steps"][i] = {"status": "pass", "message": "ok"}
    old.values["initial"] = {"ticktalk_enabled": True, "hold_awake": None, "hold_flag": False}
    old.values["site"] = {"mount_height_m": 2.5}
    if running:
        old.start_step(running)
    old.save()
    return old


def test_the_resume_prompt_says_what_is_done_and_what_was_cut_short(env):
    old = _unfinished(running="magnetometer")
    ui = fs.ScriptedUI([""])                        # Enter: continue
    assert cli.pick_session(ui, Args()).path == old.path
    text = "\n".join(ui.output)
    assert "start, health, new_site" in text and "Next step:" in text
    assert "stopped during 'magnetometer'" in text


def test_a_new_session_can_keep_the_finished_steps(env):
    old = _unfinished()
    ui = fs.ScriptedUI(["n", "y"])                  # don't continue; keep the finished steps
    new = cli.pick_session(ui, Args())
    assert new.path != old.path
    assert new.done_steps() == ["start", "health", "new_site"]
    assert new.values["site"] == {"mount_height_m": 2.5}
    assert fs.Session.latest_unfinished().path == new.path      # the old one isn't offered again
    assert fs.Session.load(old.path).data["set_aside"]["for"] == os.path.basename(new.path)


def test_starting_over_says_what_runs_again_and_keeps_how_the_unit_was(env):
    old = _unfinished()
    ui = fs.ScriptedUI(["n", "n"])
    new = cli.pick_session(ui, Args())
    assert new.done_steps() == []
    # Putting the unit back depends on how it was before setup, not how setup left it
    assert new.values["initial"] == old.values["initial"] and "site" not in new.values
    assert any("including start, health, new_site" in line for line in ui.output)
    assert any("its steps run again" in line for line in ui.output)


def test_new_on_the_command_line_still_says_what_it_sets_aside(env):
    _unfinished()
    args = Args()
    args.new = True
    ui = fs.ScriptedUI([""])                        # Enter at "Keep ...?": no, for --new
    new = cli.pick_session(ui, args)
    assert not [p for p in ui.output if "Continue it?" in p]
    assert new.done_steps() == [] and new.values["initial"]


def test_a_step_cut_short_leaves_a_note_and_a_finished_one_clears_it(env):
    ctx, _ = ctx_for([], FakeRunner(NODE))

    def killed(c):
        assert c.session.data["running"]["step"] == "demo"
        raise KeyboardInterrupt                     # stands in for the process ending
    with pytest.raises(KeyboardInterrupt):
        cli.run_step(ctx, fs.Step("demo", "A", "Demo", killed), 1)
    assert fs.Session.load(ctx.session.path).data["running"]["step"] == "demo"
    cli.run_step(ctx, fs.Step("demo", "A", "Demo", lambda c: fs.StepResult("pass", "ok")), 1)
    assert "running" not in fs.Session.load(ctx.session.path).data


def test_two_sessions_in_one_second_get_their_own_folders(env, monkeypatch):
    monkeypatch.setattr(fs.time, "strftime", lambda fmt, *a: "20261206-150600")
    a, b = fs.Session.new(), fs.Session.new()
    assert a.path != b.path and os.path.basename(b.path) == "20261206-150600-2"


def test_quitting_at_the_keep_question_leaves_the_old_session_offered(env):
    old = _unfinished()
    with pytest.raises(fs.Abort):
        cli.pick_session(fs.ScriptedUI(["n", "q"]), Args())
    assert fs.Session.latest_unfinished().path == old.path
    assert len(list((env / "field_setup").iterdir())) == 1        # no empty session left behind


def test_a_cut_short_step_that_already_has_a_result_isnt_said_to_run_again(env):
    old = _unfinished(done=("start", "health"), running="health")    # e.g. r after a warn, then killed
    ui = fs.ScriptedUI([""])
    assert cli.pick_session(ui, Args()).path == old.path
    text = "\n".join(ui.output)
    assert "runs again" not in text and "--step health" in text


def test_starting_over_sets_aside_every_older_unfinished_session(env):
    older = _unfinished(done=("start",))
    os.rename(older.path, os.path.join(os.path.dirname(older.path), "20200101-000000"))
    newer = _unfinished()
    new = cli.pick_session(fs.ScriptedUI(["n", "y"]), Args())
    new.data["finished"] = "x"
    new.save()
    assert fs.Session.latest_unfinished() is None                   # the older one isn't offered later
    assert fs.Session.load(os.path.join(os.path.dirname(newer.path), "20200101-000000")).data["set_aside"]


def test_kept_steps_bring_their_changes_for_the_summary(env):
    old = _unfinished()
    old.data["changes"] = [{"what": "set hold_awake = True", "ok": True, "dry_run": False}]
    old.save()
    new = cli.pick_session(fs.ScriptedUI(["n", "y"]), Args())
    assert [c["what"] for c in new.data["changes"]] == ["set hold_awake = True"]
    assert "Changes made: 1" in cli.summary(new)


def test_a_step_stopped_with_q_is_reported_as_stopped_not_cut_short(env):
    ctx, _ = ctx_for([], FakeRunner(NODE))

    def asks(c):
        c.ui.ask("  Anything?")                     # no answers left: q
        return fs.StepResult("pass", "ok")
    with pytest.raises(fs.Abort):
        cli.run_step(ctx, fs.Step("health", "A", "Check the node", asks), 1)
    ui = fs.ScriptedUI([""])
    cli.pick_session(ui, Args())
    assert any("You stopped it during 'health'" in line for line in ui.output)


# ── step order and skipping (007, 2026-12-06) ───────────────────────────────

def test_the_wiggle_test_is_a_bench_check_not_a_site_step(env):
    assert "wiggle" not in fs.STEP_IDS and "wiggle" in fs.BENCH_STEP_IDS
    assert fs.STEP_IDS.index("magnetometer") < fs.STEP_IDS.index("mount")


def test_the_wiggle_test_runs_on_its_own_with_step(env, monkeypatch):
    monkeypatch.setattr(fs, "WIGGLE_S", 0.05)
    (env / "repo" / "runtime_config.json").write_text(json.dumps({"hold_awake": True}))   # bench mode
    runner = FakeRunner(NODE)
    real_init = fs.Context.__init__
    monkeypatch.setattr(fs.Context, "__init__", lambda self, ui, session, **kw: real_init(
        self, ui, session, **dict(kw, runner=runner)))
    f = env / "answers.txt"
    f.write_text("\n")
    assert cli.main(["--dry-run", "--step", "wiggle", "--answers", str(f)]) == 0
    session = fs.Session.load(sorted((env / "field_setup").iterdir())[-1])
    assert session.data["steps"]["wiggle"]["status"] == "pass"


def test_a_secured_unit_skips_the_compass_calibration(env):
    runner = FakeRunner(NODE)
    ctx, ui = ctx_for(["n"], runner)                # not loose any more
    r = fs.step_magnetometer(ctx)
    assert r.status == "skip" and "before tightening" in r.message
    assert not runner.ran("bno055_calibration.py")
    assert any("loose" in line and "tightened" in line for line in ui.output)


def _step(fn, skippable=True):
    return fs.Step("demo", "A", "Demo", fn, skippable=skippable)


def test_s_at_a_prompt_skips_the_step_and_resume_doesnt_offer_it_again(env):
    def needs_the_spot(ctx):
        ctx.ui.pause("  Press Enter when you are there.")
        return fs.StepResult("pass", "done")
    ctx, _ = ctx_for(["s"], FakeRunner(NODE))
    assert cli.run_step(ctx, _step(needs_the_spot), 1) == "skip"
    assert ctx.session.data["steps"]["demo"]["status"] == "skip"
    assert ctx.ui.can_skip is False                 # only while the step runs


def test_s_after_a_failure_records_a_skip(env):
    ctx, ui = ctx_for(["s"], FakeRunner(NODE))
    assert cli.run_step(ctx, _step(lambda c: fs.StepResult("fail", "no signal")), 1) == "skip"
    st = ctx.session.data["steps"]["demo"]
    assert st["status"] == "skip" and "no signal" in st["message"]
    assert any("s = skip it" in line for line in ui.output)


def test_start_and_finish_cant_be_skipped(env):
    assert {s.id for s in fs.STEPS if not s.skippable} == {"start", "mount", "finish"}
    seen = []

    def asks(ctx):
        seen.append(ctx.ui.ask("  What is it mounted on?"))
        return fs.StepResult("fail", "x")
    ctx, ui = ctx_for(["s", "c"], FakeRunner(NODE))
    assert cli.run_step(ctx, _step(asks, skippable=False), 0) == "fail"
    assert seen == ["s"]                            # an answer, not a skip
    assert not any("s = skip it" in line for line in ui.output)


def test_finish_removes_the_bench_unit_marker(env, monkeypatch):
    flag = env / "bench-unit"
    flag.write_text("")
    monkeypatch.setattr(fs, "BENCH_FLAG", str(flag))
    wittypi = env / "wittypi"
    wittypi.mkdir()
    monkeypatch.setattr(fs, "WITTYPI_DIR", str(wittypi))
    runner = FakeRunner(NODE)
    ctx, _ = ctx_for({"bench-unit marker": "y"}, runner)
    fs.step_finish(ctx)
    assert runner.ran(f"sudo rm -f {flag}")
    assert [c for c in ctx.session.data["changes"] if "bench-unit" in c["what"]]
    # A rehearsal on a bench unit keeps it
    runner = FakeRunner(NODE)
    ctx, ui = ctx_for({"bench-unit marker": "n"}, runner)
    fs.step_finish(ctx)
    assert not runner.ran(f"sudo rm -f {flag}")
    assert any("remove it before this unit is deployed" in line for line in ui.output)


def test_a_power_off_between_visits_isnt_taken_for_a_mounting_fault(env):
    """Quit before mounting, sudo poweroff, resume another day: the restart was
    before the mount, so power at the mount passes."""
    (env / "wittyPi.log").write_text("System starts up\n")
    ctx, _ = ctx_for(["y"], FakeRunner(NODE))
    fs.step_start(ctx)
    ctx.session.values["start_boot_id"] = "an-earlier-boot"         # what a baseline at start would hold
    (env / "wittyPi.log").write_text("System starts up\nSystem starts up\n")   # the power-off and back on
    ctx.ui = fs.ScriptedUI(["", "2.5", "", "post", "", "n"])
    fs.step_mount(ctx)
    assert fs.step_power_mount(ctx).status == "pass"


def test_a_bench_check_has_its_own_session_never_offered_at_the_site(env, monkeypatch):
    monkeypatch.setattr(fs, "WIGGLE_S", 0.05)
    (env / "repo" / "runtime_config.json").write_text(json.dumps({"hold_awake": True}))   # bench mode
    runner = FakeRunner(NODE)
    real_init = fs.Context.__init__
    monkeypatch.setattr(fs.Context, "__init__", lambda self, ui, session, **kw: real_init(
        self, ui, session, **dict(kw, runner=runner)))
    first = fs.Session.new()                        # an unfinished site session, from earlier
    os.rename(first.path, os.path.join(os.path.dirname(first.path), "20200101-000000"))
    site = fs.Session.load(os.path.join(os.path.dirname(first.path), "20200101-000000"))
    f = env / "answers.txt"
    f.write_text("q\n")                             # stop the bench check at once
    cli.main(["--step", "wiggle", "--answers", str(f)])
    assert "wiggle" not in fs.Session.load(site.path).data["steps"]
    assert fs.Session.latest_unfinished().path == site.path
    f.write_text("\n")
    cli.main(["--step", "wiggle", "--answers", str(f)])
    bench = max((d for d in (env / "field_setup").iterdir() if d.name != os.path.basename(site.path)))
    text = (bench / "summary.txt").read_text()
    assert "Power wiggle test (bench" in text and "[ OK ]" in text


def _mounted(env):
    (env / "wittyPi.log").write_text("System starts up\n")
    ctx, _ = ctx_for(["", "2.5", "", "post", "", "n"], FakeRunner(NODE))
    fs.step_mount(ctx)
    return ctx


def _restart(env, monkeypatch, n=1):
    log = env / "wittyPi.log"
    log.write_text(log.read_text() + "System starts up\n" * n)
    monkeypatch.setattr(fs, "boot_id", lambda: "a-later-boot")


def test_a_stop_and_power_off_after_mounting_warns_instead_of_failing(env, monkeypatch):
    """Mounted, then q (the stop message suggests sudo poweroff), resumed another
    day: power at the mount can't tell that from a wiring fault, so it warns."""
    ctx = _mounted(env)
    ctx.session.values["stopped_after_mount"] = {"boot": fs.boot_id(), "restarts": 1}   # what the stop saves
    _restart(env, monkeypatch)
    r = fs.step_power_mount(ctx)
    assert r.status == "warn" and "If you didn't, treat this as a loose power connection" in r.message


def test_a_stop_before_mounting_doesnt_excuse_a_restart_after_it(env, monkeypatch):
    """q at coverage, resumed in the same boot, mounted, then a real power cut: fail."""
    stop = {"boot": fs.boot_id(), "restarts": 1}
    (env / "wittyPi.log").write_text("System starts up\n")
    ctx, _ = ctx_for(["", "2.5", "", "post", "", "n"], FakeRunner(NODE))
    ctx.session.values["stopped_after_mount"] = stop                # stopped before the mount
    fs.step_mount(ctx)
    _restart(env, monkeypatch)
    assert fs.step_power_mount(ctx).status == "fail"


def test_two_restarts_after_a_stop_fail(env, monkeypatch):
    """Switched off after the stop (one restart), then a power cut (a second): fail."""
    ctx = _mounted(env)
    ctx.session.values["stopped_after_mount"] = {"boot": fs.boot_id(), "restarts": 1}
    _restart(env, monkeypatch, n=2)
    assert fs.step_power_mount(ctx).status == "fail"


def test_resuming_in_the_stops_boot_means_a_later_restart_is_a_fault(env, monkeypatch):
    """Stopped after mounting, continued without switching off (same boot), then a
    real power cut before power at the mount: fail, not warn."""
    runner = FakeRunner(NODE)
    real_init = fs.Context.__init__
    monkeypatch.setattr(fs.Context, "__init__", lambda self, ui, session, **kw: real_init(
        self, ui, session, **dict(kw, runner=runner)))
    (env / "wittyPi.log").write_text("System starts up\n")
    s = fs.Session.new()
    s.values.update(mount_boot_id=fs.boot_id(), restarts_before_mount=1,
                    stopped_after_mount={"boot": fs.boot_id(), "restarts": 1})
    s.save()
    f = env / "answers.txt"
    f.write_text(json.dumps({"Continue it?": "", "Rejoin": "q"}))       # continue, then stop again
    cli.main(["--step", "connectivity", "--answers", str(f)])
    # the second stop is in the mount's boot, so it is recorded again
    values = fs.Session.load(s.path).values
    assert values["stopped_after_mount"] == {"boot": fs.boot_id(), "restarts": 1}
    f.write_text(json.dumps({"Continue it?": ""}))
    s2 = fs.Session.load(s.path)
    cli.main(["--step", "heading", "--answers", str(f)])               # continue in the same boot
    assert "stopped_after_mount" not in fs.Session.load(s2.path).values
    ctx = fs.Context(fs.ScriptedUI([]), fs.Session.load(s2.path), runner=runner)
    _restart(env, monkeypatch)
    assert fs.step_power_mount(ctx).status == "fail"


def test_a_reset_wittypi_log_doesnt_excuse_a_restart(env, monkeypatch):
    """The log missing or rotated since the stop: the count can't show one restart."""
    ctx = _mounted(env)
    ctx.session.values["stopped_after_mount"] = {"boot": fs.boot_id(), "restarts": 5}
    _restart(env, monkeypatch)                      # the log now holds 2 lines
    assert fs.step_power_mount(ctx).status == "fail"


def test_stopping_after_mounting_records_the_boot_and_restarts(env, monkeypatch):
    runner = FakeRunner(NODE)
    real_init = fs.Context.__init__
    monkeypatch.setattr(fs.Context, "__init__", lambda self, ui, session, **kw: real_init(
        self, ui, session, **dict(kw, runner=runner)))
    (env / "wittyPi.log").write_text("System starts up\n")
    s = fs.Session.new()
    s.values["mount_boot_id"] = fs.boot_id()
    s.save()
    f = env / "answers.txt"
    f.write_text(json.dumps({"Continue it?": "", "Rejoin": "q"}))
    cli.main(["--step", "connectivity", "--answers", str(f)])
    assert fs.Session.load(s.path).values["stopped_after_mount"] == {"boot": fs.boot_id(), "restarts": 1}


def test_stopping_a_bench_check_leaves_hold_awake_alone(env, monkeypatch):
    (env / "repo" / "runtime_config.json").write_text(json.dumps({"hold_awake": True}))
    monkeypatch.setattr(fs, "WIGGLE_S", 0.05)
    runner = FakeRunner(NODE)
    real_init = fs.Context.__init__
    monkeypatch.setattr(fs.Context, "__init__", lambda self, ui, session, **kw: real_init(
        self, ui, session, **dict(kw, runner=runner)))
    f = env / "answers.txt"
    f.write_text("q\ny\n")                          # stop; yes to anything asked after
    cli.main(["--step", "wiggle", "--answers", str(f)])
    assert not runner.ran("set_parameter('hold_awake', False)")
    session = fs.Session.load(sorted((env / "field_setup").iterdir())[-1])
    text = (session.path and open(os.path.join(session.path, "summary.txt")).read())
    assert "Start: keep the unit awake" not in text


def test_the_bench_wiggle_wont_run_on_a_unit_that_isnt_held(env, monkeypatch):
    monkeypatch.setattr(fs, "WIGGLE_S", 0.05)
    runner = FakeRunner(NODE)
    ctx, _ = ctx_for([""], runner)
    r = fs.step_wiggle(ctx)
    assert r.status == "fail" and "held awake" in r.message
    assert not runner.ran("vcgencmd")                   # the test didn't start


def test_mount_cant_be_skipped(env):
    assert not next(s for s in fs.STEPS if s.id == "mount").skippable


def test_stop_at_the_r_c_s_q_question_isnt_a_skip(env):
    ctx, _ = ctx_for(["stop", "c"], FakeRunner(NODE))
    assert cli.run_step(ctx, _step(lambda c: fs.StepResult("fail", "x")), 1) == "fail"


def _stop_main(env, monkeypatch, runner):
    real_init = fs.Context.__init__
    monkeypatch.setattr(fs.Context, "__init__", lambda self, ui, session, **kw: real_init(
        self, ui, session, **dict(kw, runner=runner)))
    f = env / "answers.txt"
    f.write_text(json.dumps({"Continue it?": "", "Rejoin": "q"}))
    cli.main(["--step", "connectivity", "--answers", str(f)])


def test_a_second_stop_and_power_off_on_a_later_visit_still_only_warns(env, monkeypatch):
    """Mount, q, power off; resume another day, q again, power off; resume: two
    restarts, each after a stop, so power at the mount warns, not fails."""
    runner = FakeRunner(NODE)
    log = env / "wittyPi.log"
    log.write_text("System starts up\n")
    s = fs.Session.new()
    s.values.update(mount_boot_id=fs.boot_id(), restarts_before_mount=1)
    s.save()
    _stop_main(env, monkeypatch, runner)                            # stop 1, in the mount's boot
    log.write_text(log.read_text() + "System starts up\n")
    monkeypatch.setattr(fs, "boot_id", lambda: "boot-2")            # power-off 1
    _stop_main(env, monkeypatch, runner)                            # stop 2, on the later visit
    assert fs.Session.load(s.path).values["stopped_after_mount"] == {"boot": "boot-2", "restarts": 2}
    log.write_text(log.read_text() + "System starts up\n")
    monkeypatch.setattr(fs, "boot_id", lambda: "boot-3")            # power-off 2
    ctx = fs.Context(fs.ScriptedUI([]), fs.Session.load(s.path), runner=runner)
    assert fs.step_power_mount(ctx).status == "warn"


def test_a_power_cut_before_a_later_stop_isnt_excused_by_it(env, monkeypatch):
    """Mount, then a power cut (no stop); resume, q, power off: the cut had no stop
    before it, so the later stop is not recorded and power at the mount fails."""
    runner = FakeRunner(NODE)
    log = env / "wittyPi.log"
    log.write_text("System starts up\n")
    s = fs.Session.new()
    s.values.update(mount_boot_id=fs.boot_id(), restarts_before_mount=1)
    s.save()
    log.write_text(log.read_text() + "System starts up\n")
    monkeypatch.setattr(fs, "boot_id", lambda: "boot-2")            # the power cut
    _stop_main(env, monkeypatch, runner)
    assert "stopped_after_mount" not in fs.Session.load(s.path).values
    log.write_text(log.read_text() + "System starts up\n")
    monkeypatch.setattr(fs, "boot_id", lambda: "boot-3")
    ctx = fs.Context(fs.ScriptedUI([]), fs.Session.load(s.path), runner=runner)
    assert fs.step_power_mount(ctx).status == "fail"


# ── connectivity: no mDot, no rejoin, Wi-Fi-only units (007, 2026-12-06) ────

MDOT_SILENT = [("mdot_answers(get_lora_handler", "false\n", 0)]


def _asked(ui):
    asked = []
    ui.yes_no = lambda prompt, default=None: (asked.append(prompt), False)[1]
    return asked


def test_connectivity_skips_the_rejoin_and_checks_when_the_mdot_is_silent(env):
    runner = FakeRunner(MDOT_SILENT + NODE)
    ctx, ui = ctx_for([], runner)
    asked = _asked(ui)
    res = fs.step_connectivity(ctx)
    assert not [p for p in asked if "Rejoin" in p]
    assert not runner.ran("h.assess(") and not runner.ran("--rejoin")
    assert res.values["connectivity"]["mdot_answers"] is False
    assert "LoRa transceiver (mDot)" in res.message and "weak" not in res.message


def test_coverage_names_a_silent_mdot_instead_of_weak_lora(env):
    silent = json.dumps({"healthy": False, "reason": "can't reach the LoRa transceiver (mDot): it doesn't answer",
                         "mdot_answers": False, "gateways": 0}) + "\n"
    runner = FakeRunner([("probe_mdot=True", silent, 0)] + NODE)
    ctx, _ = ctx_for([""], runner)
    res = fs.step_coverage(ctx)
    assert res.status == "warn"
    assert "LoRa transceiver (mDot)" in res.message and "weak" not in res.message
    assert "rely on cellular" in res.message                 # no site Wi-Fi configured

    # A Wi-Fi-only unit has no cellular to fall back on (null reads as Wi-Fi only too)
    for cell in ("", None):
        (env / "repo" / "runtime_config.json").write_text(json.dumps({"ip_upload": {"cellular_connection": cell}}))
        ctx, _ = ctx_for([""], runner)
        res = fs.step_coverage(ctx)
        assert "cellular" not in res.message.replace("(no cellular)", "") and "no way to send data" in res.message


def test_coverage_on_a_wifi_only_unit_with_no_signal_doesnt_promise_cellular(env):
    (env / "repo" / "runtime_config.json").write_text(json.dumps({"ip_upload": {"cellular_connection": ""}}))
    weak = json.dumps({"healthy": False, "reason": "not joined", "gateways": 0}) + "\n"
    ctx, _ = ctx_for([""], FakeRunner([("probe_mdot=True", weak, 0)] + NODE))
    res = fs.step_coverage(ctx)
    assert "rely on cellular" not in res.message and "no way to send data" in res.message


def test_declining_the_rejoin_says_the_checks_are_of_the_current_link(env):
    runner = FakeRunner([("mdot_answers(get_lora_handler", "true\n", 0)] + NODE)
    ctx, ui = ctx_for([], runner)
    _asked(ui)
    fs.step_connectivity(ctx)
    assert not runner.ran("--rejoin")
    assert any("Not rejoining: checking the link as it is now" in line for line in ui.output)


def test_a_wifi_only_unit_isnt_offered_a_cellular_test(env):
    (env / "repo" / "runtime_config.json").write_text(json.dumps({"ip_upload": {"cellular_connection": ""}}))
    runner = FakeRunner(NODE)
    ctx, ui = ctx_for([], runner)
    asked = _asked(ui)
    res = fs.step_connectivity(ctx)
    assert not [p for p in asked if "cellular" in p.lower()]
    assert not runner.ran("cellular_up")
    assert "cellular" not in res.values["connectivity"]
    assert any("Wi-Fi only" in line for line in ui.output)


def test_a_unit_with_the_default_cellular_profile_is_still_offered_the_test(env):
    runner = FakeRunner(NODE)
    ctx, ui = ctx_for([], runner)
    asked = _asked(ui)
    fs.step_connectivity(ctx)
    assert [p for p in asked if "Check cellular" in p]


def test_when_the_mdot_cant_be_asked_connectivity_rejoins_and_checks_as_before(env):
    """No daemon, or one that didn't reply: None, which is not 'silent'."""
    runner = FakeRunner([("mdot_answers(get_lora_handler", "null\n", 0)] + NODE)
    ctx, ui = ctx_for([], runner)
    asked = []
    ui.yes_no = lambda prompt, default=None: (asked.append(prompt), "Rejoin" in prompt)[1]
    res = fs.step_connectivity(ctx)
    assert [p for p in asked if "Rejoin" in p] and runner.ran("--rejoin")
    assert len(runner.ran("h.assess(")) == 3
    assert res.values["connectivity"]["mdot_answers"] is None


@pytest.mark.parametrize("out,rc,want", [("true\n", 0, True), ("false\n", 0, False), ("null\n", 0, None),
                                         ('{"a": 1}\n', 0, None), ("", 0, None), ("Traceback\n", 1, None),
                                         ("noise\ntrue\n", 0, True)])
def test_the_mdot_probe_reads_only_a_true_or_false_answer(env, out, rc, want):
    ctx, _ = ctx_for([], FakeRunner([("mdot_answers(get_lora_handler", out, rc)] + NODE))
    assert fs.mdot_answers(ctx) is want


def test_a_silent_mdot_with_working_wifi_warns_and_names_the_path(env, monkeypatch):
    runner = FakeRunner(MDOT_SILENT + NODE)
    ctx, ui = ctx_for([], runner)
    _asked(ui)
    monkeypatch.setattr(fs, "_site_wifi_test", lambda c: {"site": "site", "ok": True})
    res = fs.step_connectivity(ctx)
    assert res.status == "warn"
    assert "LoRa transceiver (mDot)" in res.message and "site Wi-Fi" in res.message


# ── a run ended by a hangup (SIGHUP), SIGTERM or Ctrl-C ───────────────────────

def _one_step_setup(env, monkeypatch, fn):
    import signal as _signal
    step = fs.Step("demo", "A", "Demo", fn)
    monkeypatch.setattr(fs, "STEPS", [step])
    monkeypatch.setattr(fs, "STEP_IDS", ["demo"])
    f = env / "answers.json"
    f.write_text(json.dumps({}))
    return ["--answers", str(f)], _signal


@pytest.mark.parametrize("signame, code", [("SIGHUP", 129), ("SIGTERM", 143)])
def test_a_hangup_saves_the_session_and_runs_the_steps_clean_up(env, monkeypatch, signame, code):
    """Python's default for SIGHUP ends the process with no finally blocks and nothing
    saved (a dropped SSH session on 007, 2026-12-06)."""
    cleaned = []

    def fn(ctx):
        try:
            os.kill(os.getpid(), getattr(sig, signame))
            raise AssertionError("not reached: the signal ends the step")
        finally:
            cleaned.append(True)
    argv, sig = _one_step_setup(env, monkeypatch, fn)
    before = sig.getsignal(sig.SIGHUP), sys.stdout
    assert cli.main(argv) == code
    assert cleaned == [True]
    s = fs.Session.latest_unfinished()
    assert s.data["running"] == dict(s.data["running"], step="demo", ended=signame)
    assert "stopped" not in s.data["running"]          # not a q: power at the mount isn't told otherwise
    assert "stopped_after_mount" not in s.values
    assert f"ended by {signame} during demo" in open(os.path.join(s.path, "setup.log")).read()
    assert os.path.exists(os.path.join(s.path, "summary.txt"))
    assert not [n for n in os.listdir(s.path) if n.endswith(".tmp")]
    assert (sig.getsignal(sig.SIGHUP), sys.stdout) == before     # put back for whoever called main


def test_a_step_catching_exception_doesnt_swallow_the_hangup(env, monkeypatch):
    asked = []

    def fn(ctx):
        try:
            os.kill(os.getpid(), sig.SIGHUP)
        except Exception:                               # noqa: BLE001 - what many steps do
            return fs.StepResult("fail", "swallowed")
        asked.append(ctx.ui.ask("Still there?"))       # nobody is: never asked
        return fs.StepResult("pass", "ok")
    argv, sig = _one_step_setup(env, monkeypatch, fn)
    assert cli.main(argv) == 129
    assert asked == []
    assert "demo" not in fs.Session.latest_unfinished().data["steps"]


def test_ctrl_c_saves_the_session_instead_of_a_traceback(env, monkeypatch):
    def fn(ctx):
        raise KeyboardInterrupt
    argv, _ = _one_step_setup(env, monkeypatch, fn)
    assert cli.main(argv) == 130
    assert fs.Session.latest_unfinished().data["running"]["ended"] == "Ctrl-C"


def test_resume_after_a_hangup_says_the_connection_dropped(env):
    s = fs.Session.new()
    s.data["running"] = {"step": "wiggle", "at": "12:00", "ended": "SIGHUP"}
    s.save()
    ui = fs.ScriptedUI(["y"])

    class Args:
        dry_run = new = False
    assert cli.pick_session(ui, Args()).path == s.path
    assert any("The connection dropped during 'wiggle'" in line for line in ui.output)


def test_a_hangup_during_a_save_waits_until_the_file_is_in_place(env, monkeypatch):
    import signal as _signal
    s = fs.Session.new()
    s.data["note"] = "before"

    def handler(signum, frame):
        fs.hangup("SIGHUP")
    old = _signal.signal(_signal.SIGHUP, handler)
    real_dump = json.dump

    def dump(obj, f, **kw):
        os.kill(os.getpid(), _signal.SIGHUP)            # arrives halfway through the save
        real_dump(obj, f, **kw)
    monkeypatch.setattr(fs.json, "dump", dump)
    try:
        with pytest.raises(fs.Hangup):
            s.save()
    finally:
        _signal.signal(_signal.SIGHUP, old)
    monkeypatch.setattr(fs.json, "dump", real_dump)
    assert fs.Session.load(s.path).data["note"] == "before"
    assert not [n for n in os.listdir(s.path) if n.endswith(".tmp")]


@pytest.fixture
def _clear_hangup():
    fs._HANGUP.update(pending=None, signalled=None)
    yield
    fs._HANGUP.update(pending=None, signalled=None)


def _eof(prompt):
    raise EOFError


def test_end_of_input_followed_by_sighup_is_a_hangup_not_a_stop(monkeypatch, _clear_hangup):
    """A dropped SSH session can give EOF just before its SIGHUP; taken as q, power at
    the mount would read it as a deliberate stop (a planned power-off)."""
    waited = []

    def sleep(s):                                  # the SIGHUP arrives during the grace
        waited.append(s)
        fs.hangup("SIGHUP")
    monkeypatch.setattr(fs.time, "sleep", sleep)
    with pytest.raises(fs.Hangup):
        fs.TerminalUI(inp=_eof, out=lambda t: None).ask("Ready?")
    assert waited == [fs.TerminalUI.hangup_grace_s]


def test_end_of_input_alone_is_still_a_stop(monkeypatch, _clear_hangup):
    monkeypatch.setattr(fs.time, "sleep", lambda s: None)
    with pytest.raises(fs.Abort):
        fs.TerminalUI(inp=_eof, out=lambda t: None).ask("Ready?")


def test_a_prompt_after_a_hangup_is_a_hangup_too(monkeypatch, _clear_hangup):
    """A step's clean-up that asks something after the SIGHUP must not turn it into q."""
    monkeypatch.setattr(fs.time, "sleep", lambda s: pytest.fail("no wait: the signal came already"))
    fs._HANGUP["signalled"] = "SIGHUP"
    with pytest.raises(fs.Hangup):
        fs.TerminalUI(inp=_eof, out=lambda t: None).ask("Ready?")


def test_a_lost_terminal_is_a_hangup(monkeypatch, _clear_hangup):
    def eio(prompt):
        raise OSError(5, "Input/output error")
    monkeypatch.setattr(fs.time, "sleep", lambda s: None)
    with pytest.raises(fs.Hangup):
        fs.TerminalUI(inp=eio, out=lambda t: None).ask("Ready?")
    # and a clean-up prompt after it that sees plain EOF is a hangup too, not q
    with pytest.raises(fs.Hangup):
        fs.TerminalUI(inp=_eof, out=lambda t: None).ask("Put it back?")


def test_main_leaves_no_hangup_behind(env, monkeypatch):
    def fn(ctx):
        os.kill(os.getpid(), sig.SIGHUP)
    argv, sig = _one_step_setup(env, monkeypatch, fn)
    assert cli.main(argv) == 129
    assert fs._HANGUP == {"saving": 0, "pending": None, "signalled": None}


def test_a_hangup_while_a_step_starts_still_notes_it(env, monkeypatch):
    """start_step's save can raise a held hangup: the note still says how the run ended."""
    real = fs.Session.start_step

    def start_step(self, step_id):
        real(self, step_id)
        raise fs.Hangup("SIGHUP")
    monkeypatch.setattr(fs.Session, "start_step", start_step)
    argv, _ = _one_step_setup(env, monkeypatch, lambda c: fs.StepResult("pass", "ok"))
    assert cli.main(argv) == 129
    assert fs.Session.latest_unfinished().data["running"]["ended"] == "SIGHUP"


def test_a_hangup_while_a_bench_session_opens_is_closed_properly(env, monkeypatch):
    real = fs.Session.save
    calls = []

    def save(self):
        real(self)
        calls.append(1)
        if self.data.get("bench") and len(calls) == 2:      # the save marking it a bench run
            raise fs.Hangup("SIGHUP")
    monkeypatch.setattr(fs.Session, "save", save)
    monkeypatch.setattr(fs, "BENCH_STEPS", [fs.Step("wiggle", "A", "Wiggle", lambda c: fs.StepResult("pass", "ok"))])
    monkeypatch.setattr(fs, "BENCH_STEP_IDS", ["wiggle"])
    assert cli.main(["--step", "wiggle"]) == 129


def test_a_save_error_hidden_by_a_held_hangup_is_logged(env, monkeypatch):
    """A save that fails while a hangup is held raises the Hangup: the error itself
    must still reach setup.log (GLM review of #395)."""
    real = fs.Session._save
    state = {"fail": False}

    def _save(self):
        if state["fail"]:
            state["fail"] = False
            fs.hangup("SIGHUP")                         # held: a save is running
            raise OSError(28, "No space left on device")
        real(self)
    monkeypatch.setattr(fs.Session, "_save", _save)

    def fn(ctx):
        state["fail"] = True
        ctx.session.save()
    argv, _ = _one_step_setup(env, monkeypatch, fn)
    assert cli.main(argv) == 129
    log = open(os.path.join(fs.Session.latest_unfinished().path, "setup.log")).read()
    assert "No space left on device" in log


def test_a_full_card_doesnt_turn_the_hangup_exit_into_a_traceback(env, monkeypatch):
    """With the card full, the closing log lines and save fail too: the run still
    exits with the signal's status (GLM review of 2a74924)."""
    def fn(ctx):
        def full(*a, **k):
            raise OSError(28, "No space left on device")
        monkeypatch.setattr(fs.Session, "log", full)
        monkeypatch.setattr(fs.Session, "_save", full)
        os.kill(os.getpid(), sig.SIGHUP)
    argv, sig = _one_step_setup(env, monkeypatch, fn)
    assert cli.main(argv) == 129


def test_signals_during_the_close_dont_cut_it_short(env, monkeypatch):
    """Ctrl-C, then a second Ctrl-C or the connection dropping while the run closes
    (GLM review of 7adb1e8): the close finishes and the handlers are put back."""
    import signal as _signal
    real_log = fs.Session.log
    sent = []

    def log(self, text):
        if text.startswith("ended by") and not sent:
            sent.append(1)
            os.kill(os.getpid(), _signal.SIGINT)
            os.kill(os.getpid(), _signal.SIGHUP)
        real_log(self, text)
    monkeypatch.setattr(fs.Session, "log", log)

    def fn(ctx):
        raise KeyboardInterrupt
    argv, _ = _one_step_setup(env, monkeypatch, fn)
    before = {s: _signal.getsignal(s) for s in (_signal.SIGINT, _signal.SIGHUP, _signal.SIGTERM)}
    assert cli.main(argv) == 130
    assert os.path.exists(os.path.join(fs.Session.latest_unfinished().path, "summary.txt"))
    assert {s: _signal.getsignal(s) for s in before} == before


def test_clock_offset_uses_x_server_time_never_date(monkeypatch):
    # API #327: an unsynchronized server leaves X-Server-Time out; its Date may be wrong
    import types
    import requests
    from tools import transmit_ip
    monkeypatch.setattr(transmit_ip, "IPTransmitter", lambda: types.SimpleNamespace(server_url="https://api"))
    headers = {"Date": "Thu, 01 Jan 2032 00:00:00 GMT"}
    monkeypatch.setattr(requests, "get", lambda url, timeout: types.SimpleNamespace(headers=headers))
    monkeypatch.setattr(fs.time, "time", lambda: 2_000_000_000.0)
    assert fs.clock_offset_s() is None
    headers["X-Server-Time"] = "2000000012.500"
    assert fs.clock_offset_s() == pytest.approx(12.5)
    headers["X-Server-Time"] = "nan"
    assert fs.clock_offset_s() is None


# ── time zone: set at the bench or in phase A, with the unit held ──

def _readback(zone="America/New_York", rtc=0.4, armed=2_000_003_600.0, expected=2_000_003_600.0,
              shutdown=False, schedule=True):
    return json.dumps({"zone": {"zone": zone, "wanted": zone, "utc_offset_min": -300, "match": True},
                       "rtc_offset_s": rtc, "armed": armed, "shutdown_armed": shutdown,
                       "schedule": schedule, "expected": expected}) + "\n"


def _utc_unit(env):
    (env / "localtime").unlink()
    (env / "localtime").symlink_to(env / "zoneinfo" / "Etc/UTC")
    (env / "timezone").unlink()
    (env / "repo" / "runtime_config.json").write_text(json.dumps({"hold_awake": True}))


def test_the_zone_steps_are_in_both_lists(env):
    assert "timezone" in fs.BENCH_STEP_IDS and "timezone" not in fs.STEP_IDS
    assert fs.STEP_IDS.index("timezone_check") == fs.STEP_IDS.index("health") + 1


def test_the_zone_is_not_changed_on_a_unit_that_isn_t_held(env):
    _utc_unit(env)
    (env / "repo" / "runtime_config.json").write_text("{}")
    runner = FakeRunner()
    ctx, _ = ctx_for([], runner)
    r = fs.step_timezone(ctx)
    assert r.status == "fail" and "held" in r.message
    assert not runner.ran("sudo")


def test_a_unit_already_in_its_zone_is_left_alone(env):
    (env / "repo" / "runtime_config.json").write_text(json.dumps({"hold_awake": True}))
    runner = FakeRunner()
    ctx, _ = ctx_for([""], runner)                      # the default: the wanted zone
    r = fs.step_timezone(ctx)
    assert r.status == "pass" and r.values["changed"] is False
    assert not runner.ran("sudo")
    ctx, _ = ctx_for([], runner)                        # phase A asks nothing then
    assert fs.step_timezone_check(ctx).status == "pass"


def _readbacks(*rtc_offsets):
    """A readback answer per call, in turn (the last one repeats)."""
    seen = []

    def answer(argv):
        rtc = rtc_offsets[min(len(seen), len(rtc_offsets) - 1)]
        seen.append(rtc)
        return _readback(rtc=rtc, armed=None, expected=None, schedule=False)
    return answer


def test_a_zone_that_matches_with_the_rtc_still_in_the_old_zone_is_finished(env):
    # An earlier change stopped after timedatectl (the RTC rewrite failed, or the session
    # dropped): the rerun sees the zone match, but the RTC is 5 h off (UTC fields)
    (env / "repo" / "runtime_config.json").write_text(json.dumps({"hold_awake": True}))
    runner = FakeRunner([("armed_startup", _readbacks(5 * 3600.0, 0.4), 0)])
    ctx, _ = ctx_for(["", "y"], runner)
    r = fs.step_timezone(ctx)
    assert r.status == "pass" and r.values.get("changed") is True, r.message
    order = ["clear_shutdown_time", "clear_startup_time", "set-timezone America/New_York", "system_to_rtc"]
    at = [next(i for i, c in enumerate(runner.calls) if sub in c) for sub in order]
    assert at == sorted(at), runner.calls


def test_declining_to_finish_a_cut_short_zone_change_fails_and_changes_nothing(env):
    (env / "repo" / "runtime_config.json").write_text(json.dumps({"hold_awake": True}))
    runner = FakeRunner([("armed_startup", _readbacks(-5 * 3600.0), 0)])
    ctx, _ = ctx_for(["", "n"], runner)
    r = fs.step_timezone(ctx)
    assert r.status == "fail" and "old zone" in r.message and r.values["rtc_offset_s"] == -5 * 3600.0
    assert not runner.ran("system_to_rtc") and not runner.ran("clear_startup_time")


@pytest.mark.parametrize("rtc", [0.4, -45.0, fs.ZONE_RTC_STALE_S - 1, 2000.0, -1550.0])
# the last two: big, but not near a whole number of quarter hours (a wrong clock, not a zone)
def test_ordinary_rtc_drift_doesnt_redo_the_zone_change(env, rtc):
    (env / "repo" / "runtime_config.json").write_text(json.dumps({"hold_awake": True}))
    runner = FakeRunner([("armed_startup", _readbacks(rtc), 0)])
    ctx, _ = ctx_for([""], runner)
    r = fs.step_timezone(ctx)
    assert r.status == "pass" and r.values["changed"] is False
    assert not runner.ran("sudo")


def test_phase_a_also_finishes_a_cut_short_zone_change(env):
    (env / "repo" / "runtime_config.json").write_text(json.dumps({"hold_awake": True}))
    runner = FakeRunner([("armed_startup", _readbacks(3600.0, 3600.0, 0.4), 0)])
    ctx, _ = ctx_for(["y"], runner)                     # only the yes: the zone isn't asked again
    r = fs.step_timezone_check(ctx)
    assert r.status == "pass" and r.values.get("changed") is True, r.message
    assert runner.ran("system_to_rtc")


def _pending(env, zone="America/New_York"):
    (env / "repo" / "data").mkdir(exist_ok=True)
    (env / "repo" / "data" / fs.ZONE_PENDING).write_text(json.dumps({"zone": zone, "started": 1.0}))
    return env / "repo" / "data" / fs.ZONE_PENDING


def test_a_change_cut_short_after_the_rtc_rewrite_is_finished_from_its_marker(env):
    # The RTC was rewritten, but the session dropped before the re-arm and the service restart:
    # the RTC agrees with the clock, so only the marker shows the change didn't finish
    (env / "repo" / "runtime_config.json").write_text(json.dumps({"hold_awake": True}))
    marker = _pending(env)
    runner = FakeRunner([("armed_startup", _readbacks(0.4), 0)])
    ctx, _ = ctx_for(["", "y"], runner)
    r = fs.step_timezone(ctx)
    assert r.status == "pass" and r.values.get("changed") is True, r.message
    assert runner.ran("try-restart") and runner.ran("system_to_rtc")
    assert not marker.exists()                          # passed: no longer pending


def test_declining_a_pending_change_fails_and_keeps_the_marker(env):
    (env / "repo" / "runtime_config.json").write_text(json.dumps({"hold_awake": True}))
    marker = _pending(env)
    runner = FakeRunner([("armed_startup", _readbacks(0.4), 0)])
    ctx, _ = ctx_for(["", "n"], runner)
    r = fs.step_timezone(ctx)
    assert r.status == "fail" and r.values["pending"] == "America/New_York"
    assert marker.exists() and not runner.ran("system_to_rtc")


def test_phase_a_sees_a_pending_change_and_doesnt_ask_the_zone(env):
    (env / "repo" / "runtime_config.json").write_text(json.dumps({"hold_awake": True}))
    _pending(env)
    runner = FakeRunner([("armed_startup", _readbacks(0.4), 0)])
    ctx, _ = ctx_for(["y"], runner)
    assert fs.step_timezone_check(ctx).status == "pass"
    assert runner.ran("try-restart")


def test_a_failed_zone_change_stays_pending(env):
    _utc_unit(env)
    runner = FakeRunner([("set-timezone", "", 1)])
    ctx, _ = ctx_for(["", "y"], runner)
    assert fs.step_timezone(ctx).status == "fail"
    assert json.loads((env / "repo" / "data" / fs.ZONE_PENDING).read_text())["zone"] == "America/New_York"


def test_a_dry_run_zone_change_leaves_no_marker(env):
    _utc_unit(env)
    ctx, _ = ctx_for(["", "y"], FakeRunner(), dry_run=True)
    fs.step_timezone(ctx)
    assert not (env / "repo" / "data" / fs.ZONE_PENDING).exists()


def test_an_unknown_zone_is_refused(env):
    _utc_unit(env)
    runner = FakeRunner()
    ctx, _ = ctx_for(["Mars/Olympus"], runner)
    assert fs.step_timezone(ctx).status == "fail"
    assert not runner.ran("sudo")


def test_a_zone_change_runs_the_whole_procedure_in_order(env, monkeypatch):
    _utc_unit(env)
    (env / "wittypi").mkdir()
    (env / "wittypi" / "schedule.wpi").write_text("BEGIN 2026-01-01 08:00:00\n")
    from tools import schedule_control
    monkeypatch.setattr(schedule_control, "current", lambda *a, **k: object())     # set by 15 95
    runner = FakeRunner([("armed_startup", _readback(), 0)])
    ctx, _ = ctx_for(["", "y"], runner)                 # default zone, then yes to the change
    r = fs.step_timezone(ctx)
    assert r.status == "pass", r.message
    order = ["timezone", "clear_shutdown_time", "clear_startup_time", "set-timezone America/New_York", "system_to_rtc",
             "schedule_control.py --refresh", "rearm_schedule_unprivileged", "try-restart", "armed_startup"]
    at = [next(i for i, c in enumerate(runner.calls) if sub in c) for sub in order]
    assert at == sorted(at), runner.calls
    assert "America/New_York" in next(c for c in runner.calls if "printf" in c)
    assert "lora_daemon.service" in next(c for c in runner.calls if "try-restart" in c)
    assert not (env / "repo" / "data" / fs.ZONE_PENDING).exists()    # passed: not left pending


def test_a_zone_change_without_a_schedule_leaves_the_alarms_clear(env):
    _utc_unit(env)
    runner = FakeRunner([("armed_startup", _readback(armed=None, expected=None, schedule=False), 0)])
    ctx, _ = ctx_for(["America/Chicago", "y"], runner)
    r = fs.step_timezone(ctx)
    assert r.status == "fail"                        # the read-back says New York, not Chicago
    runner = FakeRunner([("armed_startup", _readback("America/Chicago", armed=None, expected=None,
                                                     schedule=False), 0)])
    ctx, _ = ctx_for(["America/Chicago", "y"], runner)
    r = fs.step_timezone(ctx)
    assert r.status == "pass", r.message
    assert not runner.ran("rearm_schedule_unprivileged") and runner.ran("clear_startup_time")


@pytest.mark.parametrize("bad", [dict(rtc=3600.0), dict(rtc=None), dict(armed=2_000_000_000.0),
                                 dict(armed=None), dict(shutdown=True)])
def test_a_wrong_read_back_after_a_zone_change_fails(env, bad):
    _utc_unit(env)
    (env / "wittypi").mkdir()
    (env / "wittypi" / "schedule.wpi").write_text("BEGIN 2026-01-01 08:00:00\n")
    runner = FakeRunner([("armed_startup", _readback(**bad), 0)])
    ctx, _ = ctx_for(["", "y"], runner)
    assert fs.step_timezone(ctx).status == "fail"


def test_declining_the_zone_change_fails_and_changes_nothing_but_the_record(env):
    _utc_unit(env)
    runner = FakeRunner()
    ctx, _ = ctx_for(["", "n"], runner)
    assert fs.step_timezone(ctx).status == "fail"
    assert not runner.ran("set-timezone") and not runner.ran("system_to_rtc")


def test_a_dry_run_zone_change_changes_nothing(env):
    _utc_unit(env)
    runner = FakeRunner()
    ctx, _ = ctx_for(["", "y"], runner, dry_run=True)
    assert fs.step_timezone(ctx).status == "pass"
    assert not [c for c in runner.calls if any(m in c for m in MUTATING + ("set-timezone", "system_to_rtc"))]


def _run_readback(monkeypatch, tmp_path, capsys, argv_extra, now, armed, i2c=None):
    """The read-back script itself, in this process, with the Witty Pi registers stubbed."""
    import tools.ensure_next_wake as enw
    from tools import recovery_boot as rb
    (tmp_path / "wp").mkdir(exist_ok=True)
    (tmp_path / "wp" / "schedule.wpi").write_text(
        "BEGIN 2026-01-01 00:00:00\nEND   2035-01-01 00:00:00\nON M10\nOFF M50\n")   # hourly at :00
    monkeypatch.setattr(rb, "rtc_now", lambda: now)
    monkeypatch.setattr(rb, "i2c_get", i2c or (lambda reg: 0))
    monkeypatch.setattr(enw, "armed_startup", lambda regs, t: armed)
    monkeypatch.setattr(__import__("time"), "time", lambda: now)
    monkeypatch.setattr(sys, "argv", ["-c", str(tmp_path / "wp"), *argv_extra])
    exec(compile(fs._ZONE_READBACK, "readback", "exec"), {"__name__": "__main__"})
    return json.loads(capsys.readouterr().out.strip().splitlines()[-1])


def test_the_read_back_expects_the_slot_due_when_the_re_arm_ran(monkeypatch, tmp_path, capsys):
    # Review of 357ef57: the service restarts can take minutes; a slot that started
    # meanwhile must not make a right alarm look wrong
    import datetime as dt
    rearmed = dt.datetime(2026, 12, 11, 13, 57).timestamp()
    slot = dt.datetime(2026, 12, 11, 14, 0).timestamp()        # the first after rearmed + 120 s
    now = dt.datetime(2026, 12, 11, 14, 3).timestamp()          # the restarts took 6 min
    back = _run_readback(monkeypatch, tmp_path, capsys, [f"{rearmed:.3f}"], now, slot)
    assert back["expected"] == slot and back["armed"] == slot


def test_a_failing_i2c_read_is_reported_not_a_traceback(monkeypatch, tmp_path, capsys):
    def broken(reg):
        raise subprocess.CalledProcessError(1, ["i2cget"])
    back = _run_readback(monkeypatch, tmp_path, capsys, ["0"], 2_000_000_000.0, None, i2c=broken)
    assert back["armed"] is None and "alarm_error" in back


def test_the_restart_has_time_for_ticktalk_and_restarts_every_python_service(env):
    _utc_unit(env)
    timeouts = {}
    runner = FakeRunner([("armed_startup", _readback(armed=None, expected=None, schedule=False), 0)])

    def recording(argv, **kw):
        if "try-restart" in argv:
            timeouts["restart"] = kw.get("timeout")
        return runner(argv, **kw)
    ctx, _ = ctx_for(["", "y"], recording)
    assert fs.step_timezone(ctx).status == "pass"
    assert timeouts["restart"] >= 60 + 180                         # ticktalk's stop + start limits
    restart = next(c for c in runner.calls if "try-restart" in c)
    assert "powerlog.service" in restart and "button.service" in restart


def test_a_dry_run_doesnt_need_the_hold(env):
    _utc_unit(env)
    (env / "repo" / "runtime_config.json").write_text("{}")         # a dry run's start step holds nothing
    runner = FakeRunner()
    ctx, _ = ctx_for(["", "y"], runner, dry_run=True)
    assert fs.step_timezone(ctx).status == "pass"
    assert not [c for c in runner.calls if any(m in c for m in MUTATING)]


def test_the_re_arm_and_the_read_back_share_one_time(env):
    # Review of d681b02: the read-back must expect the slot of the re-arm's own time
    _utc_unit(env)
    (env / "wittypi").mkdir()
    (env / "wittypi" / "schedule.wpi").write_text("BEGIN 2026-01-01 08:00:00\n")
    runner = FakeRunner([("armed_startup", _readback(), 0)])
    ctx, _ = ctx_for(["", "y"], runner)
    assert fs.step_timezone(ctx).status == "pass"
    rearm = next(c for c in runner.calls if "rearm_schedule_unprivileged" in c)
    at = re.search(r"r\(now=([0-9.]+)\)", rearm).group(1)
    assert next(c for c in runner.calls if "armed_startup" in c).endswith(" " + at)


def test_the_zone_is_not_changed_when_an_alarm_cant_be_cleared(env):
    _utc_unit(env)
    runner = FakeRunner([("clear_shutdown_time", "", 1)])
    ctx, _ = ctx_for(["", "y"], runner)
    r = fs.step_timezone(ctx)
    assert r.status == "fail" and "not changed" in r.message
    assert not runner.ran("set-timezone") and not runner.ran("system_to_rtc")


def test_a_failed_set_timezone_stops_with_the_alarms_cleared(env):
    _utc_unit(env)
    runner = FakeRunner([("set-timezone", "", 1)])
    ctx, _ = ctx_for(["", "y"], runner)
    r = fs.step_timezone(ctx)
    assert r.status == "fail" and "alarms are cleared" in r.message
    assert runner.ran("clear_startup_time") and not runner.ran("system_to_rtc")
