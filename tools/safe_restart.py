#!/home/pi/SU-WaterCam/venv/bin/python
"""Restart a Witty Pi unit: arm the startup alarm a little ahead, then halt.

Never reboot a node, by any command: the Witty Pi cuts power when the Pi goes down, and nothing turns it back on, so the unit
stays off until someone presses its button. Instead this arms the Witty Pi
startup alarm DELAY_S (3 minutes) ahead and runs `shutdown -h now`; the Witty Pi powers the
Pi on again when the alarm fires.

The alarm is set from the Witty Pi RTC's own time, not the system clock: the
firmware fires it when the RTC reaches it, and the two clocks can differ
(an RTC a day slow would fire a system-time alarm a day late). arm_startup
reads the alarm back; if it can't be armed, nothing halts.

    venv/bin/python tools/safe_restart.py [--delay 180]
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
#: here, so the alarm must be well over 120 s ahead (as emergency_sleep.SLEEP_MIN_OFF_S).
DELAY_S = 180
MIN_DELAY_S = 180
HALT_CMDS = (["doas", "/usr/sbin/shutdown", "-h", "now"],
             ["sudo", "-n", "/usr/sbin/shutdown", "-h", "now"])


def _run(cmd, timeout=30):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return r.returncode, (r.stdout + r.stderr).strip()
    except (OSError, subprocess.SubprocessError) as e:
        return None, str(e)


def power_cycle(delay_s=DELAY_S, log=print, run=_run):
    """Arm the startup alarm delay_s ahead on the RTC, read it back, halt.
    True if the halt was started; False (and the unit stays up) otherwise."""
    delay_s = max(MIN_DELAY_S, int(delay_s))
    try:
        from tools import recovery_boot as rb
        wake = rb.rtc_now() + delay_s
        rb.arm_startup(wake)
    except Exception as e:
        log(f"could not arm the Witty Pi startup alarm ({e}): staying up instead of restarting")
        return False
    log(f"Witty Pi startup alarm armed {delay_s} s ahead (RTC): halting")
    for cmd in HALT_CMDS:
        if run(cmd)[0] == 0:
            return True
    log("could not halt: the startup alarm stays armed while the unit is up")
    return False


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--delay", type=int, default=DELAY_S,
                    help=f"seconds until the startup alarm (default {DELAY_S}, at least {MIN_DELAY_S})")
    args = ap.parse_args(argv)
    return 0 if power_cycle(args.delay) else 1


if __name__ == "__main__":
    sys.exit(main())
