#!/home/pi/SU-WaterCam/venv/bin/python
"""IP uplink/downlink transport for SU-WaterCam.

Sends sensor field data to the UFONet FastAPI server over HTTP (WiFi or
cellular) and polls for queued downlink commands.  Designed to run outside of
TickTalkPython so the logic can be tested standalone before integration.

Usage (module)
--------------
    from tools.transmit_ip import IPTransmitter
    tx = IPTransmitter()                  # reads runtime_config.json
    result = tx.send_uplink(channels)     # {"success": bool, "status_code": int|None, ...}
    reply  = tx.poll_downlink()           # {"success": bool, "status_code": int|None, "command": dict|None, ...}
    cmd    = reply["command"]             # dict or None

Usage (CLI smoke-test)
----------------------
    python tools/transmit_ip.py

Configuration
-------------
All settings live in runtime_config.json under the "ip_upload" key.  See the
project docs/IP_TRANSMISSION.md for a full field reference.

Field format
------------
Each field entry in `channels` must match the ChannelItem schema the server expects:
    {"code": "02 01", "payload_hex": "00000064"}

Codes used by this device (from API CHANNEL_REGISTRY):
    "00 01"  device_ts        (8 bytes, UNIX seconds as u64 big-endian)
    "02 01"  battery_pct      (4 bytes, uint32)
    "03 01"  imu_block        (12 bytes)
    "04 01"  gps_block        (8 bytes: lat int32 /1e6, lon int32 /1e6)
    "05 01"  temperature_c    (2 bytes, int16 /100.0)
    "06 01"  humidity_pct     (1 byte, uint8)
    "07 17"  camera_flood_detect  (4 bytes, bool as uint32)
    "07 27"  camera_new_local_max (4 bytes, bool as uint32)
    "08 18"  camera_flood_bitmap  (variable length, raw bitmap bytes as hex string)
    "09 19"  sr_area_threshold_pct        (4 bytes)
    "09 29"  sr_stage_threshold_cm        (4 bytes)
    "09 39"  sr_monitoring_frequency      (4 bytes)
    "09 49"  sr_emergency_frequency       (4 bytes)
    "09 59"  sr_neighborhood_emerg_freq   (4 bytes)
"""

from __future__ import annotations

import os as _os, sys as _sys  # noqa: E401
_REPO = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
if _REPO not in _sys.path:
    _sys.path.insert(0, _REPO)   # so ./tools/transmit_ip.py can import the tools package

import ipaddress
import contextlib
import json
import logging
import math
import os
import re
import socket
import subprocess
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

import requests

from tools import config_io, drop_counter
from tools.privileged import as_root

logger = logging.getLogger(__name__)

# Default config path — relative to the project root (one level above tools/).
_DEFAULT_CONFIG_PATH = os.path.join(
    os.path.dirname(__file__), "..", "runtime_config.json"
)

# Pending-uplink queue directory — persists failed readings for retry next cycle.
_DEFAULT_QUEUE_DIR = os.path.join(
    os.path.dirname(__file__), "..", "data", "ip_uplink_pending"
)

# On cellular a wake drains at most this many queued readings, or this many bytes of
# them (WiFi: all), so a long backlog doesn't cost a month's data in one wake.
CELLULAR_DRAIN_MAX_ENTRIES = 5
CELLULAR_DRAIN_MAX_BYTES = 200_000
# A .tmp file left by a write that never finished, older than this, is removed
ORPHAN_TMP_AGE_S = 300
# The field code of the flood bitmap: only the newest one stays queued
BITMAP_CODE = "08 18"
# A 4xx other than these says the entry itself is wrong; these say try again later
_RETRY_STATUSES = (401, 403, 429)


def _coerce_int(value: Any, default: int) -> int:
    """Return ``int(value)`` or ``default`` if value is missing/invalid."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _coerce_float(value: Any, default: float) -> float:
    """Return ``float(value)`` or ``default`` if value is missing/invalid."""
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _load_ip_config(config_path: Optional[str] = None) -> Dict[str, Any]:
    """Load and return the ip_upload section from runtime_config.json.

    Returns an empty dict (all defaults) if the file is missing or contains
    invalid JSON — runtime_config.json is gitignored and may not exist in fresh
    dev or CI environments.
    """
    # Looked up here, not bound as the default, so tests can point it elsewhere
    config_path = config_path or _DEFAULT_CONFIG_PATH
    try:
        with open(config_path) as f:
            cfg = json.load(f)
    except OSError as exc:
        # Covers FileNotFoundError, PermissionError, and other I/O failures.
        logger.debug("Cannot read config at %s (%s); using defaults", config_path, exc)
        return {}
    except json.JSONDecodeError as exc:
        logger.warning("Invalid JSON in %s: %s; using defaults", config_path, exc)
        return {}
    if not isinstance(cfg, dict):
        logger.warning("Unexpected config format in %s; using defaults", config_path)
        return {}
    ip_cfg = cfg.get("ip_upload", {})
    if not isinstance(ip_cfg, dict):
        logger.warning("ip_upload in %s is not an object; using defaults", config_path)
        return {}
    return ip_cfg


# Commands and the clock are only taken from the server over a transport that
# proves who answered (SU-WaterCam #203): the tailnet (WireGuard to the API's
# tailnet address) or HTTPS with a verified certificate. Anything else still
# gets the upload, but the node neither asks for nor applies commands from it,
# and ignores its Date header.
_TAILNET_NETS = (ipaddress.ip_network("100.64.0.0/10"), ipaddress.ip_network("fd7a:115c:a1e0::/48"))


_STATUS_MAX_AGE_S = 10.0
TAILNET_WAIT_MIN_S = 150    # wait_tailnet's floor: Tailscale over a cellular link at the edge of range; with the 90 s cellular_up, one failed attempt costs at most 4 min, two 8 min of a 10-min wake
_status_cache: Tuple[float, Optional[Dict[str, Any]]] = (float("-inf"), None)


def _tailscale_status(max_age_s: float = _STATUS_MAX_AGE_S) -> Optional[Dict[str, Any]]:
    """``tailscale status --json`` (local only: sends nothing), or None if it can't be read.

    Cached for ``max_age_s``: the trust check runs on every request."""
    global _status_cache
    now = time.monotonic()
    if now - _status_cache[0] < max_age_s:
        return _status_cache[1]
    try:
        r = subprocess.run(["tailscale", "status", "--json"],
                           capture_output=True, text=True, timeout=10)
        status = json.loads(r.stdout)
    except (OSError, subprocess.SubprocessError, ValueError):
        status = None
    if not isinstance(status, dict):
        status = None
    _status_cache = (now, status)
    return status


def _tailnet_peer_addrs(host: str) -> set:
    """The tailnet addresses that may stand for `host`: none unless Tailscale is running.

    A name only gets the addresses of the peer with that name; a literal address
    gets every current peer's. Where the traffic goes is only protected by WireGuard
    when Tailscale is up and the address is a peer's: a DNS answer in 100.64.0.0/10
    alone could come from a hostile network, and with Tailscale down the packets
    would leave over that network in the clear."""
    status = _tailscale_status()
    if not status or status.get("BackendState") != "Running":
        return set()
    try:
        ipaddress.ip_address(host)
        literal = True
    except ValueError:
        literal = False
    addrs = set()
    for peer in (status.get("Peer") or {}).values():
        if literal or (peer.get("DNSName") or "").rstrip(".").lower() == host:
            addrs.update(peer.get("TailscaleIPs") or [])
    return addrs


def _resolves_into_tailnet(host: str) -> bool:
    """True when Tailscale is running and every address `host` resolves to is the
    tailnet address of the peer named `host` (a literal address: of a current peer)."""
    peer_addrs = _tailnet_peer_addrs(host)
    if not peer_addrs:
        return False
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError:
        return False
    addrs = {i[4][0].split("%")[0] for i in infos}
    try:
        return bool(addrs) and all(
            any(ipaddress.ip_address(a) in net for net in _TAILNET_NETS) and a in peer_addrs
            for a in addrs)
    except ValueError:
        return False


def trusted_server(url: str) -> bool:
    """True when replies from `url` can carry commands and the time."""
    from urllib.parse import urlparse
    parsed = urlparse(url or "")
    host = (parsed.hostname or "").lower()
    if parsed.scheme == "https":
        return True                     # requests verifies the certificate
    if host == "localhost":
        return True
    if host.endswith(".ts.net"):
        # A tailnet name proves nothing by itself: over plain http the traffic is only
        # protected if it resolves into the tailnet (WireGuard), so check where it goes
        return _resolves_into_tailnet(host)
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    if ip.is_loopback:
        return True
    # A tailnet address is only reached over WireGuard while Tailscale is up and it
    # is a peer's; otherwise it is routed out over whatever network the node is on
    return any(ip in net for net in _TAILNET_NETS) and _resolves_into_tailnet(host)


def why_untrusted(url: str) -> str:
    """Why trusted_server(url) is False, for the log: the fix differs (a wrong
    server_url, Tailscale down, or a server that isn't on the tailnet)."""
    from urllib.parse import urlparse
    host = (urlparse(url or "").hostname or "").lower()
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if not (host.endswith(".ts.net") or
            (literal is not None and any(literal in net for net in _TAILNET_NETS))):
        return "plain http to an address outside the tailnet"
    status = _tailscale_status()
    if status is None:
        return "Tailscale's status can't be read"
    if status.get("BackendState") != "Running":
        return f"Tailscale isn't running ({status.get('BackendState') or 'unknown'})"
    if not _tailnet_peer_addrs(host):
        return f"{host} isn't a current Tailscale peer"
    return f"{host} doesn't resolve to its Tailscale peer's address"


class IPTransmitter:
    """Handles uplink posting and downlink polling over HTTP.

    Parameters
    ----------
    config_path:
        Path to runtime_config.json.  Defaults to the project-root copy.
    override_url:
        If provided, overrides the server_url from config (useful in tests).
    override_device_id:
        If provided, overrides the device_id from config.

    Notes
    -----
    ``self.enabled`` reflects the ``ip_upload.enabled`` config flag, but
    ``send_uplink()`` and ``poll_downlink()`` do **not** check it internally —
    the flag is an integration-layer concern enforced by ``ticktalk_main.py``.
    Direct callers (tests, CLI smoke-test) are responsible for checking
    ``tx.enabled`` themselves if they want to respect the flag.
    """

    _key_refused_logged = False
    _untrusted_logged = False

    @property
    def trusted(self) -> bool:
        """Whether this server's replies may carry commands and the time (trusted_server)."""
        return trusted_server(self.server_url)

    def _auth_headers(self) -> Dict[str, str]:
        """The API key header, only for a server it may go to: https, or a server
        Tailscale reports as a running peer (trusted_server). Checked per request, as
        Tailscale may only come up after the link does. Otherwise the key stays home
        and the server will refuse the request."""
        if not self.api_key:
            return {}
        if trusted_server(self.server_url):
            return {"Authorization": f"Bearer {self.api_key}"}
        if not self._key_refused_logged:
            logger.warning("Not sending the API key to %s: %s",
                           self.server_url, why_untrusted(self.server_url))
            self._key_refused_logged = True
        return {}

    def __init__(
        self,
        config_path: Optional[str] = None,
        override_url: Optional[str] = None,
        override_device_id: Optional[str] = None,
        queue_dir: Optional[str] = None,
    ) -> None:
        cfg = _load_ip_config(config_path)

        self.enabled: bool = cfg.get("enabled", False)
        # A server to send to: the IP fallback (tools/ip_fallback.py) uses it
        # even with enabled false, but never the localhost default
        self.configured: bool = bool(override_url or cfg.get("server_url"))
        self.server_url: str = (override_url or cfg.get("server_url", "http://localhost:8000")).rstrip("/")
        if self.configured and not trusted_server(self.server_url):
            logger.warning("server_url %s isn't trusted (yet): %s. Uploads go without the API "
                           "key, and commands and the server's time are ignored (#203)",
                           self.server_url, why_untrusted(self.server_url))
        self.api_key: str = cfg.get("api_key", "")
        self.device_id: str = override_device_id or cfg.get("device_id", "watercam-001")
        self.timeout_s: int = max(1, _coerce_int(cfg.get("timeout_s"), 15))
        self.retry_attempts: int = max(1, _coerce_int(cfg.get("retry_attempts"), 3))
        self.retry_backoff_s: float = _coerce_float(cfg.get("retry_backoff_s"), 2.0)
        self.fallback_to_lora: bool = cfg.get("fallback_to_lora", True)
        self.max_queue_depth: int = max(1, _coerce_int(cfg.get("max_queue_depth"), 400))
        self.max_queue_age_days: float = max(0.0, _coerce_float(cfg.get("max_queue_age_days"), 7.0))
        # Transport order LoRa -> WiFi -> cellular: skip the IP uplink while
        # the mDot is joined, and use the named NetworkManager connection only
        # when the server can't be reached without it.
        self.only_if_lora_unavailable: bool = cfg.get("only_if_lora_unavailable", True) is not False
        cell = cfg.get("cellular_connection", "Quectel")
        self.cellular_connection: str = cell if isinstance(cell, str) else ""
        self.cellular_connect_timeout_s: int = max(5, _coerce_int(cfg.get("cellular_connect_timeout_s"), 90))
        # How long to wait for a saved WiFi network that's in range but not yet
        # usable before falling back to cellular (0 = don't wait).
        self.wifi_grace_s: int = max(0, _coerce_int(cfg.get("wifi_grace_s"), 45))
        self._queue_dir: str = os.path.abspath(queue_dir or _DEFAULT_QUEUE_DIR)

        # Set by the caller while sending over cellular: each request attempt then
        # takes its turn on the power lock (tools/lock_utils.py upload_power_turn),
        # after any capture in progress, and lets go between attempts (#381)
        self.lock_posts: bool = False

        self._session = requests.Session()
        self._session.headers.update({"Content-Type": "application/json"})
        self._key_refused_logged = False
        self._untrusted_logged = False

    # ------------------------------------------------------------------ #
    # Public API                                                           #
    # ------------------------------------------------------------------ #

    def send_uplink(
        self,
        channels: List[Dict[str, str]],
        device_ts: Optional[int] = None,
        want_command: bool = False,
        ip_fallback: bool = False,
    ) -> Dict[str, Any]:
        """POST sensor field data to /ip/uplink.

        Parameters
        ----------
        channels:
            List of field entries, each with "code" and "payload_hex".
            Example:
                [
                    {"code": "02 01", "payload_hex": "00000064"},
                    {"code": "05 01", "payload_hex": "0B80"},
                ]
        device_ts:
            Optional UNIX epoch (seconds) timestamp from the device clock.
            When provided, the server uses it as the measurement timestamp
            instead of the server arrival time.
        want_command:
            Ask the server to put the pending commands in the reply
            (`reply_commands()`) instead of the node polling for them. Only
            for a send whose reply is acted on.
        ip_fallback:
            This is a LoRa unit's IP fallback upload (tools/ip_fallback.py): the
            server keeps sending its commands over LoRa rather than switching
            the device to IP transport. A server that predates it ignores it.

        Returns
        -------
        dict with keys:
            "success"    : bool
            "status_code": int or None
            "response"   : decoded JSON body or None
            "error"      : error message string or None
            "attempts"   : number of attempts made
        """
        if not channels:
            return _err_result("send_uplink called with empty channels list")

        payload: Dict[str, Any] = {
            "device_id": self.device_id,
            "channels": channels,
        }
        if device_ts is not None:
            payload["device_ts"] = device_ts
        if want_command and self.trusted:     # only ask when we'd apply them
            payload["want_command"] = True
        if ip_fallback:
            payload["ip_fallback"] = True
        # Acks that couldn't be posted to /ip/ack (tools/command_log.py)
        acks = _pending_acks() if self.trusted else []
        if acks:
            payload["acks"] = acks

        url = f"{self.server_url}/ip/uplink"
        result = self._post_with_retry(url, payload)
        if acks and result.get("success"):
            _clear_pending_acks(a["id"] for a in acks)
        try:    # how this wake's IP uploads went, beside its LoRa check (tools/lora_health.py)
            from tools import lora_health
            lora_health.note_ip(bool(result.get("success")))
        except Exception:
            pass
        return result

    def post_acks(self, acks: List[Dict[str, Any]]) -> bool:
        """POST /ip/ack; True if the server took them. Kept for the next uplink otherwise."""
        if not acks:
            return True
        ok = False
        if self.trusted:
            try:
                with self._power_turn("cellular ack POST"):
                    resp = self._session.post(f"{self.server_url}/ip/ack",
                                              json={"device_id": self.device_id, "acks": acks},
                                              timeout=self.timeout_s, headers=self._auth_headers())
                try:
                    body = resp.json()
                except ValueError:
                    body = None
                ok = 200 <= resp.status_code < 300 and isinstance(body, dict) and "acked" in body
                if not ok:
                    logger.warning("POST /ip/ack: HTTP %s, not the API's reply", resp.status_code)
            except requests.exceptions.RequestException as exc:
                logger.warning("POST /ip/ack failed: %s", exc)
        if not ok:
            try:
                from tools import command_log
            except ImportError:
                import command_log
            command_log.add_pending_acks(acks)
        return ok

    def poll_downlink(self) -> Dict[str, Any]:
        """GET /ip/downlink/{device_id}: the commands waiting for this node's ack.

        The server offers them until they are acked (`post_acks`), so polling
        twice is harmless; tools/command_log.py applies each frame once.

        Returns
        -------
        dict with keys:
            "success"    : bool
            "commands"   : list of {"id", "frame"} (empty: nothing pending)
            "status_code": int or None
            "error"      : error message string or None
        """
        if not self.trusted:
            # Commands from a server we don't trust are never applied
            return {"success": True, "commands": [], "status_code": None, "error": None,
                    "untrusted": True}
        url = f"{self.server_url}/ip/downlink/{self.device_id}"

        try:
            with self._power_turn("cellular command poll"):
                resp = self._session.get(url, timeout=self.timeout_s, headers=self._auth_headers())
        except requests.exceptions.ConnectionError as exc:
            return {"success": False, "commands": [], "status_code": None,
                    "error": f"Connection error: {exc}"}
        except requests.exceptions.Timeout:
            return {"success": False, "commands": [], "status_code": None,
                    "error": f"Request timed out after {self.timeout_s}s"}
        except requests.exceptions.RequestException as exc:
            return {"success": False, "commands": [], "status_code": None,
                    "error": str(exc)}

        if resp.status_code == 404:
            # Device not yet registered on the server: nothing pending
            return {"success": True, "commands": [], "status_code": resp.status_code, "error": None}

        if resp.status_code != 200:
            return {"success": False, "commands": [], "status_code": resp.status_code,
                    "error": f"HTTP {resp.status_code}: {resp.text[:200]}"}

        try:
            body = resp.json()
        except ValueError:
            return {"success": False, "commands": [], "status_code": resp.status_code,
                    "error": "Non-JSON response from server"}

        commands = body.get("commands") if isinstance(body, dict) else None
        return {"success": True, "commands": commands if isinstance(commands, list) else [],
                "status_code": resp.status_code, "error": None}

    def is_reachable(self, timeout_s: Optional[float] = None) -> bool:
        """Quick check — returns True if the server /health endpoint responds.

        Parameters
        ----------
        timeout_s:
            Override the instance timeout for this call only.  Pass a small
            value (e.g. 3) in CI/test contexts to fail fast when the server
            is not running.
        """
        t = timeout_s if timeout_s is not None else self.timeout_s
        try:
            resp = self._session.get(f"{self.server_url}/health", timeout=t)  # no key needed
            if resp.status_code != 200:
                return False
            body = resp.json()          # a captive portal's 200 page is not our server
            return isinstance(body, dict) and body.get("status") == "ok"
        except (requests.exceptions.RequestException, ValueError):
            return False

    def wait_reachable(self, deadline_s: float, probe_timeout_s: float = 5) -> bool:
        """Probe /health until it answers or ``deadline_s`` seconds have passed."""
        end = time.monotonic() + deadline_s
        while True:
            if self.is_reachable(timeout_s=probe_timeout_s):
                return True
            if time.monotonic() >= end:
                return False
            time.sleep(2)

    def wait_tailnet(self, deadline_s: float) -> bool:
        """Wait for Tailscale to be back online after a link change, without
        sending anything over the link.

        Used on cellular instead of ``wait_reachable``: probing /health every
        2 s while Tailscale finds a path costs cellular data, and the uplink
        POST, with its retries, is a check of its own. This asks the local
        daemon (``tailscale status``) whether this node and the server are
        online and the server is trusted. True straight away when the server
        isn't a tailnet name, leaving the decision to the POST.

        Waits at least TAILNET_WAIT_MIN_S whatever the caller asks: over a weak
        cellular link Tailscale may need a relay and longer than the 30 s the
        main loop passes. The wait ends as soon as the server is trusted, so a
        good link loses nothing.
        """
        from urllib.parse import urlparse
        host = (urlparse(self.server_url).hostname or "").lower()
        if not host.endswith(".ts.net"):
            return True
        end = time.monotonic() + max(deadline_s, TAILNET_WAIT_MIN_S)
        while True:
            online = tailscale_online(host)
            # Running is not enough: MagicDNS answers for the server's name a moment
            # later, and until then trusted_server() refuses the upload (on 011,
            # 2026-11-18, the name didn't resolve into the tailnet just after Running).
            # "Can't tell" (None: the status didn't read, or the server isn't listed
            # as a peer yet) isn't enough either: the POST would be refused the same way.
            # Both checks are local: nothing is sent over the new link.
            if online is not False and trusted_server(self.server_url):
                return True
            if time.monotonic() >= end:
                return False
            time.sleep(1 if online else 2)

    def server_only_down(self) -> bool:
        """True when WiFi is connected and Tailscale shows the server's peer online
        (``tailscale status``, nothing sent): the server isn't answering over a
        working path, so cellular wouldn't reach it either and would only cost
        data. False when that can't be told (not a tailnet name, peer unknown)."""
        from urllib.parse import urlparse
        host = (urlparse(self.server_url).hostname or "").lower()
        if not host.endswith(".ts.net") or not wifi_connected():
            return False
        return tailscale_online(host) is True

    def close(self) -> None:
        """Close the underlying requests.Session and release pooled connections."""
        self._session.close()

    # ------------------------------------------------------------------ #
    # Store-and-forward queue                                              #
    # ------------------------------------------------------------------ #

    @staticmethod
    def _remove_entry(path: str) -> None:
        """Delete a queue entry and the .bak that config_io.write_json leaves beside
        it (#355). Raises OSError only when the entry itself can't be removed."""
        try:
            os.unlink(path + ".bak")
        except OSError:
            pass
        os.unlink(path)

    def _queued_files(self) -> List[str]:
        """The queue's entries, oldest first; orphaned .tmp files, and .bak files whose
        entry is gone (left by releases before #355), are cleaned up on the way."""
        try:
            names = os.listdir(self._queue_dir)
        except FileNotFoundError:
            return []
        now = time.time()
        present = set(names)
        for f in names:
            if f.endswith(".bak") and f[:-len(".bak")] not in present:
                path = os.path.join(self._queue_dir, f)
                try:
                    if now - os.path.getmtime(path) > ORPHAN_TMP_AGE_S:
                        os.unlink(path)
                except OSError:
                    pass
            elif f.endswith(".tmp") or ".tmp." in f:
                path = os.path.join(self._queue_dir, f)
                try:
                    if now - os.path.getmtime(path) > ORPHAN_TMP_AGE_S:
                        os.unlink(path)
                except OSError:
                    pass
        return sorted(f for f in names if f.endswith(".json"))

    def backlog_oldest(self) -> Optional[float]:
        """When the oldest queued reading that hasn't aged out was queued
        (enqueued_at, epoch seconds), or None when there is none. A wake where
        LoRa is healthy uses it to decide whether the backlog is worth cellular
        data (tools/ip_backlog.py), and wifi_policy whether to keep WiFi on.
        Aged-out and unreadable entries are dropped on the way (counted as
        _drain_queue does), so they never keep the radio on."""
        cutoff = time.time() - self.max_queue_age_days * 86400
        oldest = None
        for fname in self._queued_files():
            path = os.path.join(self._queue_dir, fname)
            try:
                with open(path) as f:
                    at = float(json.load(f).get("enqueued_at", 0))
            except FileNotFoundError:
                continue
            except (OSError, ValueError, TypeError, AttributeError):
                self._drop_entry(path, "unreadable or malformed")
                continue
            if at < cutoff:
                self._drop_entry(path, "stale")
            elif oldest is None or at < oldest:
                oldest = at
        return oldest

    def _drop_older_bitmaps(self, device_ts: int) -> int:
        """Remove the bitmap field from queued readings taken at or before
        `device_ts`: a newer one is queued, and an older scene would only be
        sent over cellular to show the dashboard something out of date (as the
        LoRa queue does, tools/lora_store_forward.py). Returns how many lost it."""
        cleared = 0
        for fname in self._queued_files():
            path = os.path.join(self._queue_dir, fname)
            try:
                with open(path) as f:
                    record = json.load(f)
                channels = record["channels"]
                if (not any(isinstance(c, dict) and c.get("code") == BITMAP_CODE for c in channels)
                        or record.get("device_ts", 0) > device_ts):
                    continue
                record["channels"] = [c for c in channels
                                      if not (isinstance(c, dict) and c.get("code") == BITMAP_CODE)]
                config_io.write_json(path, record, mode=0o644)
                cleared += 1
            except (OSError, ValueError, KeyError, TypeError):
                continue
        return cleared

    def _enqueue(self, channels: List[Dict[str, str]], device_ts: int) -> bool:
        """Persist a failed uplink to the pending queue for retry next cycle.

        Writes an atomic, fsynced JSON file to ``self._queue_dir``.  If the queue
        is already at ``max_queue_depth``, the oldest entry is dropped to make
        room.  Only the newest bitmap stays queued: queuing one removes the
        bitmap field from older entries.  Returns True on success, False on
        I/O error.
        """
        return self._write_entry(channels, device_ts, trim=True) is not None

    def _enqueue_live(self, channels: List[Dict[str, str]], device_ts: int) -> Optional[str]:
        """Queue the live reading before sending it, so it survives an error or a
        power cut mid-send (#311). Older entries are left alone until the send
        fails (keep_queued); a successful send deletes the file (unqueue).
        Returns the entry's path, or None on I/O error."""
        return self._write_entry(channels, device_ts, trim=False)

    def keep_queued(self, path: Optional[str], channels: List[Dict[str, str]], device_ts: int) -> bool:
        """The live send failed: leave its entry queued (applying the queue's depth
        and newest-bitmap rules as _enqueue does), or queue it now if
        _enqueue_live couldn't write it or another upload drained it meanwhile."""
        if not path or not os.path.exists(path):
            return self._enqueue(channels, device_ts)
        try:
            if any(isinstance(c, dict) and c.get("code") == BITMAP_CODE for c in channels):
                self._drop_older_bitmaps(device_ts - 1)
            self._trim_to_depth(keep=os.path.basename(path), room_for_new=False)
        except OSError as exc:
            logger.warning("Queue clean-up after a failed send: %s", exc)
        return True

    def unqueue(self, path: Optional[str]) -> None:
        """The live send succeeded: remove its pre-send entry."""
        if path:
            try:
                self._remove_entry(path)
            except OSError:
                pass

    def _trim_to_depth(self, keep: Optional[str] = None, room_for_new: bool = True) -> List[str]:
        """Drop the oldest entries (never `keep`) until the queue is under
        max_queue_depth, with room for one more when room_for_new. Returns what's left."""
        existing = self._queued_files()
        limit = self.max_queue_depth - (1 if room_for_new else 0)
        while len(existing) > limit:
            victim = next((f for f in existing if f != keep), None)
            if victim is None:
                break
            existing.remove(victim)
            try:
                self._remove_entry(os.path.join(self._queue_dir, victim))
                drop_counter.record("ip", path=drop_counter.path_for(self._queue_dir))
            except OSError:
                pass
        return existing

    def _write_entry(self, channels: List[Dict[str, str]], device_ts: int, trim: bool) -> Optional[str]:
        try:
            os.makedirs(self._queue_dir, exist_ok=True)
            if trim:
                if any(isinstance(c, dict) and c.get("code") == BITMAP_CODE for c in channels):
                    self._drop_older_bitmaps(device_ts)
                existing = self._trim_to_depth()
            else:
                existing = self._queued_files()
            record = {
                "channels": channels,
                "device_ts": device_ts,
                "enqueued_at": time.time(),
            }
            fname = f"{device_ts}_{len(existing):06d}.json"
            while os.path.exists(os.path.join(self._queue_dir, fname)):
                fname = f"{device_ts}_{int(time.time() * 1000) % 1000000:06d}.json"
            path = os.path.join(self._queue_dir, fname)
            config_io.write_json(path, record, mode=0o644)
            logger.info("Queued uplink to %s (%d channels)", fname, len(channels))
            return path
        except OSError as exc:
            logger.warning("Failed to enqueue uplink: %s", exc)
            return None

    def _drop_entry(self, path: str, why: str) -> None:
        logger.warning("Dropping queue entry %s: %s", os.path.basename(path), why)
        try:
            self._remove_entry(path)
            drop_counter.record("ip", path=drop_counter.path_for(self._queue_dir))
        except OSError:
            pass

    def _drain_queue(self, metered: bool = False, skip: Optional[str] = None,
                     stop_at: Optional[float] = None) -> Dict[str, Any]:
        """Send queued entries oldest-first; stop on first send failure.

        ``stop_at`` (a time.monotonic() value, see drain_deadline) stops the
        drain before the next entry once it has passed, so the end of the wake
        is left for the command poll, the cellular teardown and the shutdown;
        what is left waits for the next wake.

        ``metered`` (on cellular) caps the wake at CELLULAR_DRAIN_MAX_ENTRIES
        entries or CELLULAR_DRAIN_MAX_BYTES bytes, whichever comes first; the rest
        waits for the next wake. An entry the server refuses as wrong (a 4xx other
        than 401/403/429) or that can't be read is dropped, not left to block the
        queue.

        Returns a dict with keys:
            "drained"    : int            — number of entries successfully sent
            "failed"     : bool           — True if a send failed mid-drain
            "failed_file": Optional[str]  — filename of the entry that failed
            "drained_ts" : List[int]      — device_ts of each entry sent
            "limited"    : bool           — stopped at the metered cap
            "out_of_time": bool           — stopped at stop_at
        """
        result: Dict[str, Any] = {"drained": 0, "failed": False, "failed_file": None,
                                  "drained_ts": [], "limited": False, "out_of_time": False}
        cutoff = time.time() - self.max_queue_age_days * 86400
        sent_bytes = 0

        skip_name = os.path.basename(skip) if skip else None
        for fname in self._queued_files():
            if fname == skip_name:
                continue    # the live reading, queued before its own send (#311)
            path = os.path.join(self._queue_dir, fname)
            if stop_at is not None and time.monotonic() >= stop_at:
                result["out_of_time"] = True
                break
            if metered and (result["drained"] >= CELLULAR_DRAIN_MAX_ENTRIES
                            or sent_bytes >= CELLULAR_DRAIN_MAX_BYTES):
                result["limited"] = True
                break
            try:
                size = os.path.getsize(path)
                with open(path) as f:
                    record = json.load(f)
                channels = record["channels"]
                if not channels or not isinstance(channels, list):
                    raise ValueError("no channels")
            except FileNotFoundError:
                continue
            except (OSError, ValueError, KeyError, TypeError):
                self._drop_entry(path, "unreadable or malformed")
                continue

            if record.get("enqueued_at", 0) < cutoff:
                self._drop_entry(path, "stale")
                continue
            if metered and result["drained"] and sent_bytes + size > CELLULAR_DRAIN_MAX_BYTES:
                result["limited"] = True
                break

            send_result = self.send_uplink(channels, device_ts=record.get("device_ts"))
            if send_result["success"]:
                try:
                    self._remove_entry(path)
                except OSError:
                    pass
                result["drained"] += 1
                sent_bytes += size
                if record.get("device_ts") is not None:
                    result["drained_ts"].append(record["device_ts"])
                continue
            status = send_result.get("status_code")
            if isinstance(status, int) and 400 <= status < 500 and status not in _RETRY_STATUSES:
                # The server won't take this entry whatever we do: don't let it block the rest
                self._drop_entry(path, f"rejected by the server (HTTP {status})")
                continue
            logger.warning("Drain failed on %s: %s", fname, send_result.get("error"))
            result["failed"] = True
            result["failed_file"] = fname
            break

        return result

    # ------------------------------------------------------------------ #
    # Internal helpers                                                     #
    # ------------------------------------------------------------------ #

    def _power_turn(self, what: str):
        """The power lock for one request attempt over cellular (lock_posts);
        nothing over WiFi."""
        if not getattr(self, "lock_posts", False):
            return contextlib.nullcontext()
        from tools.lock_utils import upload_power_turn
        return upload_power_turn(what)

    def _post_with_retry(
        self, url: str, payload: Dict[str, Any]
    ) -> Dict[str, Any]:
        """POST payload to url with exponential backoff retry.

        Sleep before retry N is ``retry_backoff_s * 2^(N-1)`` seconds, so for
        the default ``retry_backoff_s=2`` and ``retry_attempts=3``:
        attempt 1 → immediate, attempt 2 → 2 s, attempt 3 → 4 s.
        """
        last_error: str = "unknown error"
        last_status: Optional[int] = None

        if not self.trusted:
            # Plain http to an address that isn't the tailnet: whoever answers could
            # read the reading (with its position) and, by answering 2xx, make the
            # node drop it from its queue. Keep it queued until the server is trusted.
            if not self._untrusted_logged:
                logger.warning("Not uploading to %s: %s; readings stay queued",
                               self.server_url, why_untrusted(self.server_url))
                self._untrusted_logged = True
            return {"success": False, "status_code": None, "response": None, "untrusted": True,
                    "error": f"untrusted server ({why_untrusted(self.server_url)})", "attempts": 0}

        for attempt in range(1, self.retry_attempts + 1):
            try:
                with self._power_turn("cellular upload POST"):
                    sent_at = time.monotonic()
                    resp = self._session.post(
                        url, json=payload, timeout=self.timeout_s, headers=self._auth_headers()
                    )
                    rtt_s = time.monotonic() - sent_at
                received_at = time.time()          # before parsing: correct_clock's offset is from here
                received_mono = time.monotonic()
                last_status = resp.status_code

                if resp.status_code in (200, 201):
                    try:
                        body = resp.json()
                    except ValueError:
                        body = None
                    if not _is_api_reply(body, self.device_id):
                        # A captive portal or another server answering 200 with its own
                        # page: not delivered, so the reading stays queued
                        logger.warning("IP uplink: HTTP %s but not the API's reply (%s); not delivered",
                                       resp.status_code, resp.text[:80].replace("\n", " "))
                        return _err_result("reply is not the API's (captive portal?)",
                                           status_code=resp.status_code, attempts=attempt)
                    logger.info(
                        "IP uplink OK (attempt %d/%d): %s",
                        attempt, self.retry_attempts, resp.status_code,
                    )
                    return {
                        "success": True,
                        "status_code": resp.status_code,
                        "response": body,
                        "server_date": resp.headers.get("Date") if self.trusted else None,
                        "server_time": resp.headers.get("X-Server-Time") if self.trusted else None,
                        "received_at": received_at,
                        "received_mono": received_mono,
                        "rtt_s": rtt_s,
                        "error": None,
                        "attempts": attempt,
                    }

                # Server-side error — don't retry 4xx (client mistake)
                if 400 <= resp.status_code < 500:
                    logger.error(
                        "IP uplink rejected by server (HTTP %d): %s",
                        resp.status_code, resp.text[:300],
                    )
                    return _err_result(
                        f"HTTP {resp.status_code}: {resp.text[:200]}",
                        status_code=resp.status_code,
                        attempts=attempt,
                    )

                # 5xx — retry
                last_error = f"HTTP {resp.status_code}: {resp.text[:200]}"
                logger.warning(
                    "IP uplink attempt %d/%d failed with %d, retrying...",
                    attempt, self.retry_attempts, resp.status_code,
                )

            except requests.exceptions.ConnectionError as exc:
                last_error = f"Connection error: {exc}"
                logger.warning(
                    "IP uplink attempt %d/%d connection error: %s",
                    attempt, self.retry_attempts, exc,
                )
            except requests.exceptions.Timeout:
                last_error = f"Timeout after {self.timeout_s}s"
                logger.warning(
                    "IP uplink attempt %d/%d timed out", attempt, self.retry_attempts
                )
            except requests.exceptions.RequestException as exc:
                last_error = str(exc)
                logger.warning(
                    "IP uplink attempt %d/%d request error: %s",
                    attempt, self.retry_attempts, exc,
                )

            if attempt < self.retry_attempts:
                sleep_s = self.retry_backoff_s * (2 ** (attempt - 1))
                logger.debug("Waiting %.1fs before retry %d", sleep_s, attempt + 1)
                time.sleep(sleep_s)

        logger.error(
            "IP uplink failed after %d attempts. Last error: %s",
            self.retry_attempts, last_error,
        )
        return _err_result(
            last_error,
            status_code=last_status,
            attempts=self.retry_attempts,
        )


# ------------------------------------------------------------------ #
# Module-level convenience functions                                   #
# ------------------------------------------------------------------ #

def send_uplink(
    channels: List[Dict[str, str]],
    device_ts: Optional[int] = None,
    config_path: Optional[str] = None,
) -> Dict[str, Any]:
    """Module-level wrapper: create a transmitter, send one uplink, then close."""
    tx = IPTransmitter(config_path=config_path)
    try:
        return tx.send_uplink(channels, device_ts=device_ts)
    finally:
        tx.close()


def poll_downlink(config_path: Optional[str] = None) -> Dict[str, Any]:
    """Module-level wrapper: create a transmitter, poll for the pending commands, then close."""
    tx = IPTransmitter(config_path=config_path)
    try:
        return tx.poll_downlink()
    finally:
        tx.close()


def _is_api_reply(body: Any, device_id: str) -> bool:
    """True for the API's /ip/uplink reply about this device (app/models.IPUplinkResponse)."""
    return isinstance(body, dict) and body.get("device_id") == device_id and "decoded" in body


def post_acks(acks: List[Dict[str, Any]], config_path: Optional[str] = None) -> bool:
    """Module-level wrapper for IPTransmitter.post_acks."""
    tx = IPTransmitter(config_path=config_path)
    try:
        return tx.post_acks(acks)
    finally:
        tx.close()


def _pending_acks() -> List[Dict[str, Any]]:
    try:
        from tools import command_log
    except ImportError:
        import command_log
    return command_log.pending_acks()


def _clear_pending_acks(ids) -> None:
    try:
        from tools import command_log
    except ImportError:
        import command_log
    command_log.clear_pending_acks(ids)


# Downlink command codes and their value widths, as the server encodes them
# (API app/encoders.py). A command frame is [seq][code: 2 bytes][value]...,
# with no length byte; the same frames arrive over IP and LoRa, so this is the
# one table for both (tools/command_log.py: seq, acks).
DOWNLINK_CODE_LENGTHS: Dict[str, int] = {
    "10 90": 1,    # area threshold %
    "11 91": 2,    # stage threshold, cm (u16)
    "15 95": 7,    # wake schedule: start HH MM, end HH MM, interval u16 min, awake u8 min (tools/schedule_control.py)
    "13 93": 1,    # emergency capture interval, minutes (1-240)
    "14 94": 1,    # flood code interval, minutes (1-240)
    "16 96": 1,    # audio_recording_enabled
    "17 97": 1,    # IP upload in each of the next NN wakes, 00 cancels (tools/ip_fallback.py)
    "18 98": 1,    # remote debug session: NN x 10 min, 0 = end (docs/REMOTE_DEBUG_SESSION.md)
    "18 99": 1,    # the same session over WiFi only, never cellular
    "18 9A": 1,    # the same session over WiFi if a known network answers, else cellular
    "1C 9C": 1,    # cellular data cap: SIM total in 500 MB blocks, cap = 90% of it, raise-only (tools/cellular_health.py)
    "1A 9A": 2,    # session action: id u8 (1-255), action u8 (1 status check); remote debug sessions only
    "21 91": 1,    # emergency on for HH hours (00 = emergency_max_hours)
    "50 01": 0,    # status request: the ack is the node's status reply
    "19 99": 0,    # take a live GPS fix at the next wake (tools/gps_window.py)
    "19 9A": 0,    # accept the current orientation as the reference (tools/pose_monitor.py)
    "99 99": 0,    # emergency off: the same 0x99 0x99 as over LoRa
}

# The mDot's own downlinks, as (leading bytes, exact payload length). The mDot keeps a
# LoRa payload that matches one of these and forwards everything else to the Pi
# (mDot-AT-firmware CommandTerminal/CmdClassCPacketProcessor.cpp):
#   21        exactly one byte '!': power a sleeping Pi on (EmergencyPacket.h)
#   1B 9B HH  exactly three bytes: the Pi watchdog, HH hours (PiWatchdog.h)
# No code above may be 1B 9B (a hand-typed frame missing its seq would then mean
# both), and no [seq][code][value] frame may match one of these payloads
# (tests/test_command_acks.py). API app/downlink_codes.py has the same two frames.
MDOT_OWN_DOWNLINKS: Tuple[Tuple[str, int], ...] = (
    ("21", 1),
    ("1B 9B", 3),
)

#: Accepted values of the interval commands, minutes
EMERGENCY_MINUTES = (1, 240)
FLOOD_CODE_MINUTES = (1, 240)


def parse_downlink_frame(data: bytes) -> List[Dict[str, str]] | None:
    """Split a raw server frame into parts for apply_downlink_command().

    Returns None unless the whole frame is a sequence of known two-byte codes,
    each followed by exactly its value width, so other payload formats are left
    to their own parsers.
    """
    parts: List[Dict[str, str]] = []
    i = 0
    while i < len(data):
        if i + 2 > len(data):
            return None
        code = f"{data[i]:02X} {data[i + 1]:02X}"   # upper case, as the tables (18 9A)
        width = DOWNLINK_CODE_LENGTHS.get(code)
        if width is None:
            return None
        value = data[i + 2:i + 2 + width]
        if len(value) != width:
            return None
        parts.append({"code": code, "payload_hex": value.hex()})
        i += 2 + width
    return parts or None


def _end_emergency_backstop() -> None:
    """Replace the emergency backstop's alarms (tools/wittypi_control.py); never raises."""
    try:
        try:
            from tools.wittypi_control import end_emergency_backstop
        except ImportError:
            from wittypi_control import end_emergency_backstop
        logger.info("Emergency backstop: %s", end_emergency_backstop())
    except Exception as exc:   # noqa: BLE001
        logger.warning("Emergency backstop not replaced: %s", exc)


def parse_command_frame(frame: bytes) -> Optional[Tuple[int, Optional[List[Dict[str, str]]]]]:
    """(seq, parts) of a server command frame; parts None if the rest isn't a valid frame.

    None for an empty frame.
    """
    if not frame:
        return None
    return frame[0], parse_downlink_frame(bytes(frame[1:]))


def apply_command_frame(frame: bytes, apply_parts: Callable[[List[Dict[str, str]]], Dict[str, Any]]) -> Dict[str, Any]:
    """Apply one server command frame once, through apply_parts; what to ack.

    A frame applied before (tools/command_log.py) isn't applied again: the
    server resends until it has the ack, so it gets the same result again.
    apply_parts(parts) returns apply_downlink_command()'s dict.
    Returns {"seq", "result" (0 applied, 1 partly, 2 rejected, None: don't ack),
    "duplicate", "applied", "skipped", "retry"}.

    A frame that could not be applied now (a write failed with a lock timeout
    or an OSError, even one the writer only logged, or a part raised) is
    neither recorded nor acked (result None, retry True): the server keeps it
    pending and resends it, and the resend applies the whole frame again. Its
    parts that did apply are applied twice; the frames with more than one part
    are the dashboard's parameter settings, which a second time changes nothing.
    """
    try:
        from tools import command_log
    except ImportError:
        import command_log
    frame = bytes(frame)
    prior = command_log.seen(frame)
    if prior is not None:
        print(f"📥 Command seq {frame[0]} already applied (result {prior}): acking again")
        return {"seq": frame[0], "result": prior, "duplicate": True, "applied": [], "skipped": [], "retry": False}
    parsed = parse_command_frame(frame)
    if parsed is None:
        return {"seq": 0, "result": command_log.REJECTED, "duplicate": False, "applied": [],
                "skipped": ["<empty>"], "retry": False}
    seq, parts = parsed
    if not parts:
        print(f"⚠️ Command seq {seq}: not a valid frame ({frame.hex()}); rejected")
        result = {"applied": [], "skipped": ["<frame>"]}
    else:
        with config_io.watch_not_saved() as not_saved:
            try:
                result = apply_parts(parts)
            except Exception as e:      # noqa: BLE001 - one command must not stop the others' acks
                not_saved.append(e)
                result = {"applied": [], "skipped": []}
        if not_saved:
            why = "; ".join(f"{type(e).__name__}: {e}" for e in not_saved[:3])
            print(f"⚠️ Command seq {seq}: could not be applied now ({why}); not acked, so the "
                  "server's resend applies it again")
            return {"seq": seq, "result": None, "duplicate": False, "applied": result["applied"],
                    "skipped": result["skipped"], "retry": True}
    code = command_log.APPLIED if not result["skipped"] else (
        command_log.PARTLY if result["applied"] else command_log.REJECTED)
    command_log.record(frame, code)
    return {"seq": seq, "result": code, "duplicate": False,
            "applied": result["applied"], "skipped": result["skipped"], "retry": False}


def apply_downlink_command(
    cmd: Dict[str, Any],
    set_param_fn: Callable[[str, Any], None] | None = None,
) -> Dict[str, Any]:
    """Decode a downlink command dict and apply each recognized parameter change.

    This is the standalone-tools counterpart to the TickTalkPython
    ``ip_downlink_poll_and_apply`` action in ``ticktalk_main.py``.  It contains
    no TickTalkPython dependencies and can be called from tests, CLI scripts, or
    any future integration layer.

    Parameters
    ----------
    cmd:
        The frame's blocks as ``{"parts": [...]}`` (see ``parse_command_frame``).  Must have a ``"parts"``
        field — a list of ``{"code": str, "payload_hex": str}`` dicts.
    set_param_fn:
        ``Callable[[str, Any], None]`` used to persist each change.  Defaults
        to ``tools.lora_runtime_integration.set_parameter``.  Pass a custom
        function in tests to avoid touching the real runtime config.

    Returns
    -------
    dict with keys:
        "applied" : list[str] — "param=value" strings for each change applied
        "skipped" : list[str] — string identifiers for skipped parts: the
            command code when available, otherwise a stringified malformed part
            or invalid code value
    """
    if set_param_fn is None:
        try:
            from tools.lora_runtime_integration import set_parameter as set_param_fn
        except ImportError as exc:
            raise RuntimeError(
                "apply_downlink_command: set_param_fn not provided and "
                "tools.lora_runtime_integration is unavailable. "
                "Pass set_param_fn explicitly when calling outside TickTalkPython."
            ) from exc

    _expected_len = DOWNLINK_CODE_LENGTHS

    parts_raw = cmd.get("parts")
    if parts_raw is None:
        parts: list = []
    elif isinstance(parts_raw, list):
        parts = parts_raw
    else:
        logger.warning(
            "apply_downlink_command: malformed parts field "
            "(expected list, got %s) — treating as empty",
            type(parts_raw).__name__,
        )
        parts = []

    applied: List[str] = []
    skipped: List[str] = []

    for part in parts:
        if not isinstance(part, dict):
            logger.warning(
                "apply_downlink_command: malformed part (expected dict, got %s) — skipping",
                type(part).__name__,
            )
            skipped.append("<malformed_part>")
            continue

        code_raw = part.get("code", "")
        payload_hex = part.get("payload_hex", "")
        if not isinstance(code_raw, str) or not isinstance(payload_hex, str):
            logger.warning(
                "apply_downlink_command: non-string code or payload_hex in part %s — skipping",
                part,
            )
            skipped.append(str(code_raw))
            continue
        code = code_raw.strip().upper()   # codes with hex letters (18 9A) match either case
        if not code:
            logger.warning(
                "apply_downlink_command: missing or empty code in part %s — skipping", part
            )
            skipped.append("<missing_code>")
            continue

        try:
            payload_bytes = bytes.fromhex(payload_hex)
        except (TypeError, ValueError):
            logger.warning(
                "apply_downlink_command: bad payload_hex in part %s — skipping", part
            )
            skipped.append(code)
            continue

        if code in _expected_len and len(payload_bytes) != _expected_len[code]:
            logger.warning(
                "apply_downlink_command: wrong payload length for %s "
                "(expected %d, got %d) — skipping",
                code, _expected_len[code], len(payload_bytes),
            )
            skipped.append(code)
            continue

        if code == "10 90":  # area_threshold_pct — direct u8 value
            val = int.from_bytes(payload_bytes, "big")
            if set_param_fn("area_threshold", val) is not False:
                logger.info("Applied: area_threshold = %d%%", val)
                applied.append(f"area_threshold={val}%")
            else:
                logger.warning("apply_downlink_command: area_threshold %d rejected", val)
                skipped.append(code)

        elif code == "11 91":  # stage_threshold_cm — u16 big-endian
            val_cm = int.from_bytes(payload_bytes, "big")
            if set_param_fn("stage_threshold", val_cm) is not False:
                logger.info("Applied: stage_threshold = %dcm", val_cm)
                applied.append(f"stage_threshold={val_cm}cm")
            else:
                logger.warning("apply_downlink_command: stage_threshold %d rejected", val_cm)
                skipped.append(code)

        elif code == "15 95":  # wake schedule: writes schedule.wpi and arms the next wake
            try:
                from tools import schedule_control
            except ImportError:
                import schedule_control
            try:
                ok, msg = schedule_control.apply(schedule_control.from_bytes(payload_bytes),
                                                 set_param=set_param_fn)
            except ValueError as e:
                ok, msg = False, f"schedule rejected: {e}"
            logger.info("%s", msg)
            (applied if ok else skipped).append(f"schedule={payload_bytes.hex()}" if ok else code)

        elif code in ("13 93", "14 94"):  # intervals, plain minutes
            name, (lo, hi) = {"13 93": ("emergency_frequency", EMERGENCY_MINUTES),
                              "14 94": ("neighborhood_emergency_frequency", FLOOD_CODE_MINUTES)}[code]
            mins = int.from_bytes(payload_bytes, "big")
            if lo <= mins <= hi and set_param_fn(name, mins) is not False:
                logger.info("Applied: %s = %dmin", name, mins)
                applied.append(f"{name}={mins}min")
            else:
                logger.warning("apply_downlink_command: %s %d min out of range (%d-%d)", name, mins, lo, hi)
                skipped.append(code)

        elif code == "16 96":  # audio_recording_enabled — direct u8 bool (0/1)
            val = bool(int.from_bytes(payload_bytes, "big"))
            set_param_fn("audio_recording_enabled", val)
            logger.info("Applied: audio_recording_enabled = %s", val)
            applied.append(f"audio_recording_enabled={val}")

        elif code == "17 97":  # IP upload for the next NN wakes, even with ip_upload off
            try:
                from tools import ip_fallback
            except ImportError:
                import ip_fallback
            done = ip_fallback.request(payload_bytes[0], "downlink")
            logger.info("Applied: IP upload request %d: %s", payload_bytes[0], done)
            applied.append(f"ip_upload_wakes={payload_bytes[0]}")

        elif code in ("18 98", "18 99", "18 9A"):  # remote access: cellular, WiFi only, WiFi then cellular
            # Run by remote-debug.timer, not here: starting a session stops
            # ticktalk, which is the process running this.
            try:
                from tools import remote_debug
            except ImportError:
                import remote_debug
            minutes = remote_debug.minutes_from_code(f"{payload_bytes[0]:02x}")
            connection = remote_debug.CODE_CONNECTION[code]
            remote_debug.request(minutes, "ip", connection=connection)
            logger.info("Queued: remote session (%s) %s", connection, f"{minutes} min" if minutes else "end")
            applied.append(f"remote_debug={minutes}" + ("" if connection == "cellular" else f":{connection}"))

        elif code == "1A 9A":  # session action: spooled for remote-debug.service, which answers over LoRa
            try:
                from tools import remote_debug
            except ImportError:
                import remote_debug
            action_id, action = payload_bytes[0], payload_bytes[1]
            if action_id == 0:
                logger.warning("Session action with id 0 ignored")
                skipped.append(code)
            else:
                remote_debug.request_action(action_id, action, "frame")
                logger.info("Queued: session action %d (action %d)", action_id, action)
                applied.append(f"session_action={action_id}:{action}")

        elif code == "21 91":  # emergency mode on for HH hours
            hours = payload_bytes[0]
            if hours:
                set_param_fn("emergency_max_hours", min(hours, 168))
            set_param_fn("emergency_mode", True)
            set_param_fn("emergency_since", time.time())   # the duration starts now
            logger.info("Applied: emergency_mode = True for %s h", hours or "default")
            applied.append(f"emergency_mode=True({hours or 'default'}h)")

        elif code == "50 01":  # status request: answered by the ack (its status reply)
            applied.append("status_request")

        elif code == "19 99":  # a live GPS fix at the next wake
            try:
                from tools import gps_window
            except ImportError:
                import gps_window
            gps_window.request()
            applied.append("gps_fix_requested")

        elif code == "1C 9C":  # cellular data cap, after a SIM top-off: SIM total in 500 MB blocks
            try:
                from tools import cellular_health
            except ImportError:
                import cellular_health
            ok, msg = cellular_health.raise_data_cap(payload_bytes[0])
            logger.info("%s", msg)
            if ok:
                applied.append(f"cellular_data_cap_mb={cellular_health.cap_mb_for(payload_bytes[0])}")
            else:
                skipped.append(code)

        elif code == "19 9A":  # orientation reference reset, after re-georeferencing
            try:
                from tools import pose_monitor
            except ImportError:
                import pose_monitor
            pose_monitor.reset()
            applied.append("pose_reference_reset")

        elif code == "99 99":  # emergency mode off
            set_param_fn("emergency_mode", False)
            logger.info("Applied: emergency_mode = False")
            applied.append("emergency_mode=False")
            _end_emergency_backstop()

        else:
            logger.warning("apply_downlink_command: unrecognized code '%s' — ignoring", code)
            skipped.append(code)

    return {
        "applied": applied,
        "skipped": skipped,
    }


def reply_commands(uplink_result: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The commands an /ip/uplink reply carried, as a poll_downlink()-style result.

    None when the reply has no `commands` key (the uplink didn't ask, or failed),
    so the caller polls instead.
    """
    body = uplink_result.get("response") if uplink_result.get("success") else None
    if not isinstance(body, dict) or not isinstance(body.get("commands"), list):
        return None
    return {"success": True, "commands": body["commands"]}


def handle_downlink_reply(
    poll_result: Dict[str, Any],
    set_param_fn: Callable[[str, Any], None] | None = None,
    label: str = "IP downlink",
    ack_fn: Callable[[List[Dict[str, Any]]], bool] | None = None,
) -> Dict[str, Any]:
    """Apply the commands in a poll_downlink() reply, ack them, and print what happened.

    Shared by the wake-start poll and the reply to each IP uplink in
    ``ticktalk_main.py``. Each frame is applied once (tools/command_log.py) and
    acked every time it is offered, so the server stops offering it. Acks go to
    ack_fn (default: POST /ip/ack, kept for the next uplink if that fails).
    """
    if not poll_result.get("success"):
        print(f"⚠️ {label} poll failed: {poll_result.get('error')}")
        return {"status": "poll_failed", "error": poll_result.get("error")}

    commands = [c for c in poll_result.get("commands") or [] if isinstance(c, dict)]
    if not commands:
        print(f"📬 {label}: no pending commands")
        return {"status": "no_command"}

    acks: List[Dict[str, Any]] = []
    applied_all: List[str] = []
    for cmd in commands:
        try:
            cid = int(cmd["id"])
            frame = bytes.fromhex(str(cmd["frame"]))
        except (KeyError, TypeError, ValueError):
            print(f"⚠️ {label}: malformed command {cmd!r}: ignored")
            continue
        r = apply_command_frame(frame, lambda parts: apply_downlink_command({"parts": parts},
                                                                            set_param_fn=set_param_fn))
        if r["retry"]:
            print(f"📬 {label}: command {cid} (seq {r['seq']}): not applied now; not acked, so it is offered again")
            continue
        acks.append({"id": cid, "result": r["result"]})
        applied_all.extend(r["applied"])
        what = "already applied" if r["duplicate"] else (", ".join(r["applied"]) or "nothing applied")
        print(f"📬 {label}: command {cid} (seq {r['seq']}): {what}"
              + (f"; skipped {', '.join(r['skipped'])}" if r["skipped"] else ""))

    if acks:
        (ack_fn or post_acks)(acks)
    return {
        "status": "applied" if applied_all else "no_match",
        "acks": acks,
        "applied_params": applied_all,
    }


# ------------------------------------------------------------------ #
# Internal util                                                        #
# ------------------------------------------------------------------ #

def cellular_status(connection: str) -> Dict[str, bool]:
    """Whether the NetworkManager connection exists, is active, and autoconnects.

    Only a connection with autoconnect off is managed on demand; one that
    autoconnects is meant to stay up and is left alone.
    """
    status = {"exists": False, "active": False, "autoconnect": False}
    try:
        r = subprocess.run(
            ["nmcli", "-g", "connection.autoconnect,GENERAL.STATE", "connection", "show", connection],
            capture_output=True, text=True, timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.warning("nmcli connection show %s failed: %s", connection, exc)
        return status
    if r.returncode != 0:
        return status
    lines = r.stdout.splitlines()
    status["exists"] = True
    status["autoconnect"] = bool(lines) and lines[0].strip() == "yes"
    status["active"] = len(lines) > 1 and lines[1].strip() == "activated"
    return status


def wifi_connected() -> bool:
    """True if a WiFi device is connected (NetworkManager prefers its route)."""
    try:
        r = subprocess.run(["nmcli", "-t", "-f", "TYPE,STATE", "device"],
                           capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return any(line == "wifi:connected" for line in r.stdout.splitlines())


def _nm_unescape(value: str) -> str:
    """Undo nmcli's terse-mode escaping of ':' and '\\'."""
    return value.replace("\\:", ":").replace("\\\\", "\\")


def wifi_in_range() -> bool:
    """True if a saved WiFi network shows up in NetworkManager's last scan.

    Reads the cached scan (no rescan), so it is quick and doesn't touch the radio.
    Out of range of every saved network, or with none saved, it is False, so a
    cellular-only unit never waits for WiFi.
    """
    def nm(*args):
        return subprocess.run(["nmcli", *args], capture_output=True, text=True, timeout=10).stdout
    try:
        ssids = set()
        for line in nm("-t", "-f", "UUID,TYPE", "connection", "show").splitlines():
            uuid, _, kind = line.partition(":")
            if kind == "802-11-wireless":
                ssid = _nm_unescape(nm("-g", "802-11-wireless.ssid", "connection", "show", uuid).strip())
                if ssid:
                    ssids.add(ssid)
        if not ssids:
            return False
        seen = {_nm_unescape(x) for x in nm("-t", "-f", "SSID", "device", "wifi", "list", "--rescan", "no").splitlines()}
    except (OSError, subprocess.TimeoutExpired):
        return False
    return bool(ssids & seen)


def tailscale_online(host: str) -> Optional[bool]:
    """Whether the local Tailscale daemon is online and sees ``host`` online.

    Reads ``tailscale status --json``, which sends nothing over the network.
    False while the daemon isn't running yet (NoState, Starting, ...): it then
    lists no peers, and a node that booted without a network stays that way
    until a link comes up, so this must not read as "can't tell". None if the
    status can't be read or ``host`` isn't a peer of a running daemon.
    """
    status = _tailscale_status(max_age_s=0)     # polled while waiting: always fresh
    if status is None:
        return None
    state = status.get("BackendState")
    if state is not None and state != "Running":
        return False
    for peer in (status.get("Peer") or {}).values():
        if (peer.get("DNSName") or "").rstrip(".").lower() == host:
            return bool((status.get("Self") or {}).get("Online")) and bool(peer.get("Online"))
    return None


SET_CLOCK = "/usr/local/sbin/watercam-set-clock"
#: With X-Server-Time, a correction lands within the round trip's asymmetry
#: (about 0.1-0.3 s over cellular), so 2 s leaves room; with the Date header alone
#: the estimate itself is within about a second (docs/TIME_SYNC.md)
CLOCK_TOLERANCE_S = 2
# Time allowed for the reply's way back: half the round trip, but no more than
# this. The server stamps its time as the reply leaves, so most of a slow round
# trip comes before the stamp (setting up a fresh cellular link, sending an
# upload's body, the server's own work). Over cellular, through Tailscale, the
# way back measured 0.15-0.21 s while round trips ran up to 5.7 s
# (docs/TIME_SYNC.md).
RETURN_LEG_MAX_S = 0.25
# A larger correction is only applied when the RTC is known to be bad
# (rtc_early_clock.py leaves RTC_UNTRUSTED) or the clock is before 2026: a
# server time a day or more off is more likely wrong than the RTC (#203).
MAX_CLOCK_STEP_S = 24 * 3600
RTC_UNTRUSTED = "/run/watercam-rtc-untrusted"
CLOCK_FLOOR = 1767225600              # 2026-01-01, as watercam-set-clock
# An offset over MAX_CLOCK_STEP_S with a valid RTC is still applied when another source backs it
# (#419: 010's RTC lost exactly a day on 2026-12-08, and five wakes were stamped a day early):
# public https time that agrees within CLOCK_AGREE_S (if it disagrees, the API's time is refused);
# else a whole number of days (1-WHOLE_DAYS_MAX) within CLOCK_AGREE_S, which is how an RTC's date
# goes wrong; else the same offset, within CLOCK_AGREE_S, at a later boot (CLOCK_REFUSED keeps it)
# if it is at most SECOND_BOOT_MAX_S and was saved at most REFUSED_MAX_AGE_S ago: a server whose own
# clock is wrong the same way at two boots can't move the clock further than that (user, 12-10).
# A refused offset also asks for a GPS fix (tools/gps_window.py), whose time has no such limit.
CLOCK_AGREE_S = 60
WHOLE_DAYS_MAX = 31
SECOND_BOOT_MAX_S = WHOLE_DAYS_MAX * 86400 + CLOCK_AGREE_S
REFUSED_MAX_AGE_S = 3 * 86400
PUBLIC_TIME_TIMEOUT_S = 20
# OpenSSL's X509_V_FLAG_NO_CHECK_TIME: certificates are checked (chain, name) but not their
# dates, which are judged by the very clock in doubt (a clock days off fails a fresh certificate)
_SSL_NO_CHECK_TIME = 0x200000
from tools.clock_lock import CLOCK_REFUSED   # noqa: E402 - one path, shared with gps_window
# Set by syncTime.sh (LoRa, network or GPS time at boot) or by SET_CLOCK; /run is cleared at boot
TIME_SOURCE = "/run/watercam-time-source"
# This boot's check, so it runs once: holds the boot id, so a /tmp that survives reboots is fine
CLOCK_CHECKED = "/tmp/watercam-clock-checked"


def _boot_id() -> str:
    try:
        with open("/proc/sys/kernel/random/boot_id") as f:
            return f.read().strip()
    except OSError:
        return ""


def _time_source() -> str:
    try:
        with open(TIME_SOURCE) as f:
            return f.read().strip()
    except OSError:
        return ""


def _load_network_time():
    """config/wittypi/network_time.py (standard library only; it lives outside tools/)."""
    import importlib.util
    path = os.path.join(_REPO, "config", "wittypi", "network_time.py")
    spec = importlib.util.spec_from_file_location("watercam_network_time", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _public_offset() -> Optional[float]:
    """Public https time (network_time.PUBLIC, certificates checked) minus the clock, or None
    if none answered within PUBLIC_TIME_TIMEOUT_S. On a thread with a deadline, since name
    lookups ignore the request timeouts; only asked when an offset over a day was refused."""
    import threading
    found: List[float] = []

    def ask():
        try:
            import ssl
            import urllib.request
            nt = _load_network_time()

            def opener(req, timeout, context):
                ctx = ssl.create_default_context()
                ctx.verify_flags |= _SSL_NO_CHECK_TIME
                return urllib.request.urlopen(req, timeout=timeout, context=ctx)

            for url in nt.PUBLIC:
                ts = nt.fetch_date(url, opener=opener)
                if ts is not None and nt.CLOCK_FLOOR <= ts < nt.CLOCK_CEILING:
                    found.append(ts - time.time())
                    return
        except Exception as exc:      # noqa: BLE001 - a second opinion never breaks the upload
            logger.warning("public time not read: %s", exc)

    t = threading.Thread(target=ask, name="public-time", daemon=True)
    t.start()
    t.join(PUBLIC_TIME_TIMEOUT_S)
    return found[0] if found else None


def _request_gps_fix() -> None:
    """Ask for a GPS window (as the server's 19 99 does): this wake if there's time, else the next."""
    try:
        from tools import gps_window
        gps_window.request()
    except Exception as exc:          # noqa: BLE001
        logger.warning("GPS fix not requested: %s", exc)


def _read_refused() -> Optional[Dict[str, Any]]:
    try:
        with open(CLOCK_REFUSED) as f:
            state = json.load(f)
        offset = float(state["offset"])
        if not math.isfinite(offset):
            return None
        saved_at = float(state["t"])
        # Saved by the same (doubted) clock it is judged by, so both are off alike; a refusal
        # older than REFUSED_MAX_AGE_S, or "saved" in the future, no longer confirms anything
        if not 0 <= time.time() - saved_at <= REFUSED_MAX_AGE_S:
            return None
        return {"boot": str(state.get("boot", "")), "offset": offset}
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return None


def _save_refused(offset: float, boot: str) -> None:
    try:
        tmp = CLOCK_REFUSED + ".tmp"
        with open(tmp, "w") as f:
            json.dump({"boot": boot, "offset": round(offset, 3), "t": int(time.time())}, f)
        os.replace(tmp, CLOCK_REFUSED)
    except OSError as exc:
        logger.warning("refused clock offset not saved: %s", exc)


def _clear_refused() -> None:
    try:
        os.unlink(CLOCK_REFUSED)
    except OSError:
        pass


def _whole_days(offset: float) -> bool:
    days = round(offset / 86400)
    return 1 <= abs(days) <= WHOLE_DAYS_MAX and abs(offset - days * 86400) <= CLOCK_AGREE_S


def _server_overruled(offset: float, big: bool, source: Optional[str] = None,
                      check_veto: bool = True) -> Optional[str]:
    """Why an independent source shows the server's time to be wrong, or None (PR #424 review).

    A GPS fix that agreed with the clock this boot (or set it) overrules any server offset over
    CLOCK_AGREE_S; within that the server's millisecond time is finer than a fix's whole
    seconds. An offset GPS overruled in the last 3 days is overruled again, so a server wrong
    the same way doesn't flip the clock at every boot; public time that agrees with the server
    wins over that memory (check_veto False). A clock set from LoRa time this boot (the LoRa
    network server's time, independent of ours) overrules an offset over 24 h. Each clears a
    saved refusal; GPS's also remembers the offset, the other two ask for a fix.

    A clock set from network, GPS or server time meanwhile (GPS can step it while public time
    is asked) is not the clock the offset was measured on: refused, with nothing remembered."""
    from tools import clock_lock
    if abs(offset) <= CLOCK_AGREE_S:
        return None
    # The mark before the source (outside the lock): GPS writes the source, then the mark, so a
    # mark seen here comes with its source (PR #424 review)
    agreed = clock_lock.gps_agreed_this_boot()
    if source is None:
        source = _time_source()
    if source in ("network", "gps", "server"):
        _clear_refused()
        return f"the clock was set from {source} time meanwhile"
    why = None
    if agreed:
        clock_lock.save_veto(offset)
        why = "a GPS fix agreed with the clock this boot"
    elif check_veto and clock_lock.vetoed(offset):
        why = "GPS showed the same offset wrong in the last 3 days"
    elif big and source == "lora":
        why = "LoRa time set the clock this boot"
    if why:
        _clear_refused()
        if not why.startswith("a GPS fix"):
            _request_gps_fix()
    return why


def _large_offset_backed(offset: float, boot: str) -> Optional[str]:
    """For an offset over MAX_CLOCK_STEP_S with a valid RTC: what backs it, or None (refused)."""
    from tools import clock_lock
    public = _public_offset()
    if public is not None:
        if abs(public - offset) <= CLOCK_AGREE_S:
            clock_lock.clear_veto()      # the server is right now: any remembered veto is moot
            return "public time agrees"
        logger.warning("server time is %.1f h %s the clock, but public time is %.0f s off it: "
                       "the server's time is wrong; not applied", abs(offset) / 3600,
                       "ahead of" if offset > 0 else "behind", public)
        _clear_refused()
        if abs(public) > CLOCK_AGREE_S:
            _request_gps_fix()    # all three disagree: let GPS settle it
        return None
    # The 3-day memory, now that public time hasn't spoken for the server, is checked under the
    # lock: before a refusal is saved below, and in correct_clock before a backed step
    if _whole_days(offset):
        return f"a whole number of days ({round(offset / 86400):+d})"
    if abs(offset) > SECOND_BOOT_MAX_S:
        _clear_refused()
        _request_gps_fix()
        logger.warning("server time is %.1f days %s the clock: more than %d days, so only public "
                       "time or GPS can back it; not applied (#203)", abs(offset) / 86400,
                       "ahead of" if offset > 0 else "behind", WHOLE_DAYS_MAX)
        return None
    saved = _read_refused()
    if saved and boot and saved["boot"] != boot and abs(saved["offset"] - offset) <= CLOCK_AGREE_S:
        return "the same offset at an earlier boot"
    with clock_lock.held("server time refusal"):
        # Under GPS's lock: a fix that agreed meanwhile marked it (not saved then); one after
        # this clears the saved refusal
        why = _server_overruled(offset, True, _time_source())
        if why:
            logger.warning("server time is %.1f h off the clock, but %s: not applied",
                           abs(offset) / 3600, why)
            return None
        _save_refused(offset, boot)
    _request_gps_fix()            # only when refused: an applied offset needs no second fix
    logger.warning("server time is %.1f h %s the clock: more than %d h and nothing backs it yet, "
                   "not applied (the RTC looks valid; #203); checked again at the next boot and by GPS",
                   abs(offset) / 3600, "ahead of" if offset > 0 else "behind", MAX_CLOCK_STEP_S // 3600)
    return None


def server_time(uplink_result: Dict[str, Any]) -> Optional[float]:
    """The server's time when the reply arrived, or None.

    X-Server-Time (Unix time in seconds with 3 decimals, stamped as the reply went out; API
    app/server_time.py) when the server sends it, else the Date header: whole
    seconds, floored, so +0.5 s on average (older servers). Plus the reply's way
    back: half the round trip, at most RETURN_LEG_MAX_S."""
    from email.utils import parsedate_to_datetime
    result = uplink_result or {}
    try:
        rtt = float(result.get("rtt_s") or 0)
    except (TypeError, ValueError):
        rtt = 0.0
    back = min(max(rtt / 2, 0.0), RETURN_LEG_MAX_S) if math.isfinite(rtt) else 0.0
    try:
        precise = float(result.get("server_time") or "nan")
    except (TypeError, ValueError):
        precise = float("nan")
    if math.isfinite(precise):
        return precise + back
    try:
        return parsedate_to_datetime(result.get("server_date")).timestamp() + 0.5 + back
    except (TypeError, ValueError):
        return None


def correct_clock(uplink_result: Dict[str, Any]) -> Optional[float]:
    """Set the clock and RTC from the server's reply when they're off.

    A unit with no WiFi at boot gets no network time (cellular isn't up then)
    and, without a GPS fix, no GPS time either, so its RTC drifts and misses
    daylight-saving changes. The uplink reply's time (server_time()) fixes that
    once the upload has reached the server. Only an offset over
    CLOCK_TOLERANCE_S is corrected, through the root-owned SET_CLOCK helper and
    its doas rule (directly when already root), to the millisecond. Returns the offset
    measured when the reply came (the step made can differ if the clock moved since), or None.

    Runs at most once per boot, and not at all when the clock was already set
    from network time or GPS this boot (TIME_SOURCE). A clock from LoRa time is
    still checked: the server's time wins when they disagree by more than
    CLOCK_TOLERANCE_S, up to 24 h (docs/TIME_SYNC.md). A GPS fix that agreed this
    boot, or an offset GPS showed wrong in the last 3 days, overrules the server
    (_server_overruled). The time comes with the upload's own
    reply, so the check sends nothing extra either way.
    """
    result = uplink_result or {}
    if _time_source() in ("network", "gps", "server"):
        _clear_refused()          # a trusted source set the clock this boot
        return None
    if not (result.get("server_time") or result.get("server_date")) or not os.path.exists(SET_CLOCK):
        return None
    boot = _boot_id()
    try:
        with open(CLOCK_CHECKED) as f:
            if boot and f.read().strip() == boot:
                return None
    except OSError:
        pass
    try:
        with open(CLOCK_CHECKED, "w") as f:
            f.write(boot)
    except OSError:
        pass
    server = server_time(result)
    if server is None:
        return None
    # The clock when the reply arrived; whatever ran since is carried forward below
    offset = server - (result.get("received_at") or time.time())
    # The server's time now, carried forward by the monotonic clock from the reply: GPS (its
    # own thread) may step the system clock meanwhile, and clock + offset would add it twice
    mono0 = time.monotonic()
    received_mono = result.get("received_mono")
    if isinstance(received_mono, (int, float)) and 0 <= mono0 - received_mono < 3600:
        server_now = server + (mono0 - received_mono)
    else:
        server_now = time.time() + offset
    big = abs(offset) > MAX_CLOCK_STEP_S and not os.path.exists(RTC_UNTRUSTED) and time.time() >= CLOCK_FLOOR
    # The 3-day memory of an offset over 24 h waits for public time (_large_offset_backed)
    why = _server_overruled(offset, big, check_veto=not big)
    if why:
        logger.warning("server time is %.1f h %s the clock, but %s: the server's time is wrong; "
                       "not applied", abs(offset) / 3600, "ahead of" if offset > 0 else "behind", why)
        return None
    backed = _large_offset_backed(offset, boot) if big else None
    if big and backed is None:
        return None
    if abs(offset) <= CLOCK_TOLERANCE_S:
        _clear_refused()
        from tools.capture_time import mark_clock_verified
        mark_clock_verified()      # the clock agrees with the server: later captures are fine
        return None
    from tools import clock_lock
    with clock_lock.held("server time"):
        # Under the lock GPS takes too: read, set and re-arm as one step
        source = _time_source()
        if source in ("network", "gps", "server"):
            logger.warning("the clock was set from %s time meanwhile: the server's time is not applied",
                           source)
            _clear_refused()
            return None
        why = _server_overruled(offset, big, source, check_veto=backed != "public time agrees")
        if why:
            # GPS agreed, or LoRa time came, while the backing was checked (public time can
            # take 20 s, outside the lock): the clock is right, whatever backed the server's
            logger.warning("server time is %.1f h off the clock, but %s: the server's time is "
                           "wrong; not applied", abs(offset) / 3600, why)
            return None
        if big:
            logger.warning("server time is %.1f h %s the clock, over %d h, but %s: applying it (#419)",
                           abs(offset) / 3600, "ahead of" if offset > 0 else "behind",
                           MAX_CLOCK_STEP_S // 3600, backed)
        target = server_now + (time.monotonic() - mono0)
        # The step actually made: the alarms move by this, not by `offset`, which was measured
        # on the clock when the reply came (up to ~50 s earlier; PR #424 review)
        step = target - time.time()
        try:
            r = subprocess.run(as_root(SET_CLOCK, f"{target:.3f}"), capture_output=True, text=True, timeout=30)
            if r.returncode == 2:
                # A helper from before fractional seconds (not yet reinstalled): whole seconds
                target = server_now + (time.monotonic() - mono0)
                step = round(target) - time.time()
                r = subprocess.run(as_root(SET_CLOCK, str(int(round(target)))),
                                   capture_output=True, text=True, timeout=30)
        except (OSError, subprocess.SubprocessError) as exc:
            logger.warning("clock correction failed: %s", exc)
            return None
        if r.returncode != 0:
            # A saved refusal stays, so the next boot can still confirm it
            logger.warning("clock correction failed: %s", (r.stderr or r.stdout).strip())
            return None
        _clear_refused()
        if abs(step) > CLOCK_AGREE_S:
            clock_lock.save_server_step(step)
        logger.warning("clock was %.2f s %s the server's when the reply came; stepped %+.2f s "
                       "(system and RTC)", abs(offset), "behind" if offset > 0 else "ahead of", step)
        if abs(step) > CLOCK_AGREE_S:
            _rearm_next_wake(step)
    return offset


def _rearm_next_wake(offset: float) -> None:
    """Fix the Witty Pi alarms after a large step (ensure_next_wake.rearm_after_step)."""
    try:
        from tools import ensure_next_wake
        ensure_next_wake.rearm_after_step(offset)
    except Exception as exc:      # noqa: BLE001 - the shutdown hook tries again
        logger.warning("Witty Pi alarms not re-armed after the clock step: %s", exc)


def _modem_state() -> str:
    """One line of ModemManager's view of the modem (state, access tech, signal),
    for the log when cellular won't come up. Local only; "" if unreadable."""
    try:
        r = subprocess.run(["mmcli", "-m", "any"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return ""
    keep = []
    for line in (r.stdout or "").splitlines():
        line = re.sub(r"\x1b\[[0-9;]*m", "", line).rsplit("|", 1)[-1]
        key, _, val = line.partition(":")
        if key.strip() in ("state", "failed reason", "access tech", "signal quality"):
            keep.append(f"{key.strip()} {val.strip()}")
    return ", ".join(keep)


def modem_summary() -> str:
    """The modem's state, access tech and signal quality, for the wake's log
    (tools/cellular_health.py item 4: every wake, not only on failure)."""
    return _modem_state()


# nmcli errors that waiting won't fix: the connection itself is missing
_CELLULAR_PERMANENT = ("unknown connection", "not found", "no such connection")


def cellular_up(connection: str, timeout_s: int = 90) -> bool:
    """Activate a NetworkManager connection (the LTE modem's); True once it is up.
    The connection should have autoconnect off, so the modem stays registered
    but carries no data until a wake has no other route to the server.
    USB may still be off (tools/usb_power.py). A modem that has just been
    powered takes 20-40 s to show up in NetworkManager (nmcli then finds no
    device for the connection), and after that it still has to register on the
    network, which near the edge of coverage can take a minute or more; until
    then activation fails. So any failure is retried within timeout_s, except
    a connection that doesn't exist. Each failure logs the modem's state.
    """
    from tools.usb_power import acquire, wait_for
    start = time.monotonic()
    end = start + timeout_s
    if acquire("cellular"):
        wait_for("/dev/cdc-wdm*", timeout_s)
    attempt = 0
    while True:
        attempt += 1
        wait = max(round(end - time.monotonic()), 5)
        try:
            r = subprocess.run(
                ["nmcli", "--wait", str(wait), "connection", "up", connection],
                capture_output=True, text=True, timeout=wait + 10,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            logger.warning("nmcli connection up %s failed: %s", connection, exc)
            return False
        if r.returncode == 0:
            if attempt > 1:
                logger.info("%s up after %d attempts, %.0f s", connection, attempt,
                            time.monotonic() - start)
            return True
        msg = (r.stderr or r.stdout).strip()
        permanent = any(p in msg.lower() for p in _CELLULAR_PERMANENT)
        retry = not permanent and time.monotonic() + 10 < end
        # the modem not showing up yet is expected for 20-40 s after USB power-on
        log = logger.info if retry and "no suitable device" in msg.lower() else logger.warning
        log("nmcli connection up %s (attempt %d, %.0f s): %s; modem: %s%s",
                       connection, attempt, time.monotonic() - start, msg or f"exit {r.returncode}",
                       _modem_state() or "unknown", "; retrying" if retry else "")
        if not retry:
            return False
        time.sleep(5)


#: Link MTUs tried by probe_tcp_mtu, smallest first: it stops at the first that
#: fails. Over 1NCE, TCP on 005 works at 1430 and stalls at 1440 and above, though
#: "don't fragment" pings pass at 1460 (2026-12-06, #377), so the probe uses TCP.
MTU_PROBE_SIZES = (1280, 1380, 1400, 1420, 1430, 1440, 1460, 1500)
#: Fallback probe target when the home DERP relay is unknown: (TLS name, IPv4)
MTU_PROBE_FALLBACK = ("one.one.one.one", "1.1.1.1")
MTU_PROBE_TIMEOUT_S = 8

#: Where the kernel shows each interface's MTU; tests point it elsewhere
SYSFS_NET = "/sys/class/net"


def link_mtu(iface: str = "wwan0") -> int:
    """The running link's MTU, 0 if unreadable (no such interface)."""
    try:
        with open(os.path.join(SYSFS_NET, iface, "mtu")) as f:
            return int(f.read().strip())
    except (OSError, ValueError):
        return 0


def set_link_mtu(iface: str, mtu: int) -> bool:
    """Set the running link's MTU (not the profile). Needs root (sudo -n)."""
    try:
        return subprocess.run(["sudo", "-n", "ip", "link", "set", iface, "mtu", str(mtu)],
                              capture_output=True, text=True, timeout=10).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def mtu_probe_targets() -> List[Tuple[str, str]]:
    """(TLS name, IPv4) to probe: the first node of this unit's home DERP relay
    (the TLS connection Tailscale needs over cellular), then MTU_PROBE_FALLBACK."""
    targets: List[Tuple[str, str]] = []
    try:
        status = json.loads(subprocess.run(["tailscale", "status", "--json"], capture_output=True,
                                           text=True, timeout=15).stdout)
        region = ((status.get("Self") or {}).get("Relay") or "")
        derp = json.loads(subprocess.run(["tailscale", "debug", "derp-map"], capture_output=True,
                                         text=True, timeout=15).stdout)
        for reg in (derp.get("Regions") or {}).values():
            if region and reg.get("RegionCode") == region:
                for node in reg.get("Nodes") or []:
                    if node.get("STUNOnly") or not node.get("HostName"):
                        continue
                    try:
                        ip = str(ipaddress.IPv4Address(node.get("IPv4") or ""))
                    except ValueError:      # missing, or "none" (IPv4 switched off)
                        continue
                    targets.append((node["HostName"], ip))
                    break
    except (OSError, subprocess.SubprocessError, ValueError, AttributeError, TypeError):
        pass
    return targets + [MTU_PROBE_FALLBACK]


def tls_handshake_ok(name: str, ip: str, iface: str = "wwan0", timeout_s: float = MTU_PROBE_TIMEOUT_S) -> bool:
    """A TLS handshake with `ip` through `iface` completes: the server's
    certificates come in full-size TCP segments, the packets a path that is
    smaller than the link drops without an error. Certificates aren't checked
    (only the bytes arriving matter, and a unit's clock may be wrong)."""
    import ssl
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2    # no TLS 1.0/1.1 (the targets all speak 1.3)
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, iface.encode())
            sock.settimeout(timeout_s)
            sock.connect((ip, 443))
            with ctx.wrap_socket(sock, server_hostname=name):
                return True
    except (OSError, ValueError):
        return False


def probe_tcp_mtu(iface: str = "wwan0", targets: Optional[List[Tuple[str, str]]] = None,
                  deadline: Optional[float] = None) -> Tuple[Optional[int], str]:
    """The largest link MTU at which TCP gets through `iface` (#377), and a note.

    Sets the running link to each of MTU_PROBE_SIZES, smallest first, and tries a
    TLS handshake with each target in turn. A size where none completes gets one
    more round (a brief loss of signal shouldn't lower the MTU for good); if it
    fails again the probe stops there, so no larger size is tried. Stops early,
    keeping what passed, once time.monotonic() passes `deadline`. Leaves the link
    at the last size tried: the caller puts it back. None if even the smallest
    fails or the link's MTU can't be set."""
    targets = targets or mtu_probe_targets()
    best: Optional[int] = None
    for mtu in MTU_PROBE_SIZES:
        if deadline is not None and time.monotonic() > deadline:
            return best, f"out of time before trying {mtu}"
        if not set_link_mtu(iface, mtu) or link_mtu(iface) != mtu:
            return best, f"could not set the link's MTU to {mtu} (needs sudo, or above the device's maximum)"
        if not any(tls_handshake_ok(name, ip, iface) for _ in range(2) for name, ip in targets):
            return best, f"TCP stalls at {mtu}" if best else f"TCP fails even at {mtu}"
        best = mtu
    return best, "TCP passes at every size tried"


def default_route_iface() -> str:
    """The interface the kernel would use to reach the internet ('' if none): the
    one Tailscale's own packets go out on. `ip route get` follows the metrics,
    where `ip route show default` only lists the routes."""
    try:
        out = subprocess.run(["ip", "route", "get", "1.1.1.1"], capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return ""
    m = re.search(r"\bdev (\S+)", out)
    return m.group(1) if m else ""


#: Left at the end of a wake after cellular comes up: the Tailscale wait (30 s),
#: the upload with its retries, the command poll and a clean shutdown
CELLULAR_WAKE_MARGIN_S = 180
#: Never more than this, whatever the schedule's awake time: the modem draws
#: 0.6-0.9 W while it searches
CELLULAR_WAKE_MAX_S = 600


#: A drain stops this long before the scheduled end of the wake: one send at
#: its worst (3 attempts of timeout_s 15 s plus 6 s backoff, about 51 s), the
#: cellular teardown (up to 30 s) and a clean shutdown
DRAIN_STOP_MARGIN_S = 120


#: Up longer than the scheduled wake plus this, the unit isn't on a scheduled
#: wake (bench, setup, a remote session keeping it up): no wake end applies
WAKE_OVERRUN_SLACK_S = 300


def wake_seconds_left(get_param=None, uptime_s: Optional[float] = None) -> Optional[float]:
    """Seconds until the scheduled end of this wake: the schedule's awake minutes
    (15 95) less the uptime. None when it isn't known: no schedule set, emergency
    mode (its wakes follow their own timing), uptime unreadable, or up more than
    WAKE_OVERRUN_SLACK_S past the scheduled end (held awake, not a scheduled
    wake). Negative within that slack."""
    try:
        from tools import schedule_control
        if get_param is None:
            from tools.lora_runtime_integration import get_parameter as get_param
        if get_param("emergency_mode", False):
            return None
        sched = schedule_control.current(get_param)
        if sched is None or sched.awake <= 0:
            return None
        if uptime_s is None:
            with open("/proc/uptime") as f:
                uptime_s = float(f.read().split()[0])
        left = sched.awake * 60 - uptime_s
        return None if left < -WAKE_OVERRUN_SLACK_S else left
    except Exception as exc:   # noqa: BLE001 - unknown, callers use their defaults
        logger.info("time left in the wake unknown (%s)", exc)
        return None


def drain_deadline(margin_s: int = DRAIN_STOP_MARGIN_S, get_param=None,
                   uptime_s: Optional[float] = None) -> Optional[float]:
    """The time.monotonic() value at which a backlog drain should stop
    (IPTransmitter._drain_queue stop_at): margin_s before the scheduled end of
    the wake. None, no limit, when the wake's end isn't known."""
    left = wake_seconds_left(get_param, uptime_s)
    if left is None:
        return None
    return time.monotonic() + left - margin_s


def wake_margin_s(get_param=None) -> int:
    """The margin left at the end of a wake after a cellular bring-up:
    CELLULAR_WAKE_MARGIN_S (180 s) on a 10-minute wake, less on a short one
    (30 % of the awake time, at least 120 s: the tailnet wait, the POSTs and
    the teardown come after it), so a 5-minute schedule still gets a cellular
    try. 180 s when the schedule is unknown."""
    try:
        from tools import schedule_control
        if get_param is None:
            from tools.lora_runtime_integration import get_parameter as get_param
        sched = schedule_control.current(get_param)
        if sched is None or sched.awake <= 0:
            return CELLULAR_WAKE_MARGIN_S
        return int(min(CELLULAR_WAKE_MARGIN_S, max(120, sched.awake * 60 * 0.3)))
    except Exception:   # noqa: BLE001
        return CELLULAR_WAKE_MARGIN_S


#: How long the power lock is held after USB goes on for a cold modem: its
#: start-up current, not the registration search that follows
MODEM_POWER_ON_SETTLE_S = 5


def power_on_modem() -> None:
    """Switch USB on for the modem under the power lock, after any capture in
    progress (tools/lock_utils.py upload_power_turn), and hold it a few seconds
    for the start-up current. Nothing if USB is already on (the warm-up or
    another holder). cellular_up then takes its own holder as usual. Like every
    wait on the lock, it goes ahead after 30 s without it: a stuck holder must
    never stall the wake (logged by upload_power_turn)."""
    try:
        from tools import usb_power
        if usb_power.holders():
            return
        from tools.lock_utils import upload_power_turn
        with upload_power_turn("cellular modem power-on") as held:
            # Only under the lock; without it, cellular_up powers the modem as before
            if held and usb_power.acquire("cellular"):
                time.sleep(MODEM_POWER_ON_SETTLE_S)
    except Exception as exc:   # noqa: BLE001 - cellular_up powers it anyway
        logger.warning("modem power-on under the lock failed: %s", exc)


def cellular_wake_budget_s(default_s: int, margin_s: int = CELLULAR_WAKE_MARGIN_S,
                           get_param=None, uptime_s: Optional[float] = None) -> int:
    """How long cellular_up may keep trying when cellular is the wake's only way
    to reach the server (no WiFi, LoRa not healthy): the rest of the scheduled
    wake, less margin_s, and never less than default_s. Giving up early only
    queues the reading for a later wake, and nothing else can send it meanwhile.
    The wake's length is the schedule's awake minutes (15 95), at most
    CELLULAR_WAKE_MAX_S. With no schedule set, in emergency mode (its wakes
    follow their own timing), or uptime unreadable, it is default_s."""
    left = wake_seconds_left(get_param, uptime_s)
    if left is None:
        return default_s
    return max(default_s, min(int(left - margin_s), CELLULAR_WAKE_MAX_S))


def ip_backlog_pending(queue_dir: Optional[str] = None, config_path: Optional[str] = None) -> bool:
    """Whether the IP queue holds a reading that hasn't aged out; drops the
    aged-out and unreadable ones (IPTransmitter.backlog_oldest)."""
    if not os.path.isdir(queue_dir or _DEFAULT_QUEUE_DIR):
        return False
    tx = IPTransmitter(config_path=config_path, queue_dir=queue_dir)
    try:
        return tx.backlog_oldest() is not None
    finally:
        tx.close()


class CellularDownError(RuntimeError):
    """nmcli could not take the cellular connection down."""


def _connection_active(connection: str) -> Optional[bool]:
    """Whether NetworkManager shows the connection active; None if nmcli can't be asked.
    A connection nmcli doesn't know counts as not active."""
    try:
        r = subprocess.run(["nmcli", "-g", "GENERAL.STATE", "connection", "show", connection],
                           capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if r.returncode != 0:
        return False
    return r.stdout.strip() == "activated"


def cellular_down(connection: str) -> None:
    """Deactivate the connection and give USB back.

    USB is always released. Raises CellularDownError afterwards when the
    connection may still be up: nmcli failed and the connection still shows
    active (or its state can't be read). Callers keep the teardown owed then
    (tools/lock_utils.py CellularUsers), so the next upload tries again. A
    connection that was already down is fine (nmcli exits non-zero for it), and
    so is a system without nmcli, where there is nothing to take down."""
    failure = None
    try:
        try:
            r = subprocess.run(["nmcli", "connection", "down", connection],
                               capture_output=True, text=True, timeout=30)
            ok, detail = r.returncode == 0, (r.stderr or r.stdout or "").strip() or f"exit {r.returncode}"
        except FileNotFoundError as exc:
            logger.warning("nmcli connection down %s: %s", connection, exc)
            return
        except (OSError, subprocess.TimeoutExpired) as exc:
            ok, detail = False, str(exc)
        active = _connection_active(connection)
        if active or (active is None and not ok):
            failure = (f"nmcli connection down {connection}: {detail}; connection "
                       + ("still active" if active else "state unknown"))
            logger.warning("%s", failure)
    finally:
        try:
            from tools.usb_power import release
            release("cellular")
        except Exception as exc:   # noqa: BLE001
            logger.warning("USB release after cellular failed: %s", exc)
    if failure:
        raise CellularDownError(failure)


def take_down_owed_cellular(connection: str) -> bool:
    """Before powering off (call_shutdown): take cellular down if an upload left it
    up for a later one of this wake (CellularUsers.leave_keep_up, #359), or a
    teardown is owed for any other reason, so Tailscale stops using data while
    the unit waits (the GPS window). An upload still running takes it down itself
    when it ends. True if it was taken down."""
    from tools.lock_utils import CellularUsers
    if not connection:
        return False
    users = CellularUsers()
    users.join()
    try:
        return users.leave(False, teardown=lambda: cellular_down(connection))
    except Exception as exc:   # noqa: BLE001
        logger.warning("cellular teardown before shutdown: %s", exc)
        return False


def _err_result(
    message: str,
    status_code: Optional[int] = None,
    attempts: int = 0,
) -> Dict[str, Any]:
    return {
        "success": False,
        "status_code": status_code,
        "response": None,
        "error": message,
        "attempts": attempts,
    }


# ------------------------------------------------------------------ #
# CLI smoke-test                                                       #
# ------------------------------------------------------------------ #

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")

    import struct

    tx = IPTransmitter()
    print(f"Server : {tx.server_url}")
    print(f"Device : {tx.device_id}")
    print(f"Enabled: {tx.enabled}")
    print()

    # Encode a minimal uplink: battery 75%, temperature 22.50 °C
    battery_hex = struct.pack(">I", 75).hex()            # "0000004B"
    temp_raw = int(22.50 * 100)                          # 2250 → 0x08CA
    temp_hex = struct.pack(">h", temp_raw).hex()         # signed int16
    ts_now = int(time.time())
    ts_hex = struct.pack(">Q", ts_now).hex()             # 8-byte big-endian u64

    channels = [
        {"code": "00 01", "payload_hex": ts_hex},
        {"code": "02 01", "payload_hex": battery_hex},
        {"code": "05 01", "payload_hex": temp_hex},
    ]

    print("--- Uplink test ---")
    print(f"Channels: {json.dumps(channels, indent=2)}")
    result = tx.send_uplink(channels, device_ts=ts_now)
    print(f"Result  : {json.dumps(result, indent=2)}")

    print()
    print("--- Downlink poll ---")
    dl = tx.poll_downlink()
    print(f"Result  : {json.dumps(dl, indent=2)}")
