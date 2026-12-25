"""Small reliability fixes: config lock deadline, fsynced state files, log
rotation, serial write timeout, legacy unit removed, video stream address."""
import json
import os
import threading
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from tools import config_io

REPO = Path(__file__).resolve().parent.parent


# --- config_io.locked() has a deadline -----------------------------------------

def test_locked_times_out_with_a_clear_error(tmp_path):
    path = str(tmp_path / "runtime_config.json")
    held, release = threading.Event(), threading.Event()

    def holder():
        with config_io.locked(path):
            held.set()
            release.wait(5)

    t = threading.Thread(target=holder)
    t.start()
    held.wait(5)
    start = time.monotonic()
    try:
        with pytest.raises(config_io.ConfigLockTimeout, match="runtime_config.json.lock"):
            with config_io.locked(path, timeout_s=0.3):
                pass
        assert time.monotonic() - start < 2
    finally:
        release.set()
        t.join()
    with config_io.locked(path, timeout_s=0.3):      # free again
        pass


def test_locked_does_not_swallow_errors_from_the_body(tmp_path):
    with pytest.raises(KeyError):
        with config_io.locked(str(tmp_path / "c.json")):
            raise KeyError("x")


# --- state files are fsynced before the rename -----------------------------------

def _fsyncs(fn):
    real = os.fsync
    calls = []

    def counting(fd):
        calls.append(fd)
        return real(fd)

    with patch("os.fsync", counting):
        fn()
    return len(calls)


def test_gps_cache_and_home_are_fsynced_and_private(tmp_path, monkeypatch):
    from tools import get_gps, gps_home
    monkeypatch.setattr(get_gps, "CACHE_PATH", str(tmp_path / "gps_last_fix.json"))
    assert _fsyncs(lambda: get_gps._save_fix({"gps_lat": 1.0, "gps_lon": 2.0})) >= 1
    assert os.stat(get_gps.CACHE_PATH).st_mode & 0o777 == 0o600
    assert json.load(open(get_gps.CACHE_PATH))["gps_lat"] == 1.0
    monkeypatch.setattr(gps_home, "HOME_PATH", str(tmp_path / "gps_home.json"))
    assert _fsyncs(lambda: gps_home._save({"home": [1.0, 2.0]})) >= 1
    assert os.stat(gps_home.HOME_PATH).st_mode & 0o777 == 0o600


def test_sensor_state_and_lora_health_are_fsynced(tmp_path):
    from tools import lora_health, sensor_changes
    p = str(tmp_path / "last_sent.json")
    assert _fsyncs(lambda: sensor_changes.mark_sent({"temperature_celsius": 20.0}, state_path=p)) >= 1
    assert json.load(open(p))["temperature_celsius"] == 20.0
    h = str(tmp_path / "lora_health.json")
    assert _fsyncs(lambda: lora_health._write(h, [{"ok": True}])) >= 1
    assert json.load(open(h)) == [{"ok": True}]


def test_store_forward_records_are_fsynced(tmp_path):
    from tools import lora_store_forward as lsf
    q = str(tmp_path / "lora_pending")
    assert _fsyncs(lambda: lsf.enqueue("0001", None, 1791400000.0, queue_dir=q)) >= 1
    assert [f for f in os.listdir(q) if not f.endswith(".json") and f != ".lock"] == []


# --- log rotation ------------------------------------------------------------------

def test_logrotate_config_covers_the_growing_logs_and_is_documented():
    text = (REPO / "config" / "logrotate-watercam.conf").read_text()
    for log in ("/home/pi/powerlog/*.csv", "/home/pi/throttle_log.csv", "/home/pi/SU-WaterCam/output.log"):
        assert log in text
    body = [line for line in text.splitlines() if not line.lstrip().startswith("#")]
    assert not any("wittyPi.log" in line for line in body)     # its boot offset must stay valid
    assert "copytruncate" in text and "su pi pi" in text
    guide = (REPO / "docs" / "FIELD_DEPLOYMENT_GUIDE.md").read_text()
    assert "config/logrotate-watercam.conf /etc/logrotate.d/watercam" in guide


# --- LoRa serial write timeout, legacy unit removed ------------------------------------

def test_lora_serial_port_has_a_write_timeout(monkeypatch, _mock_serial_port):
    import tools.lora_handler_concurrent as lhc
    seen = {}
    monkeypatch.setattr(lhc.serial, "Serial", lambda *a, **kw: seen.update(kw) or _mock_serial_port)
    lhc.LoRaHandler()
    assert seen.get("timeout") == 1 and seen.get("write_timeout") == 1


def test_legacy_temperature_service_is_gone():
    assert not (REPO / "config" / "temperature.service").exists()


# --- video stream bind address ---------------------------------------------------------

def test_video_binds_loopback_unless_overridden():
    # Reached through an SSH tunnel: a tailnet policy that allows only SSH
    # to nodes blocks a Tailscale-address listener.
    from tools import video
    assert video.bind_address() == "127.0.0.1"
    assert video.bind_address("0.0.0.0") == "0.0.0.0"


def _proc_gone(pid):
    """True once pid has exited (zombie or reaped). If the process is reaped
    between open() and read(), the read raises ProcessLookupError (ESRCH)."""
    try:
        with open(f"/proc/{pid}/stat") as f:
            return f.read().rsplit(")", 1)[1].split()[0] == "Z"
    except (FileNotFoundError, ProcessLookupError):
        return True


def test_proc_gone_counts_a_process_reaped_mid_read_as_gone():
    # Seen in CI: the process was reaped after open() succeeded, so read()
    # raised ProcessLookupError and the stream_videos test errored out.
    from unittest.mock import mock_open
    m = mock_open()
    m.return_value.read.side_effect = ProcessLookupError(3, "No such process")
    with patch("builtins.open", m):
        assert _proc_gone(12345) is True


def test_every_proc_poll_in_this_file_uses_proc_gone():
    # Both stream_videos tests once had their own copy of this helper; only
    # one got the ProcessLookupError fix at first. Keep a single reader.
    src = Path(__file__).read_text()
    needle = 'open(f"/proc/{pid}' + '/stat")'  # split so this line doesn't match
    assert src.count(needle) == 1


def _run_video_sh(tmp_path, tools, *args):
    """Run tools/video.sh with only the named stub camera tools on PATH."""
    import shutil
    import subprocess
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(parents=True)
    for name in ("sh", "echo"):
        os.symlink(shutil.which(name), bin_dir / name)
    for tool in tools:
        stub = bin_dir / tool
        stub.write_text('#!/bin/sh\necho "%s $*"\n' % tool)
        stub.chmod(0o755)
    return subprocess.run([str(bin_dir / "sh"), str(REPO / "tools" / "video.sh"), *args],
                          capture_output=True, text=True, env={"PATH": str(bin_dir)})


def test_video_sh_streams_on_loopback_only(tmp_path):
    # rpicam-vid --listen binds every interface whatever the tcp:// URL says;
    # the libav output binds the address given.
    out = _run_video_sh(tmp_path, ["rpicam-vid"])
    assert out.returncode == 0, out.stderr
    assert ("rpicam-vid -t 0 -n --inline --codec libav --libav-format h264 "
            "-o tcp://127.0.0.1:8080?listen=1") in out.stdout
    assert "--listen" not in out.stdout


def test_video_sh_port_argument(tmp_path):
    out = _run_video_sh(tmp_path, ["rpicam-vid"], "8888")
    assert out.returncode == 0, out.stderr
    assert "-o tcp://127.0.0.1:8888?listen=1" in out.stdout
    for i, bad_port in enumerate(("80; x", "0", "65536")):
        bad = _run_video_sh(tmp_path / f"bad{i}", ["rpicam-vid"], bad_port)
        assert bad.returncode == 2 and "rpicam-vid" not in bad.stdout, bad_port


def test_video_sh_without_rpicam_vid_fails_clearly(tmp_path):
    out = _run_video_sh(tmp_path, ["libcamera-vid"])
    assert out.returncode == 1
    assert "rpicam-vid" in out.stderr


def test_stream_videos_stops_its_background_servers(tmp_path):
    # Without the trap, video.py (here a stub) keeps running, and keeps the
    # camera, after the script ends.
    import shutil
    import signal
    import subprocess
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in ("sh", "sleep"):
        os.symlink(shutil.which(name), bin_dir / name)
    pidfile = tmp_path / "video.pid"
    stub = bin_dir / "python"
    stub.write_text('#!/bin/sh\necho $$ > "%s"\nexec sleep 30 </dev/null >/dev/null 2>&1\n' % pidfile)
    stub.chmod(0o755)
    run = subprocess.run([str(bin_dir / "sh"), str(REPO / "tools" / "stream_videos.sh")],
                         cwd=tmp_path, capture_output=True, text=True, timeout=20,
                         env={"PATH": str(bin_dir)})
    # The stub must have been started: otherwise there is nothing to check.
    assert not any("python" in line for line in run.stderr.splitlines()), run.stderr
    time.sleep(1.0)
    if not pidfile.exists():
        return  # started, then stopped by the trap before it wrote its pid
    pid = int(pidfile.read_text())
    for _ in range(30):
        if _proc_gone(pid):
            return
        time.sleep(0.1)
    os.kill(pid, signal.SIGKILL)
    pytest.fail("stream_videos.sh left video.py running")


@pytest.mark.parametrize("sig_name", ["SIGHUP", "SIGINT"])
def test_stream_videos_stops_its_servers_when_the_session_ends_during_npm(tmp_path, sig_name):
    # The case the trap is for: npm in the foreground when the SSH session drops
    # (SIGHUP to the job) or Ctrl-C (SIGINT); video.py must not keep the camera.
    # The video.py stub ignores both, as a server busy with the camera may, so only
    # the script's trap (kill: SIGTERM) can stop it.
    # A copy of the script with the leptonic paths pointed at stubs.
    import shutil
    import signal
    import subprocess
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in ("sh", "sleep", "cat"):
        os.symlink(shutil.which(name), bin_dir / name)
    lep = tmp_path / "leptonic"
    (lep / "bin").mkdir(parents=True)
    (lep / "frontend").mkdir()
    (lep / "bin" / "leptonic").write_text("#!/bin/sh\nexec sleep 30\n")
    (lep / "bin" / "leptonic").chmod(0o755)
    vpid, npid = tmp_path / "video.pid", tmp_path / "npm.pid"
    (bin_dir / "python").write_text('#!/bin/sh\ntrap "" HUP INT\necho $$ > "%s"\nexec sleep 30\n' % vpid)
    (bin_dir / "npm").write_text('#!/bin/sh\necho $$ > "%s"\nexec sleep 30\n' % npid)
    for f in ("python", "npm"):
        (bin_dir / f).chmod(0o755)
    script = tmp_path / "stream_videos.sh"
    script.write_text((REPO / "tools" / "stream_videos.sh").read_text().replace("/home/pi/git/leptonic", str(lep)))
    proc = subprocess.Popen([str(bin_dir / "sh"), str(script)], cwd=tmp_path, env={"PATH": str(bin_dir)},
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    try:
        for _ in range(100):
            if vpid.exists() and npid.exists():
                break
            time.sleep(0.05)
        assert vpid.exists() and npid.exists(), "the stubs did not start"
        pid = int(vpid.read_text())
        os.killpg(proc.pid, getattr(signal, sig_name))   # as the terminal does: the whole job
        proc.wait(timeout=10)

        for _ in range(30):
            if _proc_gone(pid):
                return
            time.sleep(0.1)
        pytest.fail("stream_videos.sh left video.py running")
    finally:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


def test_calibrate_node_stills_use_immediate(tmp_path):
    # Default rpicam-still auto exposure washes the checkerboard out (#357).
    import subprocess
    pytest.importorskip("cv2")
    from tools import calibrate_node
    seen = {}

    def fake_run(cmd, **kwargs):
        seen["cmd"] = cmd
        return subprocess.CompletedProcess(cmd, 1, b"", b"")
    with patch.object(calibrate_node.subprocess, "run", side_effect=fake_run):
        calibrate_node.capture_one(tmp_path / "x.jpg", 2592, 1944)
    assert seen["cmd"][0] == "rpicam-still"
    assert "--immediate" in seen["cmd"] and "-t" not in seen["cmd"]
