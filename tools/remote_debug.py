#!/usr/bin/env python3
"""Remote debug session: keep the node up on cellular with Tailscale for an admin.

Started by a downlink (LoRa or IP) or by hand. The code picks the connection:
`18 98 NN` cellular directly (units without WiFi; what 18 98 always meant),
`18 99 NN` WiFi only, never cellular, and `18 9A NN` WiFi if a known network is
in range, else cellular. WiFi is off while LoRa works (tools/wifi_policy.py). Design and install
steps: docs/REMOTE_DEBUG_SESSION.md.

    remote_debug.py start [--minutes 60]   start, or extend the running session
    remote_debug.py stop [--shutdown]      restore normal operation now
    remote_debug.py status
    remote_debug.py tick                   remote-debug.timer, every 30 s

Session actions (docs/REMOTE_DEBUG_SESSION.md): the `1A 9A` command carries an
action id and an action code. lora_daemon and the IP downlink only spool it
(`request_action`); tick runs it, polls the IP command queue while the session is
up (ticktalk, which normally polls, is stopped), and answers over LoRa.

Starting: clear the Witty Pi shutdown alarm, stop ticktalk.service, bring the
modem's connection up and wait for Tailscale. Stopping: take cellular down again
if it is managed on demand, re-arm the Witty Pi from the installed schedule.wpi,
then start ticktalk (a normal cycle and its usual shutdown) or power off. A unit
with ticktalk.service disabled (a bench unit) stays up instead. In emergency mode
the schedule isn't re-armed and ticktalk is started rather than powering off.

Runs in remote-debug.service (timer, or remote-debug.path on a request), never in
lora_daemon: that daemon has NoNewPrivileges, so doas and sudo fail in it.
"""
import argparse
import fcntl
import json
import os
import re
import subprocess
import sys
import time

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO not in sys.path:
    sys.path.insert(0, REPO)

DATA_DIR = os.path.join(REPO, "data")
STATE_FILE = os.path.join(DATA_DIR, "remote_debug.json")
REQUEST_FILE = os.path.join(DATA_DIR, "remote_debug_request.json")
LOCK_FILE = os.path.join(DATA_DIR, "remote_debug.lock")
#: A start request that came while the cellular MTU check ran (field setup): kept here,
#: where remote-debug.path doesn't look, and started by a tick once the check is over
DEFERRED_FILE = os.path.join(DATA_DIR, "remote_debug_deferred.json")
#: A deferred request older than this is dropped: the check's job is killed at 20 min
#: (cellular_mtu_check.JOB_KILL_S), and its cleanup then has up to 9 (JOB_STOP_S)
DEFERRED_MAX_S = 40 * 60
#: systemctl is-active answers that mean the unit is still doing something (as
#: field_setup_steps._mtu_job_running): a job in its cleanup is "deactivating"
BUSY_STATES = ("active", "activating", "deactivating", "reloading")
#: The running check's unit name (cellular_mtu_check.POINTER, written by root); a test
#: keeps the two the same
MTU_POINTER = "/run/field-setup-mtu/current"
MTU_UNIT_RE = re.compile(r"^field-setup-mtu-[0-9a-z-]{1,40}$")
#: Readers outside this service (max_awake, the last downlink check, the WiFi
#: policy) still honor a session this long past "until": the tick that ends it
#: runs every 30 s
UNTIL_SLACK_S = 300

MIN_MINUTES = 10
MAX_MINUTES = 240       # per start or extension, and in all from the session's start in this boot
DEFAULT_MINUTES = 60
TAILSCALE_WAIT_S = 120
WIFI_WAIT_S = 150         # connect attempts plus one radio cycle
CONNECTIONS = ("cellular", "wifi", "auto")
CODE_CONNECTION = {"18 98": "cellular", "18 99": "wifi", "18 9A": "auto"}
WIFI_TAILSCALE_WAIT_S = 45
RETRY_S = 300             # an unreachable session tries again this often
REBOOT_AFTER = 3          # failed retries before one restart
RESTART_TRIES = 2         # restart attempts a session, if one doesn't happen
#: The one restart is tools/safe_restart.power_cycle (startup alarm, then halt),
#: never a reboot: the Witty Pi cuts power when the Pi goes down, so a reboot
#: leaves the unit off.
SYSTEMCTL = "/usr/bin/systemctl"
#: Units with a schedule.wpi keep a Witty Pi shutdown alarm during a session, this long after
#: its end, so a hung Pi or a dead remote-debug.service is still powered off; the clean stop
#: at the end comes first. Units without one (bench, parked) keep the alarm cleared: a cut
#: there would leave no startup alarm.
ALARM2_SLACK_S = 600
#: The startup alarm is then the first schedule.wpi slot at least this long after that cut
WAKE_MARGIN_S = 120
#: An armed alarm this close to its target is left alone: the alarm registers are kept in
#: EEPROM, so they are written only when they need to change
ALARM_TOLERANCE_S = 60

# --- session actions ------------------------------------------------------------------------
ACTION_STATUS = 1                 # status check; 2 collect logs, 3 test capture, 4 restart service to come
ACTION_DEDUP_S = 600              # an action id seen in this window runs once, whichever transport it came by
ACTION_BATCH = 8                  # spooled actions handled per tick
ER_NO_SESSION, ER_UNKNOWN, ER_FAILED = 1, 2, 3
SERVICE_BITS = (("ticktalk", 1), ("lora_daemon", 2), ("segformer_daemon", 4), ("remote-debug", 8))


def log(msg):
    print(f"[remote_debug] {msg}", flush=True)


# --- small helpers ------------------------------------------------------------------------

def _run(cmd, timeout=30):
    """Run cmd; return (returncode, stdout). Never raises. A command that can't be
    started (not installed) gives 127, a timeout None (as safe_restart._run), so
    safe_restart tries sudo when doas is missing but not after a timeout."""
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return r.returncode, r.stdout.strip()
    except OSError as e:
        return 127, str(e)
    except subprocess.SubprocessError as e:
        return None, str(e)


def _write_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.tmp.{os.getpid()}"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def _read_json(path):
    try:
        with open(path) as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _remove(path):
    try:
        os.unlink(path)
    except OSError:
        pass


def session_in_force(state, now=None) -> bool:
    """Whether a session state (the STATE_FILE contents) still holds the unit up.

    "active" alone isn't enough: only tick() ends a session, so if
    remote-debug.service fails or is disabled mid-session the file stays active
    for good. A session also needs "until" in the future (plus UNTIL_SLACK_S);
    one without a usable "until" is treated as over, as tick() treats it.
    Pure, for the readers in other services.
    """
    if not isinstance(state, dict) or not state.get("active"):
        return False
    until = state.get("until")
    if isinstance(until, bool) or not isinstance(until, (int, float)):
        return False
    return (time.time() if now is None else now) < until + UNTIL_SLACK_S


def _uptime():
    with open("/proc/uptime") as f:
        return float(f.read().split()[0])


def _cap_start(state, up, boot):
    """The session's start in this boot, by uptime: the 240-min cap counts from it."""
    if state.get("cap_boot") != boot or not isinstance(state.get("start_uptime"), (int, float)):
        state["cap_boot"], state["start_uptime"] = boot, up


def _set_end(state, seconds):
    """End the session `seconds` from now. The end is kept in seconds since boot
    ("until_mono"), so a clock step can't stretch or cut it; "until" (wall clock, for the
    readers in other services) follows it. Capped at MAX_MINUTES from the session's start
    in this boot. Returns the seconds left."""
    up, boot = _uptime(), _boot_id()
    _cap_start(state, up, boot)
    end = min(up + seconds, state["start_uptime"] + MAX_MINUTES * 60)
    if end < up + seconds:
        log(f"session capped at {MAX_MINUTES} min from its start in this boot")
    state["until_mono"], state["until_boot"] = end, boot
    state["until"] = time.time() + (end - up)
    return end - up


def _sync_end(state):
    """Seconds left in the session, None if it has no usable end; moves "until" to the
    wall clock's now + the time left. After a restart mid-session the uptime end is from
    the last boot and the wall-clock "until" is all there is. The clock may not be set
    yet that soon after boot (syncTime, correct_clock), so for the rest of this boot the
    end follows "until" as before this was counted by uptime, capped at MAX_MINUTES from
    the session's start in this boot; a start or extension counts by uptime again."""
    mono = state.get("until_mono")
    if state.get("until_boot") == _boot_id() and isinstance(mono, (int, float)) \
            and not isinstance(mono, bool):
        left = mono - _uptime()
        until = time.time() + left
        if abs(until - state.get("until", 0)) > 1:
            state["until"] = until
        return left
    until = state.get("until")
    if isinstance(until, bool) or not isinstance(until, (int, float)):
        return None
    left = until - time.time()
    up, boot = _uptime(), _boot_id()
    if "until_boot" not in state and state.get("boot_id") == boot and left > 0:
        # started by the previous release, in this boot: count it by uptime from now on
        _set_end(state, left)
        return left
    _cap_start(state, up, boot)
    # the cap bounds the time left only: "until" stays, the clock may still be wrong
    return min(left, state["start_uptime"] + MAX_MINUTES * 60 - up)


def _boot_id():
    try:
        with open("/proc/sys/kernel/random/boot_id") as f:
            return f.read().strip()
    except OSError:
        return None


def clamp_minutes(minutes):
    return max(MIN_MINUTES, min(MAX_MINUTES, int(minutes)))


def minutes_from_code(value):
    """`18 98 NN`: NN (hex) x 10 minutes; 0 means end the session."""
    n = int(str(value).strip() or "0", 16)
    return 0 if n == 0 else clamp_minutes(n * 10)


def _cellular_connection():
    """The modem's NetworkManager connection, read as tools/transmit_ip.py reads it
    (missing: "Quectel"); "" for a Wi-Fi-only unit (set to "" or null)."""
    try:
        with open(os.path.join(REPO, "runtime_config.json")) as f:
            ip = json.load(f).get("ip_upload", {})
        cell = ip.get("cellular_connection", "Quectel") if isinstance(ip, dict) else "Quectel"
    except (OSError, ValueError, AttributeError):
        return "Quectel"
    return cell if isinstance(cell, str) else ""


def _systemctl(action, unit="ticktalk.service"):
    """systemctl as root: doas first (config/doas.conf), then sudo -n."""
    args = [SYSTEMCTL, action, unit] + (["--no-block"] if action == "start" else [])
    for prefix in (["doas"], ["sudo", "-n"]):
        rc, out = _run(prefix + args, timeout=60)
        if rc == 0:
            return True
        log(f"{prefix[0]} systemctl {action} {unit} failed: {out or rc}")
    return False


# --- the pieces of a session --------------------------------------------------------------

def cellular_state(conn):
    """(active, managed_on_demand) for the modem's NetworkManager connection."""
    if not conn:
        return False, False                   # a Wi-Fi-only unit: no modem connection
    rc, out = _run(["nmcli", "-t", "-f", "NAME", "connection", "show", "--active"])
    active = rc == 0 and conn in out.splitlines()
    rc, auto = _run(["nmcli", "-g", "connection.autoconnect", "connection", "show", conn])
    return active, (rc == 0 and auto == "no")


#: The session's USB holder (tools/usb_power.py)
USB_HOLDER = "remote-session"
#: The holder's life when the session's end can't be read
DEFAULT_HOLDER_S = 60 * 60


def _usb_holder_until():
    """When the session's USB holder lapses: the session's end plus UNTIL_SLACK_S."""
    until = (load_state() or {}).get("until")
    if not isinstance(until, (int, float)):
        until = time.time() + DEFAULT_HOLDER_S
    return until + UNTIL_SLACK_S


def _usb_extend(until):
    """A session extended: its USB holder lasts as long (no switching)."""
    try:
        try:
            from tools import usb_power
        except ImportError:
            import usb_power
        usb_power.extend(USB_HOLDER, until + UNTIL_SLACK_S)
    except Exception as e:   # noqa: BLE001
        log(f"USB holder not extended: {e}")


def _usb_prune():
    """USB off if no live holder is left: ticktalk, stopped for the session, may
    have held it when it was stopped (tools/usb_power.prune)."""
    try:
        from tools import usb_power
    except ImportError:
        import usb_power
    usb_power.prune()


def cellular_up(conn):
    if not conn:
        log("no cellular connection set (a Wi-Fi-only unit): the modem isn't used")
        return False
    # The modem is on USB, which is off unless something holds it (tools/usb_power.py).
    # The session's holder has its own name: an upload's "cellular" holder is not ours to remove.
    try:
        from tools import usb_power
    except ImportError:
        import usb_power
    # Until the session ends (plus slack): the tick that took it exits at once
    if usb_power.acquire(USB_HOLDER, until=_usb_holder_until()):
        usb_power.wait_for("/dev/cdc-wdm*", 60)
    rc, out = _run(["nmcli", "--wait", "90", "connection", "up", conn], timeout=100)
    if rc != 0:
        log(f"cellular up failed: {out}")
    return rc == 0


def cellular_down(conn):
    if not conn:
        return
    _run(["nmcli", "connection", "down", conn], timeout=30)
    try:
        from tools import usb_power
    except ImportError:
        import usb_power
    usb_power.release(USB_HOLDER)


def tailscale_online():
    rc, out = _run(["tailscale", "status", "--json"], timeout=15)
    if rc != 0:
        return False
    try:
        st = json.loads(out)
    except ValueError:
        return False
    return st.get("BackendState") == "Running" and bool((st.get("Self") or {}).get("Online"))


def wait_for_tailscale(deadline_s=TAILSCALE_WAIT_S):
    end = time.monotonic() + deadline_s
    while time.monotonic() < end:
        if tailscale_online():
            return True
        time.sleep(5)
    return False


WITTYPI_DIR = "/home/pi/wittypi"
ALARM_CLEARED = "00 00:00:00"


def _wlan0_state():
    rc, out = _run(["nmcli", "-t", "-f", "DEVICE,STATE", "device"], timeout=10)
    for line in out.splitlines() if rc == 0 else ():
        if line.startswith("wlan0:"):
            return line.split(":", 1)[1]
    return None


def _wlan0_connected():
    return _wlan0_state() == "connected"


def _wait_wlan0_ready(deadline_s=15):
    """wlan0 is "unavailable" for a moment after radio-on; connecting then fails at once."""
    end = time.monotonic() + deadline_s
    while time.monotonic() < end and _wlan0_state() in (None, "unavailable"):
        time.sleep(1)


def wifi_up(deadline_s=WIFI_WAIT_S):
    """Turn the WiFi radio on and join a known network.

    Asks NetworkManager to connect wlan0 rather than waiting for its autoconnect,
    which took two minutes after radio-on. The first attempt often fails while the
    scan is still running; after a second failure the radio is cycled once, which a
    driver left refusing to associate can need."""
    try:
        from tools.wifi_policy import radio
    except ImportError:
        from wifi_policy import radio
    radio(True)
    end = time.monotonic() + deadline_s
    failures, rc, out = 0, None, ""
    _wait_wlan0_ready()
    while time.monotonic() < end:
        if _wlan0_connected():
            return True
        _run(["nmcli", "device", "wifi", "rescan", "ifname", "wlan0"], timeout=15)
        rc, out = _run(["nmcli", "--wait", "30", "device", "connect", "wlan0"], timeout=40)
        if rc == 0 or _wlan0_connected():
            return True
        failures += 1
        if failures == 2:
            log("wlan0 connect failed twice: cycling the radio")
            radio(False)
            time.sleep(2)
            radio(True)
            _wait_wlan0_ready()
        time.sleep(10)
    log(f"wlan0: no known network joined ({failures} attempts, last: {out or rc})")
    return False


def _wittypi(func, timeout=20):
    """Run one utilities.sh function. Clearing an alarm can take longer than the 3 s
    tools/witty_pi_4.py allows, and i2cget/i2cset live in /usr/sbin."""
    env = dict(os.environ, PATH=os.environ.get("PATH", "/usr/bin:/bin") + ":/usr/sbin:/sbin")
    try:
        r = subprocess.run(["bash", "-c", f"cd {WITTYPI_DIR} && . ./utilities.sh && {func}"],
                           capture_output=True, text=True, timeout=timeout, env=env)
        return r.returncode, r.stdout.strip()
    except (OSError, subprocess.SubprocessError) as e:
        return None, str(e)


def suspend_shutdown_alarm(attempts=3):
    """Clear the Witty Pi shutdown alarm and read it back. If it stays set, the
    Witty Pi cuts power at the end of the ON slot, in the middle of the session."""
    for i in range(attempts):
        _wittypi("clear_shutdown_time")
        rc, alarm = _wittypi("get_shutdown_time")
        if rc == 0 and alarm.endswith(ALARM_CLEARED):
            return True
        log(f"Witty Pi shutdown alarm still {alarm!r} (attempt {i + 1})")
        time.sleep(2)
    log("could not clear the Witty Pi shutdown alarm: the node may power off at the end of its slot")
    return False


def _schedule_text():
    from tools import recovery_boot as rb
    try:
        with open(os.path.join(rb.WITTYPI_DIR, "schedule.wpi")) as f:
            return f.read()
    except OSError:
        return None


def _set_alarm(regs, t):
    """Write a Witty Pi alarm (second, minute, hour, day) for `t` and read it back.

    The firmware checks the alarms every second and fires one when the RTC is 0-1 s past
    it; each register write re-enables it. Written one register at a time, the alarm passes
    through mixes of old and new fields, and one could be "now" (a shutdown alarm would then
    cut a healthy session). Day 0 first: no RTC day matches it (the firmware counts
    day * 86400 + time, the RTC's day is 1-31), then second, minute, hour, and the day last."""
    from datetime import datetime
    from tools import recovery_boot as rb
    d = datetime.fromtimestamp(t)
    want = [rb._bcd(v) for v in (d.second, d.minute, d.hour, d.day)]
    rb.i2c_set(regs[3], 0)
    for reg, value in zip(regs, want):
        rb.i2c_set(reg, value)
    got = [rb.i2c_get(reg) for reg in regs]
    if got != want:
        raise RuntimeError(f"alarm read back as {got}, not {want}")


def hold_alarms(state, left):
    """Keep the Witty Pi alarms right for the session; True when the shutdown alarm is.

    With a schedule.wpi: the shutdown alarm is the session's end + ALARM2_SLACK_S (a
    backstop: a hung Pi or a dead remote-debug.service is still powered off), and the
    startup alarm a slot at least WAKE_MARGIN_S after that. Both are timed by the Witty Pi
    RTC's now + the time left, not the system clock (it can be a day off). Each is written
    only when it is off: the shutdown alarm when it isn't the backstop (a schedule or
    emergency-off command set it, or the session was extended), the startup alarm when it
    is unset or would fire before the backstop + WAKE_MARGIN_S.
    Without a schedule.wpi (bench, parked) the shutdown alarm stays cleared, as before.
    Reads only, on a tick where nothing changed."""
    from tools import recovery_boot as rb
    from tools.ensure_next_wake import armed_startup
    text = _schedule_text()
    schedule = rb.parse_schedule(text) if text else None
    if schedule is None or left is None:
        rc, alarm = _wittypi("get_shutdown_time")
        if rc == 0 and alarm.endswith(ALARM_CLEARED):
            return True
        log(f"Witty Pi shutdown alarm is set ({alarm!r}): clearing it")
        return suspend_shutdown_alarm()
    try:
        now = rb.rtc_now()
        cut = now + max(0, left) + ALARM2_SLACK_S
        armed = armed_startup([rb.i2c_get(r) for r in rb.ALARM2_REGS], now)
        if armed is None or abs(armed - cut) > ALARM_TOLERANCE_S:
            _set_alarm(rb.ALARM2_REGS, cut)
            log(f"Witty Pi shutdown alarm set to {time.strftime('%d %H:%M:%S', time.localtime(cut))} "
                "(RTC): the session's end + backstop")
    except (OSError, subprocess.SubprocessError, ValueError, RuntimeError) as e:
        log(f"can't set the backstop shutdown alarm ({e}): clearing it instead")
        return suspend_shutdown_alarm()
    if _runtime_flag("emergency_mode"):
        return True                           # emergency mode sets the next capture's startup
    try:
        armed = armed_startup([rb.i2c_get(r) for r in rb.ALARM1_REGS], now)
        if armed is None or armed < cut + WAKE_MARGIN_S:
            slot = rb.next_on_start(schedule, cut + WAKE_MARGIN_S)
            if slot is None:
                log("schedule.wpi has no slot after the session: startup alarm left as it is")
            else:
                _set_alarm(rb.ALARM1_REGS, slot)
                log(f"Witty Pi startup alarm set to {time.strftime('%d %H:%M:%S', time.localtime(slot))} "
                    "(RTC): the first slot after the session")
    except (OSError, subprocess.SubprocessError, ValueError, RuntimeError) as e:
        log(f"can't check the startup alarm: {e}")
    return True


def rearm_schedule():
    """Re-arm the Witty Pi from the installed schedule.wpi (runScript.sh). Never writes it."""
    try:
        from tools.wittypi_control import installed_schedule_exists
        if not installed_schedule_exists():
            log("no schedule.wpi installed: nothing to re-arm")
            return True
        from tools.witty_pi_4 import WittyPi4
        nxt = WittyPi4().apply_schedule()
        log(f"Witty Pi schedule re-armed, next startup: {nxt}")
        return nxt not in (None, "-")
    except Exception as e:
        log(f"could not re-arm the Witty Pi schedule: {e}")
        return False


def _size_limit(handler):
    """The mDot's current payload limit: the real handler's, or the daemon's over RPC."""
    limit = getattr(handler, "current_size_limit", None)
    if not isinstance(limit, int):
        try:
            limit = int(handler.get_size_limit())
        except Exception:
            limit = 242
    return limit


def send_status(state, handler=None):
    """LoRa uplink {"dbg":1,"rd":<min left>,"tn":0/1,"cl":0/1,"ts":<epoch>,"wf":0/1,
    "tt":0/1,"wa":0/1}; best effort. tt: ticktalk is stopped for the session; wa: the
    Witty Pi shutdown alarm is cleared.

    Trimmed to the mDot's payload limit like the 5001 reply, dropping fields from
    the end. {"dbg":1,"rd":N} (about 17 B) is the least the server needs to confirm
    the request; below that (SF10, 11 B) nothing useful fits and nothing is sent.
    """
    left = 0
    if state and state.get("active"):
        left = max(0, int((state["until"] - time.time()) // 60))
    fields = [("dbg", 1), ("rd", left), ("tn", int(bool(state and state.get("tailscale")))),
              ("cl", int(bool(state and state.get("cellular")))), ("ts", int(time.time())),
              ("wf", int(bool(state and state.get("wifi")))),
              ("tt", int(bool(state and state.get("ticktalk_stopped")))),
              ("wa", int(bool(state and state.get("alarm_cleared"))))]   # last: dropped first when space is short
    try:
        if handler is None:
            from tools.lora_handler_concurrent import get_lora_handler
            handler = get_lora_handler()
        if handler is None:
            log("no LoRa handler: status not sent")
            return False
        from tools.lora_debug_integration import encode_for_limit
        limit = _size_limit(handler)
        payload, dropped = encode_for_limit(fields, limit)
        if "rd" in dropped:
            log(f"payload limit {limit} B is too small for a status uplink: not sent")
            return False
        ok = bool(handler.transmit(payload.hex()))
        log(f"status uplink {'sent' if ok else 'failed'}: {payload.decode()}")
        return ok
    except Exception as e:
        log(f"status uplink failed: {e}")
        return False


# --- session control ------------------------------------------------------------------------

class _Lock:
    """Serialize start/stop/tick across lora_daemon, the timer and the CLI."""

    def __init__(self, blocking=True):
        self.blocking = blocking
        self.fd = None

    def __enter__(self):
        os.makedirs(DATA_DIR, exist_ok=True)
        self.fd = os.open(LOCK_FILE, os.O_CREAT | os.O_RDWR, 0o664)
        try:
            fcntl.flock(self.fd, fcntl.LOCK_EX | (0 if self.blocking else fcntl.LOCK_NB))
        except BlockingIOError:
            os.close(self.fd)
            self.fd = None
        return self.fd is not None

    def __exit__(self, *exc):
        if self.fd is not None:
            os.close(self.fd)


def load_state():
    return _read_json(STATE_FILE)


def start(minutes=DEFAULT_MINUTES, source="cli", handler=None, connection="cellular"):
    """Start the session, or extend a running one to `minutes` from now.

    connection: "cellular" (18 98) straight to the modem; "wifi" (18 99) WiFi or
    nothing, so no SIM data; "auto" (18 9A) WiFi if a known network answers,
    else cellular."""
    minutes = clamp_minutes(minutes)
    connection = connection if connection in CONNECTIONS else "cellular"
    with _Lock():
        state = load_state() or {}
        if not session_in_force(state) and mtu_check_running():
            # The check's cleanup takes cellular down: start once it is over. Decided under the
            # lock the check also takes while it writes its pointer and looks for a session
            defer({"minutes": minutes, "source": source, "connection": connection, "at": time.time()})
            return {"deferred": True}
        _remove(DEFERRED_FILE)                    # a newer request wins
        conn = _cellular_connection()
        if not conn and connection != "wifi":
            # a Wi-Fi-only unit: recorded as a Wi-Fi session, so status and uplinks say so
            log(f"no cellular connection set (a Wi-Fi-only unit): {connection} request runs as wifi")
            connection = "wifi"
        if not state.get("active"):
            was_up, _ = cellular_state(conn)
            state = {"active": True, "started": time.time(), "source": source,
                     "connection": conn, "cellular_was_up": was_up, "mode": connection}
        extending = bool(state.get("tailscale")) and state.get("boot_id") == _boot_id()
        if not extending and state.get("mode") != connection:
            # not connected yet: a new code (say 18 9A after 18 99) picks the connection
            log(f"connection {state.get('mode', 'cellular')} -> {connection}")
            state["mode"] = connection
        _set_end(state, minutes * 60)
        log(f"session until {time.strftime('%H:%M', time.localtime(state['until']))} ({minutes} min, from {source})")
        _write_json(STATE_FILE, state)
        _usb_extend(state["until"])
        if extending:
            # already up: the API resends the command until it hears from the node
            state["alarm_cleared"] = hold_alarms(state, _sync_end(state))
            _write_json(STATE_FILE, state)
            send_status(state, handler)
            return state
        # answer at once, so the API stops resending; the full status follows
        send_status(dict(state, tailscale=False, cellular=cellular_state(state["connection"])[0]), handler)
        _establish(state)
    send_status(state, handler)
    return state


def _establish(state):
    """Hold the node up for the session; call with the lock held."""
    state["boot_id"] = _boot_id()
    _write_json(STATE_FILE, state)           # first, so a crash below still expires
    state["alarm_cleared"] = hold_alarms(state, _sync_end(state))
    _systemctl("stop")
    state["ticktalk_stopped"] = not ticktalk_active()
    _connect(state)


def _connect(state):
    """Bring up the session's connection and Tailscale; call with the lock held."""
    conn = state.get("connection") or _cellular_connection()
    mode = state.get("mode", "cellular")
    if not conn and mode != "wifi":
        # a Wi-Fi-only unit: Wi-Fi is its only way in, whatever the code asked for
        log(f"no cellular connection set (a Wi-Fi-only unit): {mode} session uses Wi-Fi only")
        mode = "wifi"
    # WiFi first unless asked for cellular: it costs no data (and is off while LoRa works)
    state["wifi"] = mode != "cellular" and wifi_up() and wait_for_tailscale(WIFI_TAILSCALE_WAIT_S)
    if state["wifi"]:
        state["cellular"] = cellular_state(conn)[0]
        state["tailscale"] = True
    elif mode == "wifi":
        state["cellular"] = False
        state["tailscale"] = False
        log("WiFi only: no known network reachable, and cellular isn't used")
    else:
        state["cellular"] = cellular_state(conn)[0] or cellular_up(conn)
        state["tailscale"] = wait_for_tailscale()
    state["last_try"] = time.time()
    log(f"wifi {'up' if state['wifi'] else 'down'}, cellular {'up' if state['cellular'] else 'down'}, "
        f"tailscale {'online' if state['tailscale'] else 'NOT online'}")
    _write_json(STATE_FILE, state)


def ticktalk_enabled():
    """False when ticktalk.service is disabled or masked, as on a bench unit."""
    return _run([SYSTEMCTL, "is-enabled", "ticktalk.service"], timeout=15)[0] == 0


def ticktalk_active():
    return _run([SYSTEMCTL, "is-active", "ticktalk.service"], timeout=15)[0] == 0


def _retry():
    """Still unreachable: try again every RETRY_S; after REBOOT_AFTER failed retries,
    power-cycle once (a WiFi driver can refuse to associate until the Pi restarts).
    The session survives the restart: tick() re-establishes it. The restart runs
    after the lock is released (it can take minutes: stopping ticktalk, the halt),
    so a start or stop from LoRa or the CLI isn't held up; "rebooted" is saved
    first, so it happens once. A restart that didn't happen (the unit is still
    up) goes back to connecting every RETRY_S, and is tried again after another
    REBOOT_AFTER failed retries, at most RESTART_TRIES times a session."""
    with _Lock():
        state = load_state()
        if not state or not state.get("active") or state.get("tailscale"):
            return None
        if time.time() - state.get("last_try", state.get("started", 0)) < RETRY_S:
            return None
        state["retries"] = state.get("retries", 0) + 1
        restart = state["retries"] > REBOOT_AFTER and not state.get("rebooted")
        if restart:
            state["rebooted"] = True
            _write_json(STATE_FILE, state)
        else:
            log(f"still unreachable: retry {state['retries']}")
            _connect(state)
    if restart:
        log(f"still unreachable after {REBOOT_AFTER} retries: restarting")
        if not power_cycle():
            # still up: back to connecting; another restart only after REBOOT_AFTER
            # more failed retries, and at most RESTART_TRIES in all
            with _Lock():
                state = load_state()
                if state and state.get("active"):
                    state["restart_failures"] = state.get("restart_failures", 0) + 1
                    if state["restart_failures"] < RESTART_TRIES:
                        state["rebooted"] = False
                    state["retries"] = 0
                    state["last_try"] = time.time()
                    _write_json(STATE_FILE, state)
                    log(f"restart failed ({state['restart_failures']} of {RESTART_TRIES}): "
                        "staying up and connecting again")
        return None
    return state


#: The restart comes several retries into a boot, long after the Witty Pi daemon's
#: SYS_UP: no need to wait for it
RESTART_READY_TIMEOUT_S = 5


def power_cycle():
    from tools import safe_restart
    return safe_restart.power_cycle(log=log, run=_run, ready_timeout_s=RESTART_READY_TIMEOUT_S)


def _runtime_flag(name):
    try:
        with open(os.path.join(REPO, "runtime_config.json")) as f:
            return bool(json.load(f).get(name))
    except (OSError, ValueError, AttributeError):
        return False


def _keep_bench_wifi_on():
    """A bench unit (wifi_when_lora_healthy) should never be left with the radio off."""
    if not _runtime_flag("wifi_when_lora_healthy"):
        return
    try:
        from tools.wifi_policy import radio, radio_is_on
    except ImportError:
        from wifi_policy import radio, radio_is_on
    if radio_is_on() is False:
        log("bench unit with the WiFi radio off: turning it on")
        radio(True)


def stop(shutdown=False, handler=None, reason="requested", cancel_deferred=False):
    """End the session and restore normal operation. cancel_deferred: an explicit stop (a
    downlink, the CLI) also cancels a start deferred until the MTU check is over; a session
    that just ran out doesn't (a start can be deferred while a stale one is still marked on)."""
    with _Lock():
        if cancel_deferred and os.path.exists(DEFERRED_FILE):
            log("cancelling the session deferred until the cellular MTU check is over")
            _remove(DEFERRED_FILE)
        state = load_state()
        if not state or not state.get("active"):
            log("no session running")
            _remove(STATE_FILE)
            return False
        log(f"ending session ({reason})")
        conn = state.get("connection") or _cellular_connection()
        _, managed = cellular_state(conn)
        if managed and not state.get("cellular_was_up"):
            cellular_down(conn)
        _usb_prune()
        suspend_shutdown_alarm()              # the session's backstop; re-armed below
        emergency = _runtime_flag("emergency_mode")
        if emergency:
            # emergency mode manages the Witty Pi itself (backstop shutdown alarm, next
            # capture's startup alarm); ticktalk carries on with it
            log("emergency mode is on: Witty Pi schedule not re-armed")
        else:
            rearm_schedule()
        _remove(STATE_FILE)
    send_status({"active": False}, handler)
    if shutdown and not emergency:
        log("powering off; the Witty Pi wakes the Pi at its next slot")
        for cmd in (["doas", "/usr/sbin/shutdown", "-h", "now"], ["sudo", "-n", "/usr/sbin/shutdown", "-h", "now"]):
            if _run(cmd)[0] == 0:
                break
    elif ticktalk_enabled():
        _systemctl("start")
    else:
        # A bench unit: starting ticktalk would run a cycle and its shutdown
        log("ticktalk.service is disabled: not started, the node stays up")
    return True


def mtu_check_running():
    """The cellular MTU check (tools/cellular_mtu_check.py) is under way: its pointer names
    a unit whose job or restore is still active, or whose safety timer hasn't fired yet. The check takes cellular
    down in its cleanup (or its timer does, if the job was killed), so a session started
    meanwhile would lose its link. A pointer left by a job that ended without its cleanup
    doesn't count once its timer has run."""
    try:
        with open(MTU_POINTER) as f:
            unit = f.read().strip()
    except OSError:
        return False
    if not MTU_UNIT_RE.match(unit):
        return False
    for u in (f"{unit}.service", f"{unit}-restore.service"):
        rc, out = _run([SYSTEMCTL, "is-active", u], timeout=15)
        if rc is None or out.strip() in BUSY_STATES:
            return True                       # no answer counts as running, as in field setup
    # The safety timer only while it hasn't fired: a fired one may stay loaded ("elapsed"),
    # and its restore is counted above
    rc, out = _run([SYSTEMCTL, "show", "-p", "SubState", "--value", f"{unit}-restore.timer"], timeout=15)
    return rc is None or out.strip() == "waiting"


def defer(req):
    """Keep a start request until the MTU check is over (a newer one replaces it); call
    with the lock held."""
    _write_json(DEFERRED_FILE, dict(req, deferred_at=time.time(), deferred_mono=time.monotonic(),
                                    boot_id=_boot_id()))
    log(f"the cellular MTU check is running: the {req.get('minutes')} min session from "
        f"{req.get('source', '?')} starts when it is over")


def _deferred_age(req):
    """Seconds since the request was deferred: on the monotonic clock in the same boot
    (a clock step can't drop it), else on the wall clock; None if unreadable."""
    mono, at = req.get("deferred_mono"), req.get("deferred_at")
    if req.get("boot_id") == _boot_id() and isinstance(mono, (int, float)):
        return time.monotonic() - mono
    return time.time() - at if isinstance(at, (int, float)) else None


def _deferred_due():
    """The deferred request to start now, or None (none, too old, or the check still runs).
    A request too old is dropped. Call with the lock held: it is taken from the file here,
    so only one caller starts it."""
    req = _read_json(DEFERRED_FILE)
    if not req:
        return None
    age = _deferred_age(req)
    if age is None or not 0 <= age <= DEFERRED_MAX_S:
        log("dropping a deferred session request: too old (or its time is unreadable)")
        _remove(DEFERRED_FILE)
        return None
    if mtu_check_running():
        return None
    _remove(DEFERRED_FILE)
    return req


def request(minutes, source, connection="cellular"):
    """Ask the timer to start (minutes > 0) or stop (0) a session: for callers that
    can't run it themselves (ticktalk stopping itself would end the call)."""
    _write_json(REQUEST_FILE, {"minutes": int(minutes), "source": source, "at": time.time(),
                               "connection": connection})


def tick():
    """remote-debug.timer: apply a pending request; keep a session in force; expire it."""
    with _Lock(blocking=False) as got:
        if not got:
            return                            # a start/stop is in progress
        req = _read_json(REQUEST_FILE)
        _remove(REQUEST_FILE)
        state = load_state()
        left = None
        due = None
        if not req and not (state and state.get("active")):
            due = _deferred_due()
        if not req and state and state.get("active"):
            before = dict(state)
            old_until = state.get("until")
            left = _sync_end(state)
            if state != before:                   # the end moved, or the cap's start was set
                _write_json(STATE_FILE, state)
                if left and left > 0 and abs(state["until"] - (old_until or 0)) > ALARM_TOLERANCE_S:
                    _usb_extend(state["until"])     # the clock stepped: the USB holder follows
    if req:
        if int(req.get("minutes", 0)) > 0:
            # start() defers it if the cellular MTU check is running
            start(req["minutes"], source=req.get("source", "request"),
                  connection=req.get("connection", "cellular"))
        else:
            stop(reason=f"request from {req.get('source', '?')}", cancel_deferred=True)
        return
    if due:
        # start() defers it again if a new check began meanwhile
        log(f"the cellular MTU check is over: starting the deferred session from {due.get('source', '?')}")
        start(due.get("minutes", DEFAULT_MINUTES), source=due.get("source", "request"),
              connection=due.get("connection", "cellular"))
        return
    if not state or not state.get("active"):
        _keep_bench_wifi_on()
        run_spooled_actions()                 # refused: no session
        return
    if left is None or left <= 0:
        stop(reason="time is up")
        run_spooled_actions()
        return
    if state.get("boot_id") != _boot_id():
        # rebooted mid-session: the boot re-armed the Witty Pi and started ticktalk
        log("rebooted during the session: suspending the schedule and ticktalk again")
        with _Lock():
            state = load_state()
            if state and state.get("active"):
                _establish(state)
        send_status(state)
        return
    # only a session whose alarm was held at its start: one whose Witty Pi didn't answer
    # then isn't retried every 30 s (as before the backstop)
    with _Lock():                             # a stop meanwhile has re-armed the schedule
        st = load_state()
        if st and st.get("active") and st.get("alarm_cleared") \
                and not hold_alarms(st, _sync_end(st)):
            st["alarm_cleared"] = False
            _write_json(STATE_FILE, st)
    if not state.get("tailscale"):
        state = _retry()
        if state and state.get("tailscale"):
            send_status(state)                # an uplink only when it got through
    else:
        poll_ip_commands()                    # ticktalk, which normally polls, is stopped
    run_spooled_actions()


# --- session actions ------------------------------------------------------------------------

def _actions_dir():
    return os.path.join(DATA_DIR, "remote_debug_actions")


def request_action(action_id, action, source):
    """Spool one action for the service (remote-debug.path starts it at once, or the
    timer within 30 s). For callers that can't run it: lora_daemon has NoNewPrivileges,
    and ticktalk is stopped during a session. One file per request, so writers never clash."""
    d = _actions_dir()
    os.makedirs(d, exist_ok=True)
    # written as a dot-prefixed temp file, then renamed: the path unit never starts the
    # service on a half-written request, and the reader ignores temp files
    name = f"{time.time_ns()}_{int(action_id)}.json"
    _write_json(os.path.join(d, "." + name + ".tmp"),
                {"id": int(action_id), "action": int(action), "source": source, "at": time.time()})
    os.replace(os.path.join(d, "." + name + ".tmp"), os.path.join(d, name))


def _service_mask():
    mask = 0
    for name, bit in SERVICE_BITS:
        unit = "remote-debug.timer" if name == "remote-debug" else f"{name}.service"
        if _run([SYSTEMCTL, "is-active", unit], timeout=15)[0] == 0:
            mask |= bit
    return mask


def _version_tag():
    """Release tag as "2026.10.7", with "+N" commits past it and "!" if dirty; or the commit."""
    try:
        from tools import node_version
        v = node_version.software_version()
    except Exception:
        return None
    if not v:
        return None
    if not v.get("release"):
        return v.get("commit")
    y, m, p = v["release"]
    return f"{y}.{m}.{p}" + (f"+{v['ahead']}" if v.get("ahead") else "") + ("!" if v.get("dirty") else "")


def _last_capture_age_min():
    """Minutes since the newest capture in images/ was written, or None."""
    try:
        from tools.data_retention import IMAGES_DIR
        newest = max(e.stat().st_mtime for e in os.scandir(IMAGES_DIR))
    except (OSError, ValueError, ImportError):
        return None
    return max(0, int((time.time() - newest) // 60))


def _action_status(state):
    """Status check: (ok, extra fields in priority order). No SIM data."""
    fields = [("sv", _service_mask()), ("vr", _version_tag()), ("ca", _last_capture_age_min()),
              ("tn", int(bool(state.get("tailscale")))), ("wf", int(bool(state.get("wifi")))),
              ("cl", int(bool(state.get("cellular"))))]
    return 1, [(k, v) for k, v in fields if v is not None]


ACTIONS = {ACTION_STATUS: _action_status}      # code -> fn(state) -> (ok, extra fields)


def send_result(action_id, action, ok, extra=(), error=None, handler=None):
    """LoRa uplink {"ai":<id>,"ac":<action>,"ok":0/1,["er":n,]...extra}; best effort.

    Trimmed like send_status: extra fields drop from the end until it fits the
    mDot's payload limit. The first three ({"ai":255,"ac":1,"ok":1} is 24 B) must fit,
    otherwise nothing is sent."""
    fields = [("ai", int(action_id)), ("ac", int(action)), ("ok", int(bool(ok)))]
    if error:
        fields.append(("er", int(error)))
    fields += list(extra)
    try:
        if handler is None:
            from tools.lora_handler_concurrent import get_lora_handler
            handler = get_lora_handler()
        if handler is None:
            log("no LoRa handler: action result not sent")
            return False
        from tools.lora_debug_integration import encode_for_limit
        limit = _size_limit(handler)
        payload, dropped = encode_for_limit(fields, limit)
        if {"ai", "ac", "ok"} & set(dropped):
            log(f"payload limit {limit} B is too small for an action result: not sent")
            return False
        sent = bool(handler.transmit(payload.hex()))
        log(f"action result {'sent' if sent else 'failed'}: {payload.decode()}")
        return sent
    except Exception as e:
        log(f"action result failed: {e}")
        return False


def handle_action(action_id, action, source="lora", handler=None):
    """Run one action and send its result. Returns the result dict, or None for a
    duplicate (the same id inside ACTION_DEDUP_S, from either transport)."""
    with _Lock():
        state = load_state()
        if not state or not state.get("active"):
            state = None
        else:
            now = time.time()
            seen = {k: t for k, t in (state.get("actions") or {}).items() if now - t < ACTION_DEDUP_S}
            if str(action_id) in seen:
                log(f"action {action_id} ({source}): already handled")
                return None
            seen[str(action_id)] = now
            state["actions"] = seen
            _write_json(STATE_FILE, state)
    result = {"ai": action_id, "ac": action}
    if state is None:
        log(f"action {action_id} ({source}): no session, refused")
        result.update(ok=0, er=ER_NO_SESSION, extra=[])
    elif action not in ACTIONS:
        log(f"action {action_id} ({source}): unknown action {action}")
        result.update(ok=0, er=ER_UNKNOWN, extra=[])
    else:
        try:
            ok, extra = ACTIONS[action](state)
            result.update(ok=ok, er=None, extra=extra)
        except Exception as e:
            log(f"action {action_id} ({source}): failed: {e}")
            result.update(ok=0, er=ER_FAILED, extra=[])
    send_result(action_id, action, result["ok"], result["extra"], result["er"], handler)
    return result


def run_spooled_actions(handler=None):
    """Handle the spooled actions, oldest first; returns how many were taken."""
    d = _actions_dir()
    try:
        names = sorted(n for n in os.listdir(d) if n.endswith(".json") and not n.startswith("."))[:ACTION_BATCH]
    except OSError:
        return 0
    for name in names:
        path = os.path.join(d, name)
        req = _read_json(path)
        _remove(path)
        try:
            aid, act = int(req["id"]), int(req["action"])
        except (TypeError, KeyError, ValueError):
            log(f"{name}: malformed action request dropped")
            continue
        handle_action(aid, act, req.get("source", "?"), handler)
    return len(names)


def poll_ip_commands():
    """Apply what the IP command queue offers, as ticktalk does when it runs (it is
    stopped in a session). Each frame is applied once (tools/command_log.py, so one that
    came over LoRa isn't run again) and acked. Every queued command is applied here, not
    only actions, since ticktalk is stopped. Never raises."""
    try:
        from tools import transmit_ip
        r = transmit_ip.handle_downlink_reply(transmit_ip.poll_downlink(), label="Session IP poll")
        # a new schedule (15 95) or emergency off (99 99) re-arms the Witty Pi, which sets the
        # shutdown alarm again: clear it, or the node powers off at the end of its ON slot
        if any(a.startswith(("schedule=", "emergency_mode=False")) for a in r.get("applied_params", [])):
            suspend_shutdown_alarm()
    except Exception as e:
        log(f"IP command poll failed: {e}")


def main(argv=None):
    p = argparse.ArgumentParser(description="Remote debug session (Tailscale over cellular)")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("start", help="start, or extend the running session")
    s.add_argument("--minutes", type=int, default=DEFAULT_MINUTES)
    s.add_argument("--connection", choices=CONNECTIONS, default="cellular",
                   help="cellular (18 98), wifi only (18 99), or auto: WiFi, else cellular (18 9A)")
    t = sub.add_parser("stop", help="restore normal operation")
    t.add_argument("--shutdown", action="store_true", help="power off instead of running a capture cycle")
    sub.add_parser("status")
    sub.add_parser("tick")
    args = p.parse_args(argv)
    if args.cmd == "start":
        if start(args.minutes, connection=args.connection).get("deferred"):
            print("The cellular MTU check is running: the session starts when it is over "
                  "(remote-debug.timer). `stop` cancels it.")
    elif args.cmd == "stop":
        stop(shutdown=args.shutdown, cancel_deferred=True)
    elif args.cmd == "tick":
        tick()
    else:
        st = load_state()
        if not st or not st.get("active"):
            print("No remote debug session.")
        else:
            left = max(0, int((st["until"] - time.time()) // 60))
            print(f"Session active: {left} min left (until {time.strftime('%H:%M', time.localtime(st['until']))}), "
                  f"started by {st.get('source')} ({st.get('mode', 'cellular')}), cellular {'up' if cellular_state(st.get('connection', 'Quectel'))[0] else 'down'}, "
                  f"tailscale {'online' if tailscale_online() else 'offline'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
