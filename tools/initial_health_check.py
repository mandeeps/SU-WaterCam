#!/home/pi/SU-WaterCam/venv/bin/python

"""
Initial system health check for SU-WaterCam

Runs once at startup to validate:
- CPU temperature
- WittyPi input/battery/internal voltages
- GPS location availability
- IMU orientation availability

It also prints WARN lines (they don't change the exit code) for setup mistakes:
- on a unit with an mDot: GPIO5 (the mDot's "Pi is on" line) not driven high
  (`gpio=5=op,dh` in config.txt), or a Witty Pi L3V7 (firmware ID 0x37), whose
  daemon reconfigures GPIO5;
- `remote-debug.timer` or `remote-debug.path` not enabled.

On any failure, sends a LoRa packet describing the failed checks.

This script is intended to be invoked manually or from a systemd unit/boot script
before the main application loop. It prints each check and any failure reasons,
and exits 0 on success, 1 on failure (after attempting to send the LoRa alert,
unless --no-alert is given).
"""

from typing import Dict, Any, List
import math
import os
import sys

# Run as `python tools/initial_health_check.py`, Python puts tools/ on sys.path, not the
# repo root, so every `from tools.x import` below would fail and read as "unavailable".
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def read_cpu_temperature_c() -> float:
    """Return CPU temperature in Celsius, or math.nan if unavailable."""
    try:
        import subprocess
        result = subprocess.run(['vcgencmd', 'measure_temp'], capture_output=True, text=True, timeout=5)
        if result.returncode == 0:
            temp_str = result.stdout.strip()
            # Expected format: temp=45.2'C
            value = float(temp_str.split('=')[1].split("'")[0])
            return value
    except Exception:
        pass
    return math.nan


def read_wittypi_voltages() -> Dict[str, float]:
    """Return voltages from WittyPi or empty dict if unavailable."""
    try:
        from tools.wittypi_control import get_data
        temperature_c, battery_voltage_v, internal_voltage_v, internal_current_a = get_data()
        readings = {
            'wittypi_temperature_c': temperature_c,
            'wittypi_battery_voltage_v': battery_voltage_v,
            'wittypi_internal_voltage_v': internal_voltage_v,
            'wittypi_internal_current_a': internal_current_a,
        }
        # A reading the board didn't give (None) is left out, not reported as 0
        return {k: float(v) for k, v in readings.items() if v is not None}
    except Exception:
        return {}


def read_gps_location(window_s: float = 120) -> Dict[str, Any]:
    """A live GPS lat/lon/alt dict if one can be had, else empty dict.

    The modem (and its GPS) is on USB, which is off unless something holds it
    (tools/usb_power.py). With it off, this opens a GPS window as a wake would
    (tools/gps_window.py): USB on, up to `window_s` for a live fix, USB off again.
    A fix found then is saved as the cached fix too.
    """
    try:
        import os
        from tools import get_gps
        if not os.path.exists(get_gps.GNSS_DEVICE):
            from tools import gps_window
            print(f"GPS: modem off; powering it for up to {window_s:.0f} s for a live fix...", flush=True)
            if not gps_window.run_window(["health check"], timeout_s=window_s):
                return {}
            loc, _ = get_gps.get_location_with_retry(use_cache=True)
            return loc if isinstance(loc, dict) else {}
        gps = get_gps.get_lat_lon_alt()
        return gps if isinstance(gps, dict) else {}
    except Exception:
        return {}


def read_imu_orientation() -> Dict[str, Any]:
    """Return IMU orientation dict if available, else empty dict."""
    try:
        from tools.bno055_imu import get_orientation
        orientation = get_orientation()
        return orientation if isinstance(orientation, dict) else {}
    except Exception:
        return {}


def evaluate_health(
    cpu_temp_c: float,
    wittypi: Dict[str, float],
    gps: Dict[str, Any],
    imu: Dict[str, Any]
) -> Dict[str, Any]:
    """Compare readings against defaults and return status and reasons."""
    failures: List[str] = []

    # Thresholds (conservative defaults)
    max_cpu_temp_c = 80.0
    # Only the Witty Pi's OUTPUT (wittypi_internal_voltage_v, what the Pi gets) is
    # judged: below 4.7 V the Pi has little headroom over its under-voltage threshold
    # (about 4.63 V). The INPUT reading (wittypi_battery_voltage_v) reads 0.4-0.5 V
    # low on several boards (005 on wall power: 4.49 in, 4.82 out; 006 on a 5.1 V
    # feed: 4.49-4.55 in, 4.94 out; output can't exceed input on this path), so it
    # is reported but never fails the check.
    min_internal_voltage_v = 4.7

    # CPU temp
    if math.isnan(cpu_temp_c):
        failures.append('cpu_temp_unavailable')
    elif cpu_temp_c > max_cpu_temp_c:
        failures.append(f'cpu_temp_high_{cpu_temp_c:.1f}C')

    # WittyPi voltages
    # witty_pi_4 returns None for a reading it can't get, so those keys are missing;
    # no readings at all means the board didn't answer
    if not wittypi:
        failures.append('wittypi_unavailable')
    else:
        iv = wittypi.get('wittypi_internal_voltage_v', math.nan)
        if math.isnan(iv):
            failures.append('internal_voltage_unavailable')
        elif iv < min_internal_voltage_v:
            failures.append(f'internal_voltage_low_{iv:.2f}V')

    # GPS
    if not gps:
        failures.append('gps_unavailable')
    else:
        lat = gps.get('gps_lat') or gps.get('lat') or gps.get('latitude')
        lon = gps.get('gps_lon') or gps.get('lon') or gps.get('longitude')
        if lat is None or lon is None:
            failures.append('gps_invalid')

    # IMU
    if not imu:
        failures.append('imu_unavailable')

    status = 'fail' if failures else 'ok'
    return {
        'status': status,
        'failures': failures,
        'readings': {
            'cpu_temp_c': cpu_temp_c if not math.isnan(cpu_temp_c) else None,
            **({} if not wittypi else wittypi),
            **({} if not gps else gps),
            **({} if not imu else imu),
        }
    }


CONFIG_TXT_PATHS = ('/boot/firmware/config.txt', '/boot/config.txt')
WITTYPI_FW_L3V7 = 0x37   # Witty Pi 4 L3V7: its daemon reconfigures GPIO5


def has_mdot(config_paths=CONFIG_TXT_PATHS) -> bool:
    """A unit with an mDot has the uart5 overlay on (handhelds don't)."""
    for path in config_paths:
        try:
            with open(path) as f:
                for line in f:
                    if line.split('#', 1)[0].strip().startswith('dtoverlay=uart5'):
                        return True
            return False
        except OSError:
            continue
    return False


def parse_pinctrl(output: str) -> Dict[str, str]:
    """Function and pin level from `pinctrl get 5`: '5: op -- pu | hi // GPIO5 = output'
    (as on trixie, where a driven output shows its drive as --) gives
    {'func': 'op', 'level': 'hi'}; {} when it isn't that form."""
    left, sep, right = output.partition('|')
    parts, level = left.split(), right.split()[:1]
    if not sep or len(parts) < 2 or not parts[0].rstrip(':').isdigit() or not level:
        return {}
    return {'func': parts[1], 'level': level[0]}


def read_gpio5() -> Dict[str, str]:
    try:
        import subprocess
        r = subprocess.run(['pinctrl', 'get', '5'], capture_output=True, text=True, timeout=5)
        return parse_pinctrl(r.stdout) if r.returncode == 0 else {}
    except Exception:
        return {}


def read_wittypi_firmware_id():
    """The Witty Pi's firmware ID (I2C 0x08, register 0), or None."""
    try:
        from tools.powerlog import i2c
        return i2c(0)
    except Exception:
        return None


def remote_debug_timer_enabled() -> bool:
    """remote-debug.timer and remote-debug.path are both enabled (the path unit starts
    a LoRa-requested session at once; without it the timer takes up to 30 s)."""
    try:
        import subprocess
        r = subprocess.run(['systemctl', 'is-enabled', 'remote-debug.timer', 'remote-debug.path'],
                           capture_output=True, text=True, timeout=10)
        return r.stdout.split() == ['enabled', 'enabled']
    except Exception:
        return False


def ip_server_untrusted() -> bool:
    """True when IP upload has a server configured that readings won't be sent to:
    not https and not a tailnet address (tools/transmit_ip.trusted_server)."""
    try:
        from tools.transmit_ip import _DEFAULT_CONFIG_PATH, _load_ip_config, trusted_server
        cfg = _load_ip_config(_DEFAULT_CONFIG_PATH)
        url = cfg.get('server_url')
        return bool(url) and not trusted_server(url)
    except Exception:
        return False


def setup_warnings(mdot: bool, gpio5: Dict[str, str], wittypi_fw, timer_enabled: bool,
                   untrusted_server: bool = False) -> List[str]:
    """Setup mistakes that don't stop a cycle but lose remote start or remote access."""
    warnings: List[str] = []
    if mdot:
        if gpio5.get('func') != 'op' or gpio5.get('level') != 'hi':
            got = f"{gpio5.get('func')} {gpio5.get('level')}" if gpio5 else 'unreadable'
            warnings.append(f'gpio5_not_driven_high ({got}; add gpio=5=op,dh to config.txt)')
        if wittypi_fw == WITTYPI_FW_L3V7:
            warnings.append('wittypi_l3v7_daemon_reconfigures_gpio5 (firmware ID 0x37)')
    if not timer_enabled:
        warnings.append('remote_debug_timer_not_enabled (systemctl enable --now remote-debug.timer remote-debug.path)')
    if untrusted_server:
        warnings.append('ip_server_untrusted (server_url is neither https nor a tailnet address, '
                        'or Tailscale is down: IP readings stay queued)')
    return warnings


def send_lora_alert() -> bool:
    """Transmit a minimal LoRa alert signalling health-check failure.

    Sends timestamp, emergency_status=1, and health_status=0.
    Failure details (failures list, readings) are NOT transmitted —
    the LoRa encoder only encodes known fields, and failure details
    would exceed the LoRa payload size limit.
    """
    try:
        import time
        from tools.lora_handler_concurrent import get_lora_handler
        handler = get_lora_handler()
        handler.queue_transmit({
            'timestamp': int(time.time()),
            'emergency_status': 1,
            'health_status': 0,
        })
        handler.process_transmit_queue()
        return True
    except Exception:
        return False


def format_report(result: Dict[str, Any]) -> str:
    """Human-readable summary: status, each failure, then every reading."""
    lines = [f"Health check: {result['status'].upper()}"]
    lines += [f"  FAIL  {f}" for f in result['failures']]
    for key, value in result['readings'].items():
        lines.append(f"  {key:28s} {value}")
    return "\n".join(lines)


def software_report() -> str:
    """Which release and model this node runs (not a pass/fail check)."""
    try:
        from tools.node_version import model_info, software_version
        version, model = software_version(use_cache=False), model_info()
    except Exception as e:   # noqa: BLE001 - informational only
        return f"  software: unavailable ({e})"
    return (f"  {'software':28s} {version['describe'] if version else 'unknown'}\n"
            f"  {'segmentation model':28s} "
            + (f"{model['name']} ({model['sha256'][:8]})" if model else "unknown (segformer_daemon not running?)"))


EXIT_GPS_ONLY = 3
GPS_FAILURES = ('gps_unavailable', 'gps_invalid')


def gps_only(failures) -> bool:
    """True when every failure is about the GPS position (no fix yet, or no position in it)."""
    return bool(failures) and all(f in GPS_FAILURES for f in failures)


def main(argv=None) -> int:
    import argparse
    parser = argparse.ArgumentParser(description=__doc__.strip().splitlines()[0])
    parser.add_argument('--no-alert', action='store_true',
                        help="don't send the LoRa alert on failure (bench runs)")
    parser.add_argument('--gps-soft', action='store_true',
                        help=f"exit {EXIT_GPS_ONLY} instead of 1 when GPS is the only failure "
                             "(tools/field_setup.py: no fix yet is normal indoors or from a cold start)")
    args = parser.parse_args(argv)

    cpu_temp_c = read_cpu_temperature_c()
    wittypi = read_wittypi_voltages()
    gps = read_gps_location()
    imu = read_imu_orientation()

    result = evaluate_health(cpu_temp_c, wittypi, gps, imu)
    print(format_report(result), flush=True)
    print(software_report(), flush=True)
    mdot = has_mdot()
    for w in setup_warnings(mdot, read_gpio5() if mdot else {},
                            read_wittypi_firmware_id() if mdot else None,
                            remote_debug_timer_enabled(), ip_server_untrusted()):
        print(f"  WARN  {w}", flush=True)

    if result['status'] == 'fail':
        if args.gps_soft and gps_only(result['failures']):
            return EXIT_GPS_ONLY
        if not args.no_alert:
            sent = send_lora_alert()
            print(f"LoRa alert {'queued' if sent else 'could not be sent'}")
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())


