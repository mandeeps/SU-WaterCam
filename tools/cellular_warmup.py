"""Power the cellular modem at the start of a wake, on a cellular-only unit.

A unit with no LoRa gateway in range and no site WiFi sends every reading over
cellular. Normally the modem gets USB power only when the IP upload needs it,
after capture and segmentation, and then has to show up in NetworkManager
(20-40 s) and register on the network (a minute or more near the edge of
coverage) while the wake's time runs out. With ip_upload.cellular_warmup true,
USB goes on as the wake starts, so the modem registers during capture and
segmentation. NetworkManager doesn't activate the connection (autoconnect is
off), so no data is used until the upload calls cellular_up.

Off by default. Turn it on only on a unit that is cellular-only: a modem that
registers costs 0.6-0.9 W for the whole capture, and a wake that ends up using
WiFi or LoRa pays for nothing (docs/POWER_ANALYSIS.md). It is skipped when WiFi
is already connected at wake start, when the cellular connection autoconnects
(it is then managed elsewhere) or doesn't exist, after the first wake-start
of a boot, and when tools/cellular_health.py says not to (cellular failing on
recent wakes, under-voltage, or the daily cellular budget used).

The modem's start-up current and its registration bursts are kept away from
the heavy steps (coregistration, segmentation): USB goes on under the power
lock (tools/lock_utils.py upload_power_turn: after any capture in progress),
which is held until ModemManager reports the modem registered, or failed, or
REGISTER_WAIT_S (30 s) has passed. Registration took 18-25 s where measured; the
cap keeps the first capture inside the graph's 60 s period (#381). A modem not
registered by then keeps registering during segmentation. Once registered, an idle modem transmits only rarely. This runs on its
own thread, so photos and the thermal frame are taken meanwhile; the heavy
steps wait for the lock (up to 120 s).

The USB holder is HOLDER (tools/usb_power.py). The IP upload calls finish()
when it is done: cellular_up has taken its own "cellular" holder by then, so
the modem stays powered until cellular goes down; if cellular was never
needed, the modem goes off there. finish() also turns USB off when only
holders whose process has ended are left (tools/usb_power.prune).
"""
import os
import threading
import time

HOLDER = "cellular-warmup"
#: Once per boot (/tmp is cleared at boot): later iterations of the wake find
#: the modem powered already, or cellular up
MARKER = "/tmp/watercam-cellular-warmup"
#: Written by finish(): an upload is already done, so a warm-up thread still
#: waiting for the power lock must not power the modem after it (a file, as
#: the upload may run in another process)
FINISHED = "/tmp/watercam-cellular-warmup.done"
#: The power lock is held after USB goes on until the modem is registered, at
#: most this long: the first capture's coregistration waits behind it, and a
#: capture whose steps run past the 60 s period is lost (#381). Registration
#: measured 18-25 s.
REGISTER_WAIT_S = 30
#: How often ModemManager's state is read meanwhile
POLL_S = 2
#: ModemManager states that end the wait: registration is done (or past), or
#: it won't happen this wake
DONE_STATES = ("registered", "connecting", "connected", "disconnecting", "failed", "locked")
#: Wait at most this long for a heavy step to free the power lock
LOCK_WAIT_S = 30


def _power_on() -> None:
    from tools.lock_utils import upload_power_turn
    from tools.usb_power import acquire
    try:
        # After any capture in progress, like an upload (tools/lock_utils.py)
        with upload_power_turn("cellular warm-up", LOCK_WAIT_S) as held:
            if not held:
                # No turn on the power lock: don't start the modem during a capture
                print("📶 Cellular warm-up skipped: no turn on the power lock (a capture or upload held it)")
                return
            if os.path.exists(FINISHED):
                print("📶 Cellular warm-up: the upload is already done — not powering the modem")
                return
            if acquire(HOLDER):
                if os.path.exists(FINISHED):
                    # finish() ran between the check above and acquire(): give it back
                    from tools.usb_power import release
                    release(HOLDER)
                    print("📶 Cellular warm-up: the upload finished meanwhile — modem not kept on")
                    return
                print("📶 Cellular warm-up: modem powered at wake start to register during capture")
                try:
                    from tools import cellular_health
                    cellular_health.record_start(count_failure=False)   # open until the wait ends
                except Exception:   # noqa: BLE001
                    pass
                started = time.monotonic()
                state = _wait_registered(REGISTER_WAIT_S)
                waited = time.monotonic() - started
                summary = ""
                try:
                    from tools.transmit_ip import modem_summary
                    summary = modem_summary()
                except Exception:   # noqa: BLE001
                    pass
                print(f"📶 Cellular warm-up: modem {state or 'state unknown'} after {waited:.0f} s"
                      + (f" ({summary})" if summary else ""))
                try:
                    from tools import cellular_health
                    cellular_health.record_searching(waited)
                    cellular_health.note_brownout()
                except Exception:   # noqa: BLE001
                    pass
                return
            print("⚠️ Cellular warm-up: USB power could not be switched on")
    except Exception as e:   # noqa: BLE001 - never stop the wake
        print(f"⚠️ Cellular warm-up failed: {e}")
    # Not powered: the next iteration of this wake may try again
    try:
        os.unlink(MARKER)
    except OSError:
        pass


def _modem_state(timeout_s: float = 10) -> str:
    """ModemManager's state for the modem ("registered", ...); "" if none yet."""
    import subprocess
    try:
        r = subprocess.run(["mmcli", "-m", "any", "-K"], capture_output=True, text=True,
                           timeout=max(1.0, timeout_s))
    except (OSError, subprocess.SubprocessError):
        return ""
    for line in (r.stdout or "").splitlines():
        key, _, val = line.partition(":")
        if key.strip() == "modem.generic.state":
            return val.strip()
    return ""


def _wait_registered(timeout_s: float) -> str:
    """Wait until the modem's state is one of DONE_STATES or timeout_s passes;
    returns the last state read. Local only: no data is used."""
    end = time.monotonic() + timeout_s
    state = ""
    while True:
        # Never past the deadline: a query may take seconds, and the lock is held meanwhile
        left = end - time.monotonic()
        if left <= 0:
            return state
        state = _modem_state(min(10.0, left)) or state
        if state in DONE_STATES or time.monotonic() >= end:
            return state
        if os.path.exists(FINISHED):    # the upload is done (finish()): stop holding the lock
            return state or "cancelled"
        time.sleep(max(0.0, min(POLL_S, end - time.monotonic())))   # never past the deadline


def start(config_path=None, wait=False) -> str:
    """Power the modem now if this unit is set up for it; returns why or why not.
    Never raises. wait=True runs it on this thread (tests)."""
    try:
        from tools.transmit_ip import _load_ip_config, cellular_status, wifi_connected
        cfg = _load_ip_config(config_path)
        if cfg.get("cellular_warmup") is not True:
            return "off"
        if not cfg.get("enabled", False):
            return "ip upload disabled"
        if os.path.exists(MARKER):
            return "already done this boot"
        cell = cfg.get("cellular_connection", "Quectel")
        if not isinstance(cell, str) or not cell:
            return "no cellular connection"
        status = cellular_status(cell)
        if not status["exists"] or status["autoconnect"]:
            return "connection missing or autoconnects"
        if wifi_connected():
            return "wifi connected"
        try:
            from tools import cellular_health
            from tools.lora_runtime_integration import get_parameter
            pol = cellular_health.policy(emergency=bool(get_parameter("emergency_mode", False)),
                                         decide_skip=False)
            if not (pol.try_cellular and pol.warmup):
                print(f"📶 Cellular warm-up skipped: {pol.reason}")
                return "policy: " + pol.reason
        except Exception as e:   # noqa: BLE001 - unknown: warm up as configured
            print(f"⚠️ Cellular warm-up: policy unavailable ({e})")
        try:
            with open(MARKER, "w") as f:
                f.write(str(os.getpid()))
        except OSError:
            pass
        if wait:
            _power_on()
        else:
            threading.Thread(target=_power_on, name="cellular-warmup", daemon=True).start()
        return "started"
    except Exception as e:   # noqa: BLE001
        print(f"⚠️ Cellular warm-up not started: {e}")
        return "error"


def finish() -> bool:
    """Give the warm-up's USB hold back; True if USB went off. Only when the
    hold exists, so this never switches off USB that others hold. Then, as the
    upload is done, USB goes off if no live holder is left at all (a holder
    whose process ended without releasing, tools/usb_power.prune). Never raises."""
    off = _finish_warmup()
    try:
        from tools.usb_power import prune
        off = prune() or off
    except Exception as e:   # noqa: BLE001
        print(f"⚠️ USB holders check failed: {e}")
    return off


def holding() -> bool:
    """True while the warm-up holds the modem's USB power. Never raises."""
    try:
        from tools.usb_power import HOLDERS_DIR
        return os.path.exists(os.path.join(HOLDERS_DIR, HOLDER))
    except Exception:   # noqa: BLE001
        return False


def _finish_warmup() -> bool:
    try:
        if os.path.exists(MARKER):
            try:
                with open(FINISHED, "w"):
                    pass
            except OSError:
                pass
        from tools.usb_power import HOLDERS_DIR, release
        if not os.path.exists(os.path.join(HOLDERS_DIR, HOLDER)):
            return False
        off = release(HOLDER)
        print("📶 Cellular warm-up: hold released" + (" — modem off" if off else ""))
        return off
    except Exception as e:   # noqa: BLE001
        print(f"⚠️ Cellular warm-up release failed: {e}")
        return False
