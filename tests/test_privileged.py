"""tools/privileged.py: root-only helpers through doas, or directly when already root.

doas.conf permits only :pi, so a root process (field_setup.py under sudo) that
calls doas gets "command not permitted for root" and nothing runs (007,
2026-12-06: the modem never powered on, the GPS window always failed)."""
import os
import subprocess
import sys

from tools import privileged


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
