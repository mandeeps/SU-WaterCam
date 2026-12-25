"""
Hardware stubs and shared fixtures for the HazMapper CI test suite.

All Raspberry Pi / hardware-specific Python modules are replaced with
lightweight stubs at import time, before any project code is loaded.
This lets the pipeline logic be exercised on a plain Linux runner without
any physical sensors, serial ports, or GPIO pins.
"""
import json
import os
import queue
import sys
import threading
import types
from pathlib import Path
from unittest.mock import MagicMock

import pytest

# ── Add project root and tools/ to sys.path ───────────────────────────────
_REPO_ROOT = Path(__file__).parent.parent
for _p in [str(_REPO_ROOT), str(_REPO_ROOT / "tools")]:
    if _p not in sys.path:
        sys.path.insert(0, _p)


# ── Hardware tests (tests/hardware) ───────────────────────────────────────
# `pytest --hardware tests/hardware` on a bench unit tests the real devices: the
# stubs below and _no_real_node are then left out, and only tests/hardware runs.
# Read from argv because the stubs must go in before options are parsed.
HARDWARE_RUN = "--hardware" in sys.argv
_HARDWARE_DIR = str(_REPO_ROOT / "tests" / "hardware")


def pytest_addoption(parser):
    parser.addoption("--hardware", action="store_true", default=False,
                     help="run tests/hardware against this bench unit's real devices "
                          "(docs/BENCH_HARDWARE_TESTS.md); nothing else runs")


def pytest_collection_modifyitems(config, items):
    in_hw = [i for i in items if str(i.path).startswith(_HARDWARE_DIR)]
    if config.getoption("--hardware"):
        config.hook.pytest_deselected(items=[i for i in items if i not in in_hw])
        items[:] = in_hw
        return
    skip = pytest.mark.skip(reason="bench-unit hardware test: run with --hardware on a bench unit")
    for item in in_hw:
        item.add_marker(skip)


# ── Hardware module stubs ─────────────────────────────────────────────────
# Installed here (module level, not in a fixture) so they are in place
# before any test file triggers a project import. Not for a hardware run.

def _stub(name, attrs=None):
    """Register an empty module stub in sys.modules if not already present."""
    if HARDWARE_RUN:              # the real driver, on a bench unit
        return sys.modules.get(name)
    if name not in sys.modules:
        m = types.ModuleType(name)
        if attrs:
            for k, v in attrs.items():
                setattr(m, k, v)
        sys.modules[name] = m
    return sys.modules[name]


# Adafruit / CircuitPython hardware
_stub("board", {"SCL": None, "SDA": None, "D17": 17, "D21": 21, "D22": 22,
                "I2C": lambda: MagicMock()})
_stub("busio")
_stub("digitalio")
_stub("adafruit_ahtx0")
_stub("adafruit_bno055")
_stub("adafruit_ads1x15")
_stub("adafruit_ads1x15.ads1115")
_stub("adafruit_ads1x15.analog_in")
_stub("adafruit_ina260")
_stub("adafruit_extended_bus")
_stub("smbus2")

# GPIO / Pi-specific
_stub("RPi")
_stub("RPi.GPIO")
_stub("gpiozero", {"LED": MagicMock})

# Camera
_stub("picamera2")
_stub("libcamera")

# GPS
_stub("gpsd")

# python-xmp-toolkit (needs exempi C library, not available in CI)
_stub("libxmp")
_stub("libxmp.consts")
# Add attributes so `from libxmp import XMPFiles, XMPMeta, consts` succeeds
if not HARDWARE_RUN:
    sys.modules["libxmp.consts"].XMP_NS_DC = "http://purl.org/dc/elements/1.1/"
    sys.modules["libxmp"].XMPFiles = MagicMock
    sys.modules["libxmp"].XMPMeta = MagicMock
    sys.modules["libxmp"].consts = sys.modules["libxmp.consts"]

# Preload so patch("tools.compress_segmented.compress_image") resolves at import
import tools.compress_segmented  # noqa: F401

# ─────────────────────────────────────────────────────────────────────────


@pytest.fixture(autouse=True)
def _mock_serial_port(monkeypatch, tmp_path):
    """Patch serial.Serial and the inter-process lock file for CI environments.

    Two things prevent LoRaHandler from constructing without real hardware:
      1. serial.Serial raises SerialException when /dev/ttyAMA5 is absent.
      2. os.open('/run/lock/watercam-lora.lock') raises PermissionError in
         environments where /run/lock is not writable.

    IMPORTANT: test_device_scenarios.py / test_utils.py replaces sys.modules['serial']
    with its own mock module.  To survive that, we patch the serial module object
    that lora_handler_concurrent actually holds (its .serial attribute), NOT
    sys.modules['serial'] which may be the wrong object after test_device_scenarios runs.
    """
    if HARDWARE_RUN:              # the real devices, on a bench unit
        yield None
        return
    import os as _os
    import sys as _sys

    mock_ser = MagicMock()
    mock_ser.is_open = True
    mock_ser.in_waiting = 0
    mock_ser.read_until.return_value = b""
    mock_ser.readline.return_value = b""
    mock_ser.get_settings.return_value = {}

    # Patch via the module-level 'serial' reference held by lora_handler_concurrent.
    import tools.lora_handler_concurrent as _lhc
    _real_serial_mod = _lhc.serial
    monkeypatch.setattr(_real_serial_mod, "Serial", lambda *a, **kw: mock_ser)

    # If lora_handler_concurrent is also importable without the tools. prefix
    # and uses a different module object, patch that too.
    _bare = _sys.modules.get("lora_handler_concurrent")
    if _bare is not None and hasattr(_bare, "serial") and _bare.serial is not _real_serial_mod:
        monkeypatch.setattr(_bare.serial, "Serial", lambda *a, **kw: mock_ser)

    # Redirect the lock file from /run/lock/ to a writable tmp directory.
    _real_os_open = _os.open
    _lock_substitute = str(tmp_path / "watercam-lora.lock")

    def _patched_os_open(path, flags, mode=0o666, **kwargs):
        if "watercam-lora" in str(path) and not kwargs:
            return _real_os_open(_lock_substitute, flags, mode)
        return _real_os_open(path, flags, mode, **kwargs)

    monkeypatch.setattr(_os, "open", _patched_os_open)

    yield mock_ser


# Paths through which code reaches a node's real hardware, state or server. On a
# workstation or CI runner none of them exist, and the tests rely on that: run on a
# node, call_shutdown's emergency path armed and cleared the real Witty Pi alarms
# (005, 2026-11-12), and a last downlink check would poll the production API with
# the node's own token; state files (the GPS window's) were read and written in the
# real checkout. Each is pointed into the test's own tmp_path: the Witty Pi
# directory and the config don't exist there, so a test sees a workstation wherever
# it runs, and state files land in a fresh data/ per test, so no test sees another's.
# A test that sets its own path still overrides it.
_NODE_PATHS = {
    "witty_pi_4": {"WITTYPI_DIRECTORY": "wittypi", "SCHEDULE_FILE_PATH": "wittypi/schedule.wpi"},
    "recovery_boot": {"WITTYPI_DIR": "wittypi"},
    "remote_debug": {"WITTYPI_DIR": "wittypi", "MTU_POINTER": "run/field-setup-mtu/current",
                     "DEFERRED_FILE": "data/remote_debug_deferred.json"},
    "wait_for_wittypi_schedule": {"WITTYPI_LOG": "wittypi/wittyPi.log"},
    "transmit_ip": {"_DEFAULT_CONFIG_PATH": "runtime_config.json", "CLOCK_REFUSED": "data/clock_refused.json"},
    "node_version": {"CACHE_PATH": "watercam-version.json", "MODEL_INFO_PATH": "segformer/model.json"},
    "gps_window": {"BOOT_MARK": "watercam-gps-window", "REQUEST_FILE": "data/gps_request.json",
                   "ATTEMPT_FILE": "data/gps_window_attempt.json", "CLOCK_REFUSED": "data/clock_refused.json",
                   "TIME_FROM": "watercam-time-from"},
    "clock_lock": {"LOCK_FILE": "watercam-clock.lock", "CLOCK_REFUSED": "data/clock_refused.json",
                   "GPS_AGREED": "watercam-gps-agreed", "CLOCK_VETOED": "data/clock_vetoed.json",
                   "SERVER_STEP": "data/clock_server_step.json"},
}


@pytest.fixture(autouse=True)
def _no_real_node(monkeypatch, tmp_path):
    """Every test sees a machine without a node's hardware, state or server
    (except a --hardware run, whose point is the real devices)."""
    import importlib
    if HARDWARE_RUN:
        yield
        return
    missing = tmp_path / "no-node"            # this test's own; only data/ exists
    (missing / "data").mkdir(parents=True)
    for name, attrs in _NODE_PATHS.items():
        mods = []
        try:
            mods.append(importlib.import_module("tools." + name))
        except Exception:      # noqa: BLE001 -- a module that can't import here can't touch the node
            pass
        bare = sys.modules.get(name)          # also imported without the tools. prefix
        if bare is not None and all(bare is not m for m in mods):
            mods.append(bare)
        for mod in mods:
            for attr, rel in attrs.items():
                if hasattr(mod, attr):
                    monkeypatch.setattr(mod, attr, str(missing / rel))
    yield


@pytest.fixture
def data():
    """Minimal AHT20-style sensor dict used by test_aht20_data_flow.py."""
    return {"temperature_celsius": 22.5, "relative_humidity": 55}


@pytest.fixture
def sensor():
    """BNO055-style sensor stub for test_bno055_data_flow.py."""
    from unittest.mock import MagicMock
    s = MagicMock()
    s.calibration_status = (3, 3, 3, 3)
    s.euler = (0.0, 0.0, 0.0)
    s.quaternion = (1.0, 0.0, 0.0, 0.0)
    s.linear_acceleration = (0.0, 0.0, 0.0)
    s.gravity = (0.0, 0.0, 9.81)
    return s


@pytest.fixture
def sensor_data():
    """Basic sensor dict used by test_lora_reception.py."""
    return {
        "temperature_celsius": 22.5,
        "relative_humidity": 55,
        "emergency_status": 0,
        "status_area_threshold": 10,
        "stage_threshold": 50,
        "monitoring_frequency": 60,
        "emergency_frequency": 5,
        "neighborhood_emergency_frequency": 30,
    }


@pytest.fixture
def flow_result():
    """Minimal sensor+encoding result for test_tttoken_full_sensor_data.py."""
    return {
        "temperature_celsius": 22.5,
        "relative_humidity": 55,
        "gps_lat": 40.7128,
        "gps_lon": -74.0060,
        "gps_alt": 130.0,
        "battery_percent": 75,
        "emergency_status": 0,
        "status_area_threshold": 10,
        "stage_threshold": 50,
        "monitoring_frequency": 60,
        "emergency_frequency": 5,
        "neighborhood_emergency_frequency": 30,
    }


@pytest.fixture
def wittypi_data():
    """Pre-fetched WittyPi status dict used by test_wittypi_lora.py."""
    return {
        "status": "wittypi_data_retrieved",
        "temperature": 23.0,
        "battery_voltage": 3.8,
        "internal_voltage": 5.05,
        "internal_current": 0.45,
    }


class _MockLoRaHandler:
    """Minimal LoRa handler stub that records transmissions for assertions."""

    def __init__(self):
        self.transmit_calls: list = []
        self.binary_calls: list = []
        self.transmit_queue = queue.Queue()
        self._lock = threading.Lock()

    def queue_transmit(self, data):
        with self._lock:
            self.transmit_calls.append(data)

    def queue_binary_transmit(self, data):
        with self._lock:
            self.binary_calls.append(data)

    def process_transmit_queue(self):
        pass

    def start_listening(self):
        pass

    def stop_listening(self):
        pass

    def set_runtime_callback(self, cb):
        pass

    def compressed_encoding(self, data: dict) -> bytes:
        # Minimal binary encoding: each numeric field as 3-byte TLV
        import struct
        out = bytearray()
        for k, v in data.items():
            if isinstance(v, (int, float)) and v is not True and v is not False:
                out += bytes([0x00, 0x00]) + struct.pack(">f", float(v))
        return bytes(out)


@pytest.fixture
def mock_lora_handler():
    return _MockLoRaHandler()


@pytest.fixture(autouse=True)
def _ip_fallback_state(monkeypatch, tmp_path):
    """Keep tools/ip_fallback.py's state in the test's own directory."""
    from tools import ip_fallback
    monkeypatch.setattr(ip_fallback, "STATE_FILE", str(tmp_path / "ip_fallback.json"))


@pytest.fixture(autouse=True)
def _wake_gate_state(monkeypatch, tmp_path):
    """Keep tools/wake_gate.py's count in the test's own directory, with no config
    to read: the gate stays open (every iteration captures, no cellular kept up)
    unless a test passes its own config (tests/test_wake_gate.py)."""
    from tools import wake_gate
    monkeypatch.setattr(wake_gate, "STATE_PATH", str(tmp_path / "wake-gate.json"))
    monkeypatch.setattr(wake_gate, "CONFIG_PATH", str(tmp_path / "no-runtime-config.json"))


@pytest.fixture(autouse=True)
def _nir_filter_state(monkeypatch, tmp_path):
    """Keep tools/nir_filter_check.py's last lit verdict in the test's own directory."""
    from tools import nir_filter_check
    monkeypatch.setattr(nir_filter_check, "LAST_LIT_PATH", str(tmp_path / "nir_filter_last.json"))


@pytest.fixture(autouse=True)
def _command_log_state(monkeypatch, tmp_path):
    """Keep tools/command_log.py's applied-command and pending-ack files in the test's own directory."""
    from tools import command_log
    monkeypatch.setattr(command_log, "APPLIED_FILE", str(tmp_path / "applied_commands.json"))
    monkeypatch.setattr(command_log, "PENDING_ACKS_FILE", str(tmp_path / "pending_acks.json"))


@pytest.fixture(autouse=True)
def _gps_pose_usb_state(monkeypatch, tmp_path, request):
    """Keep the GPS window, pose monitor and USB holders off the real /tmp, data/
    and hardware: no real GPS-window thread, no doas uhubctl."""
    from tools import gps_window, pose_monitor, usb_power
    monkeypatch.setattr(gps_window, "BOOT_MARK", str(tmp_path / "gps-window-mark"))
    monkeypatch.setattr(gps_window, "REQUEST_FILE", str(tmp_path / "gps_request.json"))
    monkeypatch.setattr(gps_window, "ATTEMPT_FILE", str(tmp_path / "gps_window_attempt.json"))
    monkeypatch.setattr(gps_window, "_uptime_s", lambda: 30.0)      # early in a wake
    monkeypatch.setattr(gps_window, "_thread", None)
    monkeypatch.setattr(gps_window, "run_window", lambda why, **kw: False)
    monkeypatch.setattr(pose_monitor, "STATE_FILE", str(tmp_path / "pose_state.json"))
    monkeypatch.setattr(pose_monitor, "read_samples", lambda *a, **k: [])
    pose_monitor._last.clear()
    monkeypatch.setattr(usb_power, "HOLDERS_DIR", str(tmp_path / "usb-holders"))
    if request.module.__name__.split(".")[-1] != "test_usb_power":   # that one tests the switching
        monkeypatch.setattr(usb_power, "_switch", lambda action: True)


@pytest.fixture(autouse=True)
def _no_real_lock_files(monkeypatch, tmp_path):
    """The capture leases, the cellular connect lock and the power lock live in
    /tmp on a node: a test directory per test, so tests never wait on each other."""
    from tools import lock_utils
    monkeypatch.setattr(lock_utils, "CAPTURE_LEASE_DIR", str(tmp_path / "capture-leases"))
    monkeypatch.setattr(lock_utils, "CELLULAR_CONNECT_LOCK", str(tmp_path / "connect.lock"))
    monkeypatch.setattr(lock_utils, "POWER_LOCK", str(tmp_path / "power.lock"))
    from tools import transmit_ip
    monkeypatch.setattr(transmit_ip, "MODEM_POWER_ON_SETTLE_S", 0)


@pytest.fixture(autouse=True)
def _no_real_cellular_health(monkeypatch, tmp_path):
    """tools/cellular_health.py keeps its state in data/ and reads get_throttled:
    a test file per test, and no under-voltage unless a test says so."""
    from tools import cellular_health
    monkeypatch.setattr(cellular_health, "STATE_PATH", str(tmp_path / "cellular_health.json"))
    monkeypatch.setattr(cellular_health, "throttled_undervolt", lambda: False)


@pytest.fixture(autouse=True)
def _no_real_backstop_alarms(monkeypatch, request):
    """Emergency off (99 99) replaces the backstop's alarms on the Witty Pi; tests
    other than its own must not reach the hardware (or wait for it to time out)."""
    if request.module.__name__.split(".")[-1] != "test_emergency_backstop_end":
        from tools import wittypi_control
        monkeypatch.setattr(wittypi_control, "end_emergency_backstop", lambda: "stubbed in tests")


@pytest.fixture(autouse=True)
def _reset_singletons():
    """Reset module-level singletons before every test so tests are isolated."""
    # Import lazily to avoid triggering hardware init at collection time.
    try:
        import tools.lora_runtime_integration as lri
        lri._runtime_manager = None
    except Exception:
        pass
    try:
        import tools.lora_handler_concurrent as lhc
        lhc._lora_handler = None
    except Exception:
        pass
    yield
    try:
        import tools.lora_runtime_integration as lri
        lri._runtime_manager = None
    except Exception:
        pass
    try:
        import tools.lora_handler_concurrent as lhc
        # Stop the listener before dropping the handler. Clearing the reference
        # alone left its _listen_loop thread running for the rest of the session.
        # Tests that patch time.sleep (it is the global time module) then made it
        # spin, which starved the test thread and hung CI on a slow runner.
        handler = lhc._lora_handler
        if handler is not None and getattr(handler, "listening", False):
            handler.stop_listening()
        lhc._lora_handler = None
    except Exception:
        pass


@pytest.fixture
def tmp_image_dir(tmp_path):
    """Temporary directory that mimics a per-cycle image output folder."""
    d = tmp_path / "20250424-120000"
    d.mkdir()
    return str(d)


@pytest.fixture
def synthetic_png(tmp_path):
    """16×16 binary PNG that simulates a segmentation output mask.

    Skipped automatically when numpy or Pillow are not installed (e.g. in a
    bare dev virtualenv); the CI pipeline installs both.
    """
    np = pytest.importorskip("numpy")
    Image = pytest.importorskip("PIL.Image")

    arr = np.zeros((16, 16), dtype=np.uint8)
    arr[4:12, 4:12] = 255  # white square = flooded region
    img = Image.fromarray(arr, mode="L")
    p = tmp_path / "color_preserved_5_band_segmentation.png"
    img.save(str(p))
    return str(p)


@pytest.fixture
def runtime_config(tmp_path):
    """Isolated runtime_config.json for tests that read or write parameters."""
    cfg = {
        "area_threshold": 10,
        "stage_threshold": 50,
        "monitoring_frequency": 60,
        "emergency_frequency": 5,
        "photo_interval": 60,
        "neighborhood_emergency_frequency": 30,
        "emergency_mode": False,
        "debug_mode": False,
        "always_transmit_sensors": False,
        "max_retransmissions": 3,
        "auto_shutdown_enabled": True,
        "shutdown_iteration_limit": 3,
        "data_retention_days": 7,
        "backup_enabled": True,
        "iteration_count": 0,
        "ip_upload": {
            "enabled": False,
            "server_url": "http://localhost:8000",
            "api_key": "",
            "device_id": "watercam-test",
            "timeout_s": 2,
            "retry_attempts": 1,
            "retry_backoff_s": 0,
            "fallback_to_lora": False,
            "downlink_poll_interval_s": 60,
            "max_queue_depth": 400,
            "max_queue_age_days": 7,
        },
    }
    p = tmp_path / "runtime_config.json"
    p.write_text(json.dumps(cfg))
    return str(p)
