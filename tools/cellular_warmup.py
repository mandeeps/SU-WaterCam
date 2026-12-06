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
(it is then managed elsewhere) or doesn't exist, and after the first wake-start
of a boot.

The modem's start-up current is kept away from the heavy steps: USB goes on
under the power lock (tools/lock_utils.py power_exclusive), held for
SETTLE_S. That runs on its own thread, so the capture doesn't wait for it.

The USB holder is HOLDER (tools/usb_power.py). The IP upload calls finish()
when it is done: cellular_up has taken its own "cellular" holder by then, so
the modem stays powered until cellular goes down; if cellular was never
needed, the modem goes off there.
"""
import os
import threading
import time

HOLDER = "cellular-warmup"
#: Once per boot (/tmp is cleared at boot): later iterations of the wake find
#: the modem powered already, or cellular up
MARKER = "/tmp/watercam-cellular-warmup"
#: The power lock is held this long after USB goes on: the modem's start-up
#: current settles within a few seconds
SETTLE_S = 10
#: Wait at most this long for a heavy step to free the power lock
LOCK_WAIT_S = 30


def _power_on() -> None:
    from tools.lock_utils import power_exclusive
    from tools.usb_power import acquire
    try:
        with power_exclusive("cellular warm-up", LOCK_WAIT_S):
            if acquire(HOLDER):
                print("📶 Cellular warm-up: modem powered at wake start to register during capture")
                time.sleep(SETTLE_S)
                return
            print("⚠️ Cellular warm-up: USB power could not be switched on")
    except Exception as e:   # noqa: BLE001 - never stop the wake
        print(f"⚠️ Cellular warm-up failed: {e}")
    # Not powered: the next iteration of this wake may try again
    try:
        os.unlink(MARKER)
    except OSError:
        pass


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
    hold exists, so this never switches off USB that others hold. Never raises."""
    try:
        from tools.usb_power import HOLDERS_DIR, release
        if not os.path.exists(os.path.join(HOLDERS_DIR, HOLDER)):
            return False
        off = release(HOLDER)
        print("📶 Cellular warm-up: hold released" + (" — modem off" if off else ""))
        return off
    except Exception as e:   # noqa: BLE001
        print(f"⚠️ Cellular warm-up release failed: {e}")
        return False
