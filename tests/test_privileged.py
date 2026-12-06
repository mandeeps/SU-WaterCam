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


def _sessions_dir(home, euid):
    repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    code = (f"import os; os.geteuid = lambda: {euid}; import sys; sys.path.insert(0, 'tools'); "
            "import field_setup_steps as fs; print(fs.SESSIONS_DIR)")
    env = {k: v for k, v in os.environ.items() if k != "FIELD_SETUP_DIR"}
    env["HOME"] = home
    return subprocess.run([sys.executable, "-c", code], cwd=repo, env=env, capture_output=True,
                          text=True, check=True).stdout.strip()


def test_field_setup_keeps_sessions_in_pis_home_under_sudo():
    """A session started under sudo must be found by a plain run, and read by the
    site Wi-Fi test job (User=pi): not /root/field_setup."""
    assert _sessions_dir("/root", 0) == "/home/pi/field_setup"


def test_another_user_keeps_their_own_sessions():
    """A login other than pi can't write pi's folder."""
    assert _sessions_dir("/home/someone", 1001) == "/home/someone/field_setup"
    assert _sessions_dir("/home/pi", 1000) == "/home/pi/field_setup"


def test_a_leftover_tmp_file_doesnt_stop_saving(tmp_path, monkeypatch):
    """A run killed mid-save under sudo leaves a root-owned session.json.tmp,
    which pi can't open for writing; it is removed first (pi owns the folder)."""
    if os.geteuid() == 0:
        pytest.skip("root can write a 0400 file: nothing to show")
    monkeypatch.setattr(fs, "SESSIONS_DIR", str(tmp_path / "field_setup"))
    s = fs.Session.new()
    tmp = os.path.join(s.path, "session.json.tmp")
    open(tmp, "w").close()
    os.chmod(tmp, 0o400)                    # not writable by this user, as root's would be for pi
    s.data["values"]["x"] = 1
    s.save()
    assert fs.Session.load(s.path).values["x"] == 1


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


def test_saving_leaves_no_temporary_files(tmp_path, monkeypatch):
    monkeypatch.setattr(fs, "SESSIONS_DIR", str(tmp_path / "field_setup"))
    s = fs.Session.new()
    s.save()
    s.save()
    assert sorted(os.listdir(s.path)) == ["session.json"]
    assert os.stat(os.path.join(s.path, "session.json")).st_mode & 0o777 == 0o644


def test_two_runs_saving_the_same_session_at_once_dont_crash(tmp_path, monkeypatch):
    """After a dropped connection the old run may still be alive when the new one
    resumes the same session: B saves while A is half way through its save."""
    monkeypatch.setattr(fs, "SESSIONS_DIR", str(tmp_path / "field_setup"))
    a = fs.Session.new()
    b = fs.Session.load(a.path)
    real_dump = fs.json.dump
    nested = {"done": False}

    def dump(obj, f, **kw):
        if not nested["done"]:
            nested["done"] = True
            b.save()                            # B's whole save, inside A's
        real_dump(obj, f, **kw)
    monkeypatch.setattr(fs.json, "dump", dump)
    a.data["values"]["from"] = "a"
    a.save()
    assert fs.Session.load(a.path).values["from"] == "a"


def test_the_scp_hint_is_relative_to_the_sessions_owners_home(monkeypatch):
    monkeypatch.setattr(fs.os, "geteuid", lambda: 0)
    assert fs.scp_path("/home/pi/field_setup/x/reference.jpg") == "field_setup/x/reference.jpg"
    monkeypatch.setattr(fs.os, "geteuid", lambda: 1001)
    monkeypatch.setenv("HOME", "/home/someone")
    assert fs.scp_path("/home/someone/field_setup/x/reference.jpg") == "field_setup/x/reference.jpg"
    assert fs.scp_path("/srv/fs/x/reference.jpg") == "/srv/fs/x/reference.jpg"     # outside it: absolute


def test_a_file_written_under_sudo_between_saves_goes_to_pi_at_the_next_log(tmp_path, monkeypatch):
    """A sudo run killed after a tool wrote a file but before the next save left it
    root's, and a plain run then couldn't write it. Every command run is logged."""
    monkeypatch.setattr(fs, "SESSIONS_DIR", str(tmp_path / "field_setup"))
    s = fs.Session.new()
    s.log("first")
    monkeypatch.setattr(fs.os, "geteuid", lambda: 0)
    monkeypatch.setattr(pwd, "getpwnam", lambda name: type("P", (), {"pw_uid": 1000, "pw_gid": 1000})())
    owned = {}
    monkeypatch.setattr(fs.os, "chown", lambda p, u, g, follow_symlinks=True: owned.__setitem__(p, (u, g)))
    photo = os.path.join(s.path, "reference.jpg")
    open(photo, "w").close()                         # written by a tool, as root
    s.log("run: next command")
    assert owned.get(photo) == (1000, 1000)


def test_setup_log_is_never_written_through_a_symlink(tmp_path, monkeypatch):
    monkeypatch.setattr(fs, "SESSIONS_DIR", str(tmp_path / "field_setup"))
    s = fs.Session.new()
    target = tmp_path / "elsewhere"
    target.write_text("")
    os.symlink(target, os.path.join(s.path, "setup.log"))
    with pytest.raises(OSError):
        s.log("x")
    assert target.read_text() == ""
