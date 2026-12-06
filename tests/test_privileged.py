"""tools/privileged.py: root-only helpers through doas, or directly when already root.

doas.conf permits only :pi, so a root process (field_setup.py under sudo) that
calls doas gets "command not permitted for root" and nothing runs (007,
2026-12-06: the modem never powered on, the GPS window always failed)."""
import os
import pwd
import subprocess
import sys

import pytest

from tools import privileged

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "tools"))
import field_setup_steps as fs  # noqa: E402


def test_pi_goes_through_doas(monkeypatch):
    monkeypatch.setattr(privileged.os, "geteuid", lambda: 1000)
    assert privileged.as_root("/usr/sbin/uhubctl", "-a", "on") == ["doas", "/usr/sbin/uhubctl", "-a", "on"]


def test_root_runs_the_helper_directly(monkeypatch):
    monkeypatch.setattr(privileged.os, "geteuid", lambda: 0)
    assert privileged.as_root("/usr/sbin/uhubctl", "-a", "on") == ["/usr/sbin/uhubctl", "-a", "on"]


def test_field_setup_finds_pis_wittypi_and_powerlog_under_sudo(tmp_path):
    """Under sudo HOME is /root: the schedule and logs are still pi's (#358's
    ensure_schedule found no schedule in /root/wittypi on 007 and the unit was
    left with no wake alarm)."""
    repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    code = ("import sys; sys.path.insert(0, 'tools'); import field_setup_steps as fs; "
            "print(fs.WITTYPI_DIR); print(fs.schedule_file()); print(fs.parked_schedule()); "
            "print(fs.WITTYPI_LOG); print(fs.POWERLOG)")
    env = dict(os.environ, HOME="/root")
    out = subprocess.run([sys.executable, "-c", code], cwd=repo, env=env, capture_output=True,
                         text=True, check=True).stdout.split()
    # The paths tools/witty_pi_4.py and tools/powerlog.py use (conftest.py points
    # their module constants at a temporary folder, so they are spelled out here)
    assert out == ["/home/pi/wittypi", "/home/pi/wittypi/schedule.wpi", "/home/pi/wittypi/schedule.wpi.deploy",
                   "/home/pi/wittypi/wittyPi.log", "/home/pi/powerlog/powerlog.csv"]


def test_field_setup_keeps_sessions_in_pis_home_under_sudo():
    """A session started under sudo must be found by a plain run, and read by the
    site Wi-Fi test job (User=pi): not /root/field_setup."""
    repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    code = "import sys; sys.path.insert(0, 'tools'); import field_setup_steps as fs; print(fs.SESSIONS_DIR)"
    env = {k: v for k, v in os.environ.items() if k != "FIELD_SETUP_DIR"}
    env["HOME"] = "/root"
    out = subprocess.run([sys.executable, "-c", code], cwd=repo, env=env, capture_output=True,
                         text=True, check=True).stdout.strip()
    assert out == "/home/pi/field_setup"


def test_a_session_saved_as_root_is_handed_to_pi(tmp_path, monkeypatch):
    monkeypatch.setattr(fs, "SESSIONS_DIR", str(tmp_path / "field_setup"))
    monkeypatch.setattr(fs.os, "geteuid", lambda: 0)
    monkeypatch.setattr(pwd, "getpwnam", lambda name: type("P", (), {"pw_uid": 1000, "pw_gid": 1000})())
    owned = {}
    monkeypatch.setattr(fs.os, "chown", lambda p, u, g, follow_symlinks=True: owned.__setitem__(p, (u, g)))
    s = fs.Session.new()
    s.log("hello")
    os.makedirs(os.path.join(s.path, "wifi_test"))
    open(os.path.join(s.path, "wifi_test", "job.json"), "w").close()
    s.save()
    for p in (str(tmp_path / "field_setup"), s.path, os.path.join(s.path, "session.json"),
              os.path.join(s.path, "setup.log"), os.path.join(s.path, "wifi_test", "job.json")):
        assert owned.get(p) == (1000, 1000), p


def test_a_session_saved_as_pi_changes_no_owner(tmp_path, monkeypatch):
    monkeypatch.setattr(fs, "SESSIONS_DIR", str(tmp_path / "field_setup"))
    monkeypatch.setattr(fs.os, "geteuid", lambda: 1000)
    monkeypatch.setattr(fs.os, "chown", lambda *a, **k: pytest.fail("chown as pi"))
    fs.Session.new().save()
