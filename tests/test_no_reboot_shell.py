"""config/no-reboot.sh: interactive shells on a node refuse reboot commands.

Runs the guard in bash against stub commands on PATH. Every stub, sudo and doas
included, only logs its arguments and never runs anything: a stub sudo that ran
its command reached the real /usr/sbin/shutdown through a full path and shut the
test machine down (2026-12-10). Run this file in a container anyway."""
import os
import shutil
import subprocess
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from tools import install_system as ins  # noqa: E402

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
GUARD = os.path.join(REPO, "config", "no-reboot.sh")
STUBS = ("sudo", "doas", "reboot", "systemctl", "shutdown", "halt", "poweroff", "init", "telinit")

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")


@pytest.fixture
def stubs(tmp_path):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    log = tmp_path / "ran.log"
    for name in STUBS:
        p = bindir / name
        p.write_text(f'#!/bin/sh\necho "{name} $*" >> "{log}"\nexit 0\n')   # log only, never run
        p.chmod(0o755)
    return bindir, log


def sh(stubs, line, interactive=True):
    bindir, log = stubs
    env = {"PATH": f"{bindir}:/usr/bin:/bin", "HOME": str(bindir)}
    if interactive:
        env["HM_NO_REBOOT_TEST"] = "1"
    r = subprocess.run(["bash", "--norc", "--noprofile", "-c", f". {GUARD}; {line}"],
                       capture_output=True, text=True, env=env, timeout=20)
    ran = log.read_text().splitlines() if log.exists() else []
    log.unlink(missing_ok=True)
    return r.returncode, r.stderr, ran


@pytest.mark.parametrize("line", [
    "reboot", "reboot now", "sudo reboot", "sudo /sbin/reboot", "sudo -n reboot", "doas reboot",
    "doas /usr/sbin/reboot", "systemctl reboot", "sudo systemctl reboot", "sudo systemctl --no-wall reboot",
    "systemctl kexec", "systemctl soft-reboot", "shutdown -r now", "sudo shutdown -r +1",
    "doas /usr/sbin/shutdown -r now", "shutdown --reboot now", "sudo shutdown -rf now",
    "sudo halt --reboot", "poweroff --reboot", "sudo init 6", "telinit 6", "sudo -u root reboot",
    "sudo -nu root reboot", "sudo --user root systemctl reboot", "sudo --user=root reboot", "sudo -- reboot",
    "doas -u root /usr/sbin/shutdown -r now", "systemctl start reboot.target",
    "sudo systemctl isolate reboot.target", "systemctl --message bye reboot", "sudo systemctl -q start kexec.target",
    "sudo VAR=1 reboot", "sudo env reboot", "sudo env FOO=1 systemctl reboot", "sudo nice -n 10 reboot",
    "sudo timeout 5 reboot", "sudo nohup reboot", "sudo doas reboot", "doas sudo -n reboot",
    "sudo -a pam reboot", "sudo --login-class x reboot", "systemctl --job-mode replace reboot",
    "systemctl start ctrl-alt-del.target",
    # wrapper options whose value is the next word
    "sudo timeout -s KILL 5 reboot", "sudo timeout --signal KILL 5 reboot", "sudo timeout -k 10 5 reboot",
    "sudo env -u VAR reboot", "sudo env --unset VAR systemctl reboot", "sudo env -C /tmp reboot",
    "sudo nice --adjustment 5 reboot", "sudo ionice -c 3 reboot", "sudo ionice -c 2 -n 7 reboot",
    "sudo stdbuf -o L reboot", "sudo time -f x reboot", "sudo time -o out reboot",
    "sudo chrt -T 5 -P 10 0 reboot", "sudo taskset f reboot", "sudo taskset -c 0-3 reboot",
    "sudo taskset 0x3 systemctl reboot", "sudo exec -a x reboot", "sudo command -p reboot",
    "sudo env -S 'reboot now'", "sudo env -S reboot", "sudo env --split-string=reboot",
    "sudo env --split-string 'systemctl reboot'", "sudo env -iS 'reboot now'", "sudo env -Sreboot",
    "sudo env -iu VAR reboot", "sudo env -a name reboot", "sudo env --argv0 name reboot",
    "sudo env - reboot", "sudo taskset 3 reboot",
    "sudo env -S '' reboot", "sudo env -iS '' reboot", "sudo env --split-string '' reboot",
    "sudo env -S '-i reboot'", "sudo env -S '-u FOO reboot'", "sudo env -S $'FOO=1\\nreboot'",
    "sudo env -iSreboot", "sudo env -iS'sudo reboot'", "sudo env -S '\"reboot\"'",
    "sudo env -S 'sudo\\_reboot'", "sudo env -S 'env -S \"env -S reboot\"'", "sudo env -uS reboot",
])
def test_reboots_are_refused(stubs, line):
    rc, err, ran = sh(stubs, line)
    assert rc != 0 and "Refused" in err and "safe_restart.py" in err
    assert ran == [], ran                          # not even sudo ran


@pytest.mark.parametrize("line,first", [
    ("shutdown -h now", "shutdown -h now"),
    ("doas /usr/sbin/shutdown -h now", "doas /usr/sbin/shutdown -h now"),
    ("sudo systemctl status reboot.target", "sudo systemctl status reboot.target"),
    ("systemctl restart lora_daemon", "systemctl restart lora_daemon"),
    ("sudo journalctl -b -1", "sudo journalctl -b -1"),
    ("init 3", "init 3"),
    ("sudo poweroff", "sudo poweroff"),
    # the word appears only as an argument of another command
    ("sudo grep -i reboot /var/log/syslog", "sudo grep -i reboot /var/log/syslog"),
    ("sudo man reboot", "sudo man reboot"),
    ("sudo journalctl -g shutdown -r", "sudo journalctl -g shutdown -r"),
    ("sudo systemctl status reboot", "sudo systemctl status reboot"),
    ("sudo -u pi ls reboot", "sudo -u pi ls reboot"),
    ("systemctl start lora_daemon", "systemctl start lora_daemon"),
    ("systemctl --message bye restart lora_daemon", "systemctl --message bye restart lora_daemon"),
    ("sudo -i", "sudo -i"),
    ("sudo env FOO=1 ls", "sudo env FOO=1 ls"),
    ("sudo nice -n 10 make", "sudo nice -n 10 make"),
    ("sudo doas ls", "sudo doas ls"),
    ("sudo timeout -s KILL 5 grep reboot log", "sudo timeout -s KILL 5 grep reboot log"),
    ("sudo env -u VAR ls", "sudo env -u VAR ls"),
    ("sudo taskset f ls", "sudo taskset f ls"),
    ("sudo taskset -c 0-3 ls", "sudo taskset -c 0-3 ls"),
    ("sudo ionice -c 3 ls", "sudo ionice -c 3 ls"),
    ("sudo env -S 'ls -l'", "sudo env -S ls -l"),
    ("sudo env -iu VAR ls", "sudo env -iu VAR ls"),
    ("sudo env -S '-i ls'", "sudo env -S -i ls"),
    ("sudo env -C -S ls", "sudo env -C -S ls"),
    ("sudo env -S", "sudo env -S"),
    ("sudo taskset 3 dd if=reboot", "sudo taskset 3 dd if=reboot"),
    ("sudo taskset -c 0 ed reboot", "sudo taskset -c 0 ed reboot"),
])
def test_other_uses_run(stubs, line, first):
    rc, err, ran = sh(stubs, line)
    assert "Refused" not in err
    assert ran and ran[0] == first


@pytest.mark.parametrize("line", ["command -v reboot", "command -V reboot", "sudo command -v reboot",
                                  "sudo command -p -v reboot", "sudo command -pv reboot",
                                  "sudo command -p -V reboot"])
def test_command_lookups_are_not_refused(stubs, line):
    rc, err, ran = sh(stubs, line)
    assert "Refused" not in err


def test_non_interactive_shells_are_untouched(stubs):
    rc, err, ran = sh(stubs, "reboot", interactive=False)
    assert "Refused" not in err and ran == ["reboot "]


def test_sh_can_source_it(tmp_path):
    """/etc/profile sources profile.d files in sh (dash) too: it must just return."""
    sh_ = shutil.which("dash") or shutil.which("sh")
    r = subprocess.run([sh_, "-c", f". {GUARD}; echo ok"], capture_output=True, text=True, timeout=20)
    assert r.returncode == 0 and r.stdout.strip() == "ok", r.stderr


# --- install_system: profile.d file and the bash.bashrc line ---------------------------------

def test_installed_as_profile_d():
    assert any(i.src == "config/no-reboot.sh" and i.dest == ins.NO_REBOOT_GUARD for i in ins.MANIFEST)


def test_bashrc_gets_the_source_line_once(tmp_path, monkeypatch):
    monkeypatch.setattr(ins, "ROOT", str(tmp_path))
    (tmp_path / "etc").mkdir()
    bashrc = tmp_path / "etc/bash.bashrc"
    bashrc.write_text("# system-wide .bashrc\nPS1='$ '")
    inst = ins.Installer(repo=REPO, run=lambda *a, **k: None, backup_stamp="T")
    inst.plan_bashrc()
    (act,) = [a for a in inst.actions if a.target == ins.BASHRC]
    assert act.pending
    act.run()
    assert bashrc.read_text() == "# system-wide .bashrc\nPS1='$ '\n" + ins.BASHRC_LINE + "\n"
    assert (tmp_path / "var/backups/watercam/T/etc/bash.bashrc").read_text().endswith("PS1='$ '")
    again = ins.Installer(repo=REPO, run=lambda *a, **k: None, backup_stamp="T2")
    again.plan_bashrc()
    assert not [a for a in again.actions if a.pending]
    assert bashrc.read_text().count(ins.BASHRC_LINE) == 1


def test_missing_bashrc_is_only_a_warning(tmp_path, monkeypatch):
    monkeypatch.setattr(ins, "ROOT", str(tmp_path))
    inst = ins.Installer(repo=REPO, run=lambda *a, **k: None, backup_stamp="T")
    inst.plan_bashrc()
    (act,) = [a for a in inst.actions if a.target == ins.BASHRC]
    assert act.kind == "warn" and not act.pending
