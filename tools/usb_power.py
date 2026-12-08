"""USB power for the cellular modem (and its GPS) and the USB microphone.

USB is off unless something needs it: the modem draws 0.6-0.9 W whenever it has
power, even idle, and the microphone about 0.1 W (docs/POWER_ANALYSIS.md).
usb-power-off.service turns it off about 5 s into boot and nothing turns it on
by default. A user takes it with acquire(name) and gives it back with
release(name); the last release turns it off. The users are:

- "gps": one live fix a day, on a knock and on request (tools/gps_window.py);
- "cellular": a cellular upload (tools/transmit_ip.py);
- "audio": recording, when audio_recording_enabled (ticktalk_main.py).

- "remote-session": a remote debug session's cellular link (tools/remote_debug.py;
  its own name, so the session and an upload never remove each other's
  holder). The session is started by a short-lived tick process, so this
  holder carries the session's end time instead of a PID (acquire(name,
  until=...)) and counts until then.

Holders are files in HOLDERS_DIR (/tmp, cleared at boot), so processes share
them. Turning USB on after early boot keeps the modem's start-up current away
from the kernel and early userspace.

Holders change under a lock (HOLDERS_DIR + ".lock"), so a release that turns
USB off can't overtake an acquire in another process that is turning it on.
acquire() always runs the switch: another process may have turned USB off
since this one last turned it on, and uhubctl on a port already on is cheap.
A holder whose process ended without release() no longer counts; when it was
the last one, prune() turns USB off (it runs at the end of an upload and of a
remote session; release() does the same).

A Pi 4's four USB ports share one power switch, so the modem and microphone
are always on or off together. uhubctl needs root: pi runs it through doas
with the four rules in config/doas.conf; a root process (field_setup.py under
sudo) runs it directly, as doas refuses root.
"""
import contextlib
import fcntl
import os
import glob
import subprocess
import time

try:
    from tools.privileged import as_root
except ImportError:          # imported as plain usb_power, with tools/ on the path (remote_debug.py)
    from privileged import as_root

UHUBCTL = "/usr/sbin/uhubctl"
# The VL805's USB 2 hub and the USB 3 root hub; both are switched to keep
# their status consistent, though one switch powers all four ports.
HUBS = ("1-1", "2")

HOLDERS_DIR = "/tmp/watercam-usb"
#: Wait at most this long for another process's acquire or release; then go
#: ahead without the lock. Above the longest turn-off: the usage sample waits
#: up to 30 s for its lock, then uhubctl up to 10 s per hub.
LOCK_WAIT_S = 60


def _switch(action: str) -> bool:
    ok = True
    for hub in HUBS:
        try:
            r = subprocess.run(as_root(UHUBCTL, "-l", hub, "-a", action),
                               capture_output=True, text=True, timeout=10)
            ok = ok and r.returncode == 0
        except (OSError, subprocess.SubprocessError):
            ok = False
    return ok


def _on_marker() -> str:
    """Not empty while this module has turned USB on and not off again (in
    /tmp, so a boot, which starts with USB off, clears it). Rewritten rather
    than deleted: pi can't delete root's file in sticky /tmp, but both can
    write it (mode 0666)."""
    return HOLDERS_DIR + ".on"


def _mark_on(on: bool) -> None:
    path = _on_marker()
    try:
        try:
            fd = os.open(path, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o666)
            try:
                os.fchmod(fd, 0o666)   # root (field_setup under sudo) and pi share it
            except OSError:
                pass
        except OSError:                 # the other user's file: write it without O_CREAT
            fd = os.open(path, os.O_WRONLY | os.O_TRUNC)
        try:
            if on:
                os.write(fd, b"1")
        finally:
            os.close(fd)
    except OSError as e:
        print(f"⚠️ USB state not recorded ({e})")


def _marked_on() -> bool:
    try:
        return os.path.getsize(_on_marker()) > 0
    except OSError:
        return False


@contextlib.contextmanager
def _holders_lock(timeout_s: float = None):
    """Exclusive flock on HOLDERS_DIR + ".lock" for a change to the holders and
    the switch that goes with it. Goes ahead without it after timeout_s (a
    stuck process must not keep the modem off or on for good)."""
    timeout_s = LOCK_WAIT_S if timeout_s is None else timeout_s
    path = HOLDERS_DIR + ".lock"
    fd = None
    try:
        fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o666)
        try:
            os.fchmod(fd, 0o666)       # root (field_setup under sudo) and pi share it
        except OSError:
            pass
    except OSError:
        try:                            # made by the other user: a read-only fd locks as well
            fd = os.open(path, os.O_RDONLY)
        except OSError as e:
            print(f"⚠️ USB holders lock not opened ({e}): going on without it")
    try:
        if fd is not None:
            deadline = time.monotonic() + timeout_s
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        print(f"⚠️ USB holders lock still taken after {timeout_s:.0f} s: going on without it")
                        break
                    time.sleep(0.2)
                except OSError as e:
                    print(f"⚠️ USB holders lock failed ({e}): going on without it")
                    break
        yield
    finally:
        if fd is not None:
            os.close(fd)                # closing releases the lock


def usb_power_on() -> bool:
    """Turn USB power on; returns False if uhubctl or its doas rule is missing,
    which is harmless where USB was never turned off. It always switches:
    another process may have turned USB off since this one turned it on."""
    on = _switch("on")
    if on:
        _mark_on(True)
    return on


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:      # another user's process (field_setup under sudo): alive
        return True
    except (OSError, ValueError):
        return False


def holders() -> list:
    """Names holding USB; a holder whose process has ended (it never released,
    e.g. ticktalk stopped mid-wake) no longer counts and is removed."""
    try:
        names = sorted(os.listdir(HOLDERS_DIR))
    except OSError:
        return []
    live = []
    for name in names:
        path = os.path.join(HOLDERS_DIR, name)
        try:
            with open(path) as f:
                text = f.read().strip()
            if text.startswith("until "):         # a holder with an end time, not a process
                live_now = time.time() < float(text.split()[1])
            else:
                pid = int(text or 0)
                live_now = bool(pid) and _alive(pid)
        except (OSError, ValueError, IndexError):
            live_now = False
        if live_now:
            live.append(name)
        else:
            try:
                os.unlink(path)
            except OSError:
                pass
    return live


def _holder_text(until) -> str:
    return f"until {until:.0f}" if until is not None else str(os.getpid())


def acquire(name: str, until: float = None) -> bool:
    """USB on for `name` until release(name); True if USB is (now) on. The holder
    counts while this process lives, or with `until` (a time.time()) until then,
    for a holder taken by a process that exits before the user is done."""
    with _holders_lock():
        path = os.path.join(HOLDERS_DIR, name)
        try:
            with open(path) as f:
                same = f.read().strip() == _holder_text(until)
        except OSError:
            same = False
        if same and _marked_on():
            # This holder again (audio, every iteration) and nobody turned USB
            # off since (that clears the mark): no need to switch
            return True
        try:
            os.makedirs(HOLDERS_DIR, exist_ok=True)
            try:
                os.chmod(HOLDERS_DIR, 0o1777)      # root (field_setup under sudo) and pi share it
            except OSError:
                pass
            with open(os.path.join(HOLDERS_DIR, name), "w") as f:
                f.write(_holder_text(until))
        except OSError as e:
            print(f"⚠️ USB holder {name} not recorded: {e}")
        return usb_power_on()


def extend(name: str, until: float) -> bool:
    """Move the end time of `name`'s holder, if it holds USB; no switching.
    True if the holder was there."""
    with _holders_lock():
        path = os.path.join(HOLDERS_DIR, name)
        if not os.path.exists(path):
            return False
        try:
            with open(path, "w") as f:
                f.write(_holder_text(until))
            return True
        except OSError as e:
            print(f"⚠️ USB holder {name} not extended: {e}")
            return False


def _off(why: str) -> bool:
    """Turn USB off (the caller holds the lock and found no live holders)."""
    # Powering off removes the modem's interface and its byte counters with it:
    # count them first (tools/cellular_usage.py).
    try:
        from tools.cellular_usage import sample
        sample()
    except Exception as e:               # noqa: BLE001 - never block the power-off
        print(f"⚠️ cellular usage not sampled before USB off: {e}")
    off = _switch("off")
    if off:
        _mark_on(False)
        print(f"🔌 USB off ({why})")
    return off


def release(name: str) -> bool:
    """Give USB back; the last holder turns it off. True if USB went off."""
    with _holders_lock():
        try:
            os.unlink(os.path.join(HOLDERS_DIR, name))
        except OSError:
            pass
        if holders():
            return False
        return _off(f"{name} was the last user")


def prune() -> bool:
    """Turn USB off if it is on and no live holder is left: a holder whose
    process ended without release() (ticktalk stopped mid-wake, a crashed
    script) would otherwise leave the modem powered until shutdown. True if
    USB went off. Never raises."""
    try:
        with _holders_lock():
            if holders() or not _marked_on():
                return False
            return _off("no live holder left")
    except Exception as e:               # noqa: BLE001
        print(f"⚠️ USB holders check failed: {e}")
        return False


def wait_for(pattern: str, timeout_s: float) -> bool:
    """Wait up to timeout_s for a path matching the glob pattern to appear."""
    end = time.monotonic() + timeout_s
    while True:
        if glob.glob(pattern):
            return True
        if time.monotonic() >= end:
            return False
        time.sleep(0.25)


def wait_for_usb_mic(timeout_s: float = 5) -> bool:
    """Wait for a USB audio capture device; it enumerates about 2 s after power on."""
    return wait_for("/sys/bus/usb/devices/*/*/sound/card*", timeout_s)
