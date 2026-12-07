"""How hard a cellular-only wake may try, given how cellular and power have been.

A unit with no LoRa gateway and no site WiFi sends every reading over cellular,
and when cellular is its only route a wake may keep trying for most of the wake
(transmit_ip.cellular_wake_budget_s) and power the modem at wake start
(tools/cellular_warmup.py). At a site with no usable signal, or in a carrier
outage, that keeps the modem searching (0.6-0.9 W) and the Pi up (about 2 W)
for most of every wake: about 0.4 Wh a wake instead of about 0.12 Wh. A modem
transmitting hard on top of segmentation, or a pack near empty, also risks a
brownout. There is no battery charge reading on the units (tools/battery_manager.py),
so this uses what can be seen:

1. Backoff. A wake whose cellular attempt failed (no connection, no tailnet
   over it, or nothing delivered) counts once; a delivered upload over cellular
   resets the count. The failure is counted when the attempt starts
   (record_start), so a wake cut off mid-attempt (power, max-awake) still counts.
   - After BACKOFF_AFTER failed wakes in a row: the normal connect timeout only
     (no wake-long wait) and no warm-up.
   - After SKIP_AFTER: cellular is tried only on every other wake. Readings wait
     in the IP queue (max_queue_age_days, max_queue_depth), so nothing is lost
     unless this goes on for days.
2. Brownout guard. If the Pi flagged under-voltage this boot, or on the last
   wake, no warm-up and no wake-long wait (get_throttled bits 0 and 16). The
   flags reset at a reboot, so a wake whose attempt or warm-up never finished
   (record_start without record_attempt: likely a power cut) also counts as
   a brownout on the last wake.
3. Daily budget. Time spent bringing cellular up (cellular_up) and in the warm-up's
   registration wait is added up per local day; past DAILY_BUDGET_S (default
   20 min, ip_upload.cellular_daily_budget_min) only short tries are made.
4. Data cap. Once the unit's lifetime cellular total (tools/cellular_usage.py,
   data/cellular_usage.json) passes DATA_CAP_BYTES (450 MB of the SIM's 500 MB;
   ip_upload.cellular_data_cap_mb), cellular is for emergency and server-requested
   uploads, plus one short connection a day for a routine upload (a reading, the
   backlog within the metered cap, and the server's commands); everything else
   queues. A missing or unreadable counter counts as 0.
Emergency mode and a server-requested upload are never skipped (they keep the
normal timeout, not the wake-long wait, once backoff, brownout or budget applies).

State: data/cellular_health.json on the card, so it carries across wakes.
"""
import math
import os
import subprocess
import time
from typing import Dict, NamedTuple, Optional, Tuple

STATE_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                          "data", "cellular_health.json")
BACKOFF_AFTER = 2
SKIP_AFTER = 6
DAILY_BUDGET_S = 20 * 60
DATA_CAP_BYTES = 450_000_000
# Downlink 1B 9B NN raises the cap after a SIM top-off: NN is the SIM's total volume in
# 500 MB blocks (1NCE's lifetime SIM is one block; each top-off adds one), and the cap is
# 90% of it, as the default 450 MB is of 500 MB. Raise-only, at most MAX_SIM_BLOCKS.
SIM_BLOCK_MB = 500
CAP_PERCENT = 90
MAX_SIM_BLOCKS = 20             # 10 GB: catches a garbled byte, far above any plan in use
#: Past the data cap: routine bring-ups a day until one delivers a reading
CAP_TRIES_PER_DAY = 3
#: get_throttled: 0 = under-voltage now, 16 = under-voltage since boot
UNDERVOLT_BITS = (1 << 0) | (1 << 16)


class Policy(NamedTuple):
    try_cellular: bool
    long_wait: bool
    warmup: bool
    reason: str
    brownout: bool = False      # under-voltage this boot or on the last wake
    budget_used: bool = False   # the daily connect budget is used up


def _boot() -> str:
    """This boot's id; if unreadable, the boot time (wall clock less uptime, to
    the minute), so a wake's iterations and processes still share one key."""
    try:
        from tools.config_io import current_boot_id
        b = current_boot_id()
        if b:
            return b
    except Exception:   # noqa: BLE001
        pass
    try:
        with open("/proc/uptime") as f:
            up = float(f.read().split()[0])
        return f"t{int((time.time() - up) // 60)}"
    except (OSError, ValueError):
        return ""


def _today() -> str:
    return time.strftime("%Y-%m-%d", time.localtime())


def _load(path: str, repair: bool = False) -> Dict:
    """The state; {} on first use (no file and no backup). An unreadable file
    raises, so _update's caller can fail safe (policy: short tries only). When
    neither the file nor its backup can be read and `repair` is set (only under
    the state lock, in _update), both are moved aside first, so only this wake
    fails safe and the next one starts clean."""
    from tools import config_io
    try:
        return config_io.read_json(path)
    except FileNotFoundError:
        return {}
    except config_io.ConfigUnreadable:
        if not repair:
            raise
        stamp = time.strftime("%Y%m%d-%H%M%S")
        for bad in (path, path + ".bak"):
            try:
                os.replace(bad, f"{bad}.corrupt-{stamp}")
            except OSError:
                pass
        raise


def _save(path: str, st: Dict) -> None:
    from tools import config_io
    os.makedirs(os.path.dirname(path), exist_ok=True)
    config_io.write_json(path, st, mode=0o644)    # errors reach _update (policy fails safe)


def _update(fn, path: Optional[str] = None, on_error=None):
    """Read-modify-write the state under its lock; returns fn's result. If the
    state can't be read or written: on_error() if given, else fn on an empty state."""
    path = path or STATE_PATH
    try:
        from tools import config_io
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with config_io.locked(path):
            st = _load(path, repair=True)
            out = fn(st)
            _save(path, st)
            return out
    except Exception as exc:   # noqa: BLE001 - never stop the wake over bookkeeping
        print(f"⚠️ Cellular health: {exc}")
        if on_error is not None:
            return on_error()
        return fn({})


def throttled_undervolt() -> bool:
    """Whether the Pi flagged under-voltage now or since boot. False if unreadable."""
    try:
        r = subprocess.run(["vcgencmd", "get_throttled"], capture_output=True, text=True, timeout=5)
        return bool(int(r.stdout.strip().split("=")[-1], 16) & UNDERVOLT_BITS)
    except (OSError, subprocess.SubprocessError, ValueError):
        return False


def _daily_budget_s(get_param=None) -> float:
    try:
        from tools.transmit_ip import _load_ip_config
        v = _load_ip_config(None).get("cellular_daily_budget_min")
        if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0:
            return float(v) * 60
    except Exception:   # noqa: BLE001
        pass
    return DAILY_BUDGET_S


def _cap_mb_or_none(v) -> Optional[float]:
    """A usable cellular_data_cap_mb value, else None (the default applies)."""
    if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and v > 0:
        return float(v)
    return None


def _data_cap_bytes() -> int:
    try:
        from tools.transmit_ip import _load_ip_config
        v = _cap_mb_or_none(_load_ip_config(None).get("cellular_data_cap_mb"))
        if v is not None:
            return int(v * 1_000_000)
    except Exception:   # noqa: BLE001
        pass
    return DATA_CAP_BYTES


def cap_mb_for(blocks: int) -> int:
    """The data cap, MB, for a SIM of `blocks` x 500 MB: 90% of it."""
    return blocks * SIM_BLOCK_MB * CAP_PERCENT // 100     # integer math: no float rounding


def raise_data_cap(blocks, config_path: Optional[str] = None) -> Tuple[bool, str]:
    """Downlink 1B 9B: set ip_upload.cellular_data_cap_mb to 90% of a SIM of `blocks`
    x 500 MB, only if that raises the cap now in force. (applied, message); never raises."""
    if not isinstance(blocks, int) or isinstance(blocks, bool) or not 1 <= blocks <= MAX_SIM_BLOCKS:
        return False, f"data cap: {blocks!r} SIM blocks is outside 1-{MAX_SIM_BLOCKS}; not changed"
    new_mb = cap_mb_for(blocks)
    try:
        try:
            from tools import config_io, transmit_ip
        except ImportError:     # run from tools/, as the dispatcher's own import allows
            import config_io
            import transmit_ip
        path = config_path or transmit_ip._DEFAULT_CONFIG_PATH
        with config_io.locked(path):
            cfg = config_io.read_json(path)
            ip = cfg.setdefault("ip_upload", {})
            if not isinstance(ip, dict):
                return False, "data cap: ip_upload in runtime_config.json is not an object; not changed"
            cur = _cap_mb_or_none(ip.get("cellular_data_cap_mb"))
            cur = DATA_CAP_BYTES / 1e6 if cur is None else cur
            if new_mb <= cur:
                return False, (f"data cap: {new_mb} MB ({blocks} x {SIM_BLOCK_MB} MB SIM) would not raise "
                               f"the cap of {cur:.0f} MB; not changed")
            ip["cellular_data_cap_mb"] = new_mb
            config_io.write_json(path, cfg)
    except Exception as e:      # noqa: BLE001 - a command must never crash the wake
        return False, f"data cap: could not update runtime_config.json ({type(e).__name__}: {e}); not changed"
    return True, f"data cap raised from {cur:.0f} MB to {new_mb} MB ({blocks} x {SIM_BLOCK_MB} MB SIM)"


def _cap_reason() -> str:
    """Why the lifetime data cap stops routine cellular use; "" if under it or
    the counter can't be read (the cap only limits cellular). Never raises."""
    try:
        from tools import cellular_usage
        total = int(cellular_usage._read(cellular_usage.STATE_PATH).get("total_bytes", 0) or 0)
        cap = _data_cap_bytes()
        if total > cap:
            return (f"cellular data cap reached ({total / 1e6:.0f} MB used of "
                    f"{cap / 1e6:.0f} MB); emergency, requested and one routine connection a day")
    except Exception:   # noqa: BLE001
        pass
    return ""


def _capped_policy(capped: str, path: Optional[str], decide_skip: bool) -> Policy:
    """Past the data cap: one short connection a day for a routine upload, so a
    unit with no LoRa or WiFi still sends a reading, its backlog within the
    metered cap, and receives the server's commands (a raised cap, a schedule
    change). A try that delivers nothing (a modem fault, no signal) doesn't use
    the day's connection: later wakes try again, up to CAP_TRIES_PER_DAY tries.
    The warm-up never connects."""
    if not decide_skip:
        return Policy(False, False, False, capped)

    def decide(st: Dict) -> Policy:
        # The counts are kept by record_start (when a bring-up really starts: a
        # wake that then skips it doesn't count) and record_attempt (a delivery)
        _roll_cap_day(st)
        if st.get("cap_done"):
            return Policy(False, False, False, capped + "; today's connection was made")
        tries = int(st.get("cap_tries", 0) or 0)
        if tries >= CAP_TRIES_PER_DAY:
            return Policy(False, False, False,
                          capped + f"; today's {CAP_TRIES_PER_DAY} tries failed")
        return Policy(True, False, False,
                      capped + f"; today's connection (try {tries + 1} of {CAP_TRIES_PER_DAY})")
    # Unreadable state: no connection (the state is repaired for the next wake)
    return _update(decide, path, on_error=lambda: Policy(False, False, False, capped))


def _roll_cap_day(st: Dict) -> None:
    if st.get("cap_day") != _today():
        st["cap_day"], st["cap_tries"], st["cap_done"] = _today(), 0, False


def _roll_day(st: Dict) -> None:
    if st.get("day") != _today():
        st["day"] = _today()
        st["cellular_s_today"] = 0.0


def _note_boot(st: Dict, boot: str) -> None:
    """Keep the previous boot's brownout flag when a new boot starts. An
    attempt left open by an earlier boot never finished: count it as one."""
    if boot and st.get("boot") != boot:
        unfinished = any(bool(st.get(k)) and st.get(k) != boot
                         for k in ("open_boot", "warmup_open_boot"))
        st["prev_boot_brownout"] = bool(st.get("boot_brownout", False)) or unfinished
        st["boot"] = boot
        st["boot_brownout"] = False
        st.pop("open_boot", None)
        st.pop("warmup_open_boot", None)


def policy(emergency: bool = False, requested: bool = False, path: Optional[str] = None,
           undervolt: Optional[bool] = None, decide_skip: bool = True) -> Policy:
    """How this wake may use cellular. Never raises. decide_skip=False (the
    warm-up) leaves the every-other-wake decision to the upload, which makes
    it once per boot."""
    if not (emergency or requested):
        capped = _cap_reason()
        if capped:
            return _capped_policy(capped, path, decide_skip)
    boot = _boot()
    uv = throttled_undervolt() if undervolt is None else undervolt
    budget = _daily_budget_s()

    def decide(st: Dict) -> Policy:
        _roll_day(st)
        _note_boot(st, boot)
        if uv:
            st["boot_brownout"] = True
        fails = int(st.get("consecutive_failures", 0) or 0)
        reasons = []
        long_wait = warmup = True
        if fails >= BACKOFF_AFTER:
            long_wait = warmup = False
            reasons.append(f"{fails} failed cellular wakes in a row")
        brownout = bool(st.get("boot_brownout") or st.get("prev_boot_brownout"))
        if brownout:
            long_wait = warmup = False
            reasons.append("under-voltage " + ("this boot" if st.get("boot_brownout") else "on the last wake"))
        used = float(st.get("cellular_s_today", 0) or 0)
        budget_used = used >= budget
        if budget_used:
            long_wait = warmup = False
            reasons.append(f"daily cellular budget used ({used / 60:.0f} of {budget / 60:.0f} min)")
        try_cell = True
        if fails >= SKIP_AFTER and not (emergency or requested) and decide_skip:
            if st.get("skip_boot") != boot or not boot:
                st["skip_boot"] = boot
                st["skip"] = not st.get("skipped_last", False)
                st["skipped_last"] = st["skip"]
            if st.get("skip"):
                try_cell = False
                reasons.append("every other wake while cellular keeps failing")
        return Policy(try_cell, long_wait, warmup, "; ".join(reasons), brownout, budget_used)

    # State unreadable or unwritable (a damaged or read-only card): fail toward
    # short tries and no warm-up, since nothing can be counted or limited
    return _update(decide, path, on_error=lambda: Policy(True, False, False, "cellular health state unavailable"))


def _count_failure(st: Dict, boot: str) -> None:
    if boot and st.get("last_ok_boot") == boot:
        # A delivery already succeeded this wake: don't count it, but mark it so a
        # waiting upload doesn't spend another full connect on it (failed_recently)
        st["last_fail_boot"] = boot
        st["last_fail"] = time.time()
        return
    if st.get("last_fail_boot") != boot or not boot:
        st["consecutive_failures"] = int(st.get("consecutive_failures", 0) or 0) + 1
        st["last_fail_boot"] = boot
        st["last_fail"] = time.time()


def record_start(count_failure: bool = True, path: Optional[str] = None) -> None:
    """Before a cellular bring-up (count_failure) or the warm-up's registration
    wait: the wake counts as failed, and the attempt is open, until
    record_attempt / record_end. Left open, the next boot treats it as a power cut."""
    boot = _boot()

    def rec(st: Dict) -> None:
        _note_boot(st, boot)
        # The warm-up's wait has its own key: it runs alongside an upload's bring-up
        st["open_boot" if count_failure else "warmup_open_boot"] = boot
        if count_failure:
            _count_failure(st, boot)
            _roll_cap_day(st)
            st["cap_tries"] = int(st.get("cap_tries", 0) or 0) + 1   # past the data cap: a try

    _update(rec, path)


def record_attempt(ok: bool, seconds: float, path: Optional[str] = None,
                   close_open: bool = True, delivered: Optional[bool] = None) -> None:
    """The end of a cellular attempt: ok once a reading was delivered over it.
    A failure counts once per boot (already, if record_start ran); a success
    resets the count and clears the failure record_start counted. `delivered`
    (default: ok) is whether a reading actually went: only that uses the day's
    connection past the data cap (a link that worked but ran out of time
    before sending anything doesn't)."""
    if delivered is None:
        delivered = ok
    boot = _boot()

    def rec(st: Dict) -> None:
        _roll_day(st)
        if close_open:      # False: another upload's bring-up owns the open attempt
            st.pop("open_boot", None)
        st["cellular_s_today"] = float(st.get("cellular_s_today", 0) or 0) + max(0.0, seconds)
        if ok:
            st["consecutive_failures"] = 0
            st["last_fail_boot"] = None
            st["last_ok_boot"] = boot
            st["last_ok"] = time.time()
        else:
            _count_failure(st, boot)
            st["last_fail"] = time.time()   # failed_recently times from the latest failure
        if delivered:
            _roll_cap_day(st)
            st["cap_done"] = True       # past the data cap: the day's connection was made

    _update(rec, path)


def capped_day_spent(path: Optional[str] = None) -> str:
    """Past the data cap, why no routine bring-up is left today ("" if one is, or
    under the cap). Read only, for a check made after waiting on the connect lock."""
    capped = _cap_reason()
    if not capped:
        return ""
    st = _load(path or STATE_PATH)
    if st.get("cap_day") != _today():
        return ""
    if st.get("cap_done"):
        return "past the data cap, today's connection was made"
    if int(st.get("cap_tries", 0) or 0) >= CAP_TRIES_PER_DAY:
        return f"past the data cap, today's {CAP_TRIES_PER_DAY} tries failed"
    return ""


#: A bring-up that failed this recently in this boot isn't repeated by an
#: upload that was waiting for it (tools/lock_utils.py cellular_connect_lock)
RECENT_FAILURE_S = 300


def failed_recently(path: Optional[str] = None) -> bool:
    """Whether a cellular bring-up already failed in this boot within
    RECENT_FAILURE_S: a second upload of the same wake then queues its reading
    instead of spending another full connect timeout."""
    boot = _boot()
    st = _load(path or STATE_PATH)
    return (bool(boot) and st.get("last_fail_boot") == boot and not st.get("open_boot")
            and 0 <= time.time() - float(st.get("last_fail", 0) or 0) < RECENT_FAILURE_S)


def record_searching(seconds: float, path: Optional[str] = None) -> None:
    """The end of the warm-up's registration wait: modem-on time outside
    cellular_up, and the attempt record_start opened is closed."""
    def rec(st: Dict) -> None:
        _roll_day(st)
        st.pop("warmup_open_boot", None)
        st["cellular_s_today"] = float(st.get("cellular_s_today", 0) or 0) + max(0.0, seconds)
    _update(rec, path)


def note_brownout(path: Optional[str] = None, undervolt: Optional[bool] = None) -> None:
    """Remember an under-voltage flag seen this boot, for the next wake's policy."""
    uv = throttled_undervolt() if undervolt is None else undervolt
    boot = _boot()

    def rec(st: Dict) -> None:
        _note_boot(st, boot)      # every upload: keeps "the last wake" current
        if uv:
            st["boot_brownout"] = True
    _update(rec, path)
