#!/home/pi/SU-WaterCam/venv/bin/python
"""Restart a Witty Pi unit: arm the startup alarm a little ahead, then halt.

Never reboot a node, by any command: the Witty Pi cuts power when the Pi goes down, and nothing turns it back on, so the unit
stays off until someone presses its button. Instead this arms the Witty Pi
startup alarm DELAY_S (4 minutes) ahead and runs `shutdown -h now`; the Witty Pi powers the
Pi on again when the alarm fires.

The alarm is set from the Witty Pi RTC's own time, not the system clock: the
firmware fires it when the RTC reaches it, and the two clocks can differ
(an RTC a day slow would fire a system-time alarm a day late). arm_startup
reads the alarm back; if it can't be armed, nothing halts.

    venv/bin/python tools/safe_restart.py [--delay 240]
"""
import argparse
import os
import subprocess
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO not in sys.path:
    sys.path.insert(0, REPO)

#: At shutdown, wittypi-next-wake.service (ensure_next_wake) replaces a startup
#: alarm less than its MARGIN_S (120 s) ahead with the next schedule slot, which can
#: be hours away. The shutdown reaches it a few seconds after the alarm is armed
#: here, so the alarm must be well over 120 s ahead (emergency_sleep.SLEEP_MIN_OFF_S
#: uses 180 s). 240 s leaves the halt two minutes to reach the hook, and still has
#: the Pi off well before the alarm fires.
DELAY_S = 240
MIN_DELAY_S = 240
HALT_CMDS = (["doas", "/usr/sbin/shutdown", "-h", "now"],
             ["sudo", "-n", "/usr/sbin/shutdown", "-h", "now"])
#: ticktalk is stopped before the alarm is armed, so a slow stop can't eat into the
#: alarm's margin during the halt. Exactly the commands config/doas.conf permits.
SYSTEMCTL = "/usr/bin/systemctl"
STOP_TICKTALK_CMDS = (["doas", SYSTEMCTL, "stop", "ticktalk.service"],
                      ["sudo", "-n", SYSTEMCTL, "stop", "ticktalk.service"])
START_TICKTALK_CMDS = (["doas", SYSTEMCTL, "start", "ticktalk.service", "--no-block"],
                       ["sudo", "-n", SYSTEMCTL, "start", "ticktalk.service", "--no-block"])
#: ticktalk.service's TimeoutStopSec (60 s) plus some slack: by then systemd has
#: killed it, so a stop that is still running has gone wrong
STOP_WAIT_S = 90
#: How long to wait for the Witty Pi daemon's SYS_UP right after a boot
READY_TIMEOUT_S = 120


def _daemon_ready(timeout_s=READY_TIMEOUT_S):
    """The Witty Pi daemon has sent SYS_UP and armed its alarms this boot. Halting
    before that leaves the Pi off with the power on and no wake (as runrtm's
    _wittypi_daemon_ready). Needs the boot mark (wittypi-boot-mark.service);
    False when it can't be told."""
    try:
        from tools import recovery_boot as rb
        offset = rb.ws.boot_offset()
        if offset is None:
            return False
        return rb.wait_until_daemon_ready(os.path.join(rb.WITTYPI_DIR, "wittyPi.log"), offset, timeout_s)
    except Exception:
        return False


#: _run's return code for a command that could not be started (e.g. no doas
#: installed), as a shell reports it; the next command (sudo) is then tried.
#: None is kept for a timeout: the command may still be running.
NOT_STARTED = 127


def _run(cmd, timeout=30):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return r.returncode, (r.stdout + r.stderr).strip()
    except OSError as e:
        return NOT_STARTED, str(e)
    except subprocess.SubprocessError as e:
        return None, str(e)


def _shutting_down(run):
    """systemd has started a shutdown (is-system-running says 'stopping')."""
    out = run([SYSTEMCTL, "is-system-running"], timeout=10)[1] or ""
    return out.strip().splitlines()[-1:] == ["stopping"]


RUNNING = ("active", "activating", "reloading")


def _ticktalk_state(run):
    return (run([SYSTEMCTL, "is-active", "ticktalk.service"], timeout=15)[1] or "").strip()


def _start_ticktalk(run, log):
    log("starting ticktalk.service again, so the unit carries on with its normal cycle")
    for cmd in START_TICKTALK_CMDS:
        if run(cmd)[0] == 0:
            return


def stop_ticktalk(run=_run, log=print):
    """Stop ticktalk.service, once. True when it is stopped. If it can't be, and
    it was running (or starting), start it again so the unit carries on with its
    normal cycle instead of sitting idle."""
    was_running = _ticktalk_state(run) in RUNNING
    for cmd in STOP_TICKTALK_CMDS:
        rc = run(cmd, timeout=STOP_WAIT_S)[0]
        if rc == 0:
            return True
        if rc is None:
            break       # timed out: the stop job still runs, a second command would only join it
    if _ticktalk_state(run) in ("inactive", "failed"):
        return True     # it finished stopping after all
    if was_running:
        log("could not stop ticktalk.service")
        _start_ticktalk(run, log)
    return False


def power_cycle(delay_s=DELAY_S, log=print, run=_run, ready=None, ready_timeout_s=READY_TIMEOUT_S):
    """Check the Witty Pi daemon is up, stop ticktalk, arm the startup alarm
    delay_s ahead on the RTC (read back), halt. True if the halt was started;
    False (and the unit stays up) otherwise."""
    delay_s = max(MIN_DELAY_S, int(delay_s))
    if not (ready() if ready else _daemon_ready(ready_timeout_s)):
        log("the Witty Pi daemon has not reported ready this boot (or the boot mark is "
            "missing): staying up instead of restarting")
        return False
    was_running = _ticktalk_state(run) in RUNNING
    if not stop_ticktalk(run, log):
        log("could not stop ticktalk.service: staying up instead of restarting")
        return False
    try:
        from tools import recovery_boot as rb
        wake = rb.rtc_now() + delay_s
        rb.arm_startup(wake)
    except Exception as e:
        log(f"could not arm the Witty Pi startup alarm ({e}): staying up instead of restarting")
        if was_running:
            _start_ticktalk(run, log)
        return False
    log(f"Witty Pi startup alarm armed {delay_s} s ahead (RTC): halting")
    for cmd in HALT_CMDS:
        rc = run(cmd)[0]
        if rc == 0:
            return True
        if rc is None and _shutting_down(run):
            log("the halt command was slow to return, but the shutdown has started")
            return True
    log("could not halt: the startup alarm stays armed while the unit is up")
    if was_running:
        _start_ticktalk(run, log)
    return False


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--delay", type=int, default=DELAY_S,
                    help=f"seconds until the startup alarm (default {DELAY_S}, at least {MIN_DELAY_S})")
    args = ap.parse_args(argv)
    return 0 if power_cycle(args.delay) else 1


if __name__ == "__main__":
    sys.exit(main())
