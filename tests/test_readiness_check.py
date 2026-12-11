"""tools/readiness_check.py: the read-only deployment readiness report, on a fake unit."""
import datetime
import json
import time
import os
import subprocess
import sys

import pytest

from tools import node_version, readiness_check as rc
from tools.lora_handler_concurrent import LoRaHandler
from tools import lora_daemon

real_check_system_files = rc.check_system_files

ATI = "MultiTech mDot\nFirmware: 4.1.5-wc2610-sw9\nLibrary: 4.1.33"


class FakeRunner:
    def __init__(self, enabled=(), active=("lora_daemon.service", "segformer_daemon.service", "systemd-resolved"),
                 quectel="no\niot.1nce.net", throttled="0x0", storage="persistent", wittypi=None,
                 tailscale=None, ts_prefs=None, timezone="America/New_York"):
        self.enabled, self.active, self.quectel, self.throttled = set(enabled), set(active), quectel, throttled
        self.storage = storage
        self.timezone = timezone
        self.tailscale = tailscale if tailscale is not None else dict(TS_OK)
        self.ts_prefs = ts_prefs if ts_prefs is not None else {"RunSSH": True}
        # Witty Pi registers as a deployed unit has them (None = the read fails)
        self.wittypi = {7: 0, 17: 1, 21: 70, 41: 0, 47: 10}
        self.wittypi.update(wittypi or {})
        self.calls = []

    def __call__(self, argv, timeout=30):
        self.calls.append(list(argv))
        out, rc_ = "", 0
        if argv[:2] == ["systemctl", "is-enabled"]:
            out = "enabled" if argv[2] in self.enabled else "disabled"
        elif argv[:2] == ["systemctl", "is-active"]:
            out = "active" if argv[2] in self.active else "inactive"
        elif argv[:3] == ["tailscale", "status", "--json"]:
            out, rc_ = (json.dumps(self.tailscale), 0) if self.tailscale != "missing" else ("", 127)
        elif argv[:3] == ["tailscale", "debug", "prefs"]:
            out = json.dumps(self.ts_prefs)
        elif argv[0] == "nmcli" and "gsm.apn" in " ".join(argv):
            out, rc_ = (self.quectel, 0) if self.quectel is not None else ("", 10)
        elif argv[0] == "nmcli":
            out = "site:802-11-wireless\nQuectel:gsm"
        elif argv[0] == "systemd-analyze":
            out = f"[Journal]\nStorage=volatile\n# zz\n[Journal]\nStorage={self.storage}\n"
        elif argv[0].endswith("i2cget"):
            v = self.wittypi.get(int(argv[-1]))
            out, rc_ = (f"0x{v:02x}", 0) if v is not None else ("", 1)
        elif argv[:3] == ["timedatectl", "show", "-p"]:
            out, rc_ = (self.timezone + "\n", 0) if self.timezone else ("", 1)
        elif argv[0] == "vcgencmd":
            out = f"throttled={self.throttled}"
        return subprocess.CompletedProcess(argv, rc_, out, "")


def _in_days(n):
    t = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=n)
    return t.strftime("%Y-%m-%dT%H:%M:%S.123456789Z")


TS_OK = {"BackendState": "Running", "Self": {"KeyExpiry": _in_days(300)}}

SERVICES = {"max-awake.timer", "watercam-firewall.service", "rtc-early-clock.service",
            "wittypi-next-wake.service", "wittypi-boot-mark.service", "remote-debug.path"}


@pytest.fixture
def unit(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    (repo / "output").mkdir(parents=True)
    (repo / "config").mkdir()
    (repo / "config/camera_calibration.json").write_text("{}")
    (repo / "output/ticktalk_main.pickle").write_bytes(b"pickle")
    import hashlib
    (repo / "output/ticktalk_main.pickle.sha256").write_text(hashlib.sha256(b"pickle").hexdigest() + "\n")
    cfg = {"ip_upload": {"enabled": True, "server_url": "http://server:8000", "api_key": "k", "device_id": "watercam-999"},
           "hold_awake": True}
    (repo / "runtime_config.json").write_text(json.dumps(cfg))
    (repo / "unit_config_UFO999.json").write_text(json.dumps(
        {"imu_calibration_file": "/home/pi/SU-WaterCam/bno055_calibration.json", "imu_magnetic_declination_deg": -12.0}))
    (repo / "bno055_calibration.json").write_text(json.dumps(
        {"node_id": "ufo-999", "components": {"gyro": {"x": 1}, "accel": {"x": 1}, "mag": {"x": 1}}}))
    cap = repo / "images" / "20261118-120000"
    cap.mkdir(parents=True)
    (cap / "capture_status.json").write_text(json.dumps({"nir_filter": "ok"}))
    root = tmp_path / "root"
    (root / "home/pi/wittypi").mkdir(parents=True)
    (root / "home/pi/segformer_type_pool").mkdir(parents=True)
    (root / "home/pi/segformer_type_pool/type_pool_b0_dyn_meta.onnx").write_bytes(b"m")
    (root / "etc").mkdir()
    (root / "etc/resolv.conf").symlink_to("/run/systemd/resolve/stub-resolv.conf")
    (root / "etc/watercam").mkdir()
    (root / "etc/watercam/timezone").write_text("America/New_York\n")
    monkeypatch.setattr(rc, "ROOT", str(root))
    monkeypatch.setattr(node_version, "software_version", lambda use_cache=True: {
        "describe": "v2026.11.0", "release": (2026, 11, 0), "ahead": 0, "dirty": False, "commit": "2af2c09a"})
    # the real installer would compare this machine's /etc: test it in its own file
    def system_files_match(ctx):
        return [rc.Check("system files", "pass", "all match the release")]
    monkeypatch.setattr(rc, "CHECKS", [system_files_match if c is rc.check_system_files else c for c in rc.CHECKS])
    monkeypatch.setattr(node_version, "model_info", lambda path=None: {"name": "m.onnx", "sha256": "ab" * 32, "bands": 5})
    return repo, root


def make(unit, stage="bench", transport="cellular", mdot=None, **runner):
    repo, _ = unit
    info = mdot or {"ati": ATI, "wdog": "20,0,0", "silence": "60", "cproc": "1", "fsb": "1", "njs": "0", "error": None}

    def daemon(action):
        if action == "mdot_info":
            return info
        return False
    runner.setdefault("enabled", SERVICES)
    return rc.Context(stage=stage, transport=transport, offline=True, run=FakeRunner(**runner),
                      daemon=daemon, repo=str(repo))


def by_name(checks, name):
    found = [c for c in checks if c.name == name]
    assert found, [c.name for c in checks]
    return found[0]


def test_a_ready_bench_unit_has_no_fail(unit):
    checks = rc.run_checks(make(unit))
    assert [c for c in checks if c.status == "fail"] == []
    assert by_name(checks, "mdot_firmware").status == "pass"
    assert by_name(checks, "IMU calibration").status == "pass"


def test_banned_mdot_build_fails_unless_accepted(unit):
    ctx = make(unit, mdot={"ati": "Firmware: 4.1.5-wc2610-sw7", "wdog": "20,0,0", "error": None})
    assert by_name(rc.run_checks(ctx), "mdot_firmware").status == "fail"
    accepted = by_name(rc.run_checks(ctx, accept={"mdot_firmware"}), "mdot_firmware")
    assert accepted.status == "info" and accepted.detail.startswith("ACCEPTED")


def test_watchdog_test_value_and_off(unit):
    ctx = make(unit, mdot={"ati": ATI, "wdog": "2,0,0", "error": None})
    assert by_name(rc.run_checks(ctx), "mDot watchdog").status == "warn"
    ctx = make(unit, stage="deployed", mdot={"ati": ATI, "wdog": "0,0,0", "error": None})
    assert by_name(rc.run_checks(ctx), "mDot watchdog").status == "fail"


def test_old_daemon_without_mdot_info_is_a_warning(unit):
    ctx = make(unit)
    ctx._daemon = lambda action: (_ for _ in ()).throw(RuntimeError("Unknown action: 'mdot_info'"))
    c = by_name(rc.run_checks(ctx), "mDot")
    assert c.status == "warn" and "mdot_info" in c.detail


def test_placeholder_and_missing_calibration(unit):
    repo, _ = unit
    (repo / "bno055_calibration.json").write_text(json.dumps({"node_id": "copied-from-006 PLACEHOLDER",
                                                              "timestamp": "2026-10-24"}))
    checks = rc.run_checks(make(unit))
    assert by_name(checks, "IMU calibration").status == "warn"          # old format
    assert by_name(checks, "IMU calibration source").status == "warn"
    os.remove(repo / "bno055_calibration.json")
    assert by_name(rc.run_checks(make(unit, stage="deployed")), "IMU calibration").status == "fail"


def test_zero_declination_and_no_unit_config(unit):
    repo, _ = unit
    (repo / "unit_config_UFO999.json").write_text(json.dumps({"imu_magnetic_declination_deg": 0.0}))
    assert by_name(rc.run_checks(make(unit)), "magnetic declination").status == "warn"
    os.remove(repo / "unit_config_UFO999.json")
    assert by_name(rc.run_checks(make(unit)), "unit config").status == "fail"


def test_deployed_stage_wants_the_unit_armed(unit):
    checks = rc.run_checks(make(unit, stage="deployed"))
    assert by_name(checks, "hold awake").status == "fail"
    assert by_name(checks, "ticktalk").status == "fail"
    assert by_name(checks, "Witty Pi schedule").status == "fail"
    repo, root = unit
    cfg = json.loads((repo / "runtime_config.json").read_text())
    cfg["hold_awake"] = False
    (repo / "runtime_config.json").write_text(json.dumps(cfg))
    (root / "home/pi/wittypi/schedule.wpi").write_text("BEGIN")
    checks = rc.run_checks(make(unit, stage="deployed",
                                enabled=SERVICES | {"ticktalk.service", "wittypi-recovery.service"}))
    assert [c.name for c in checks if c.status == "fail"] == []


def test_cellular_profile_must_be_on_demand(unit):
    assert by_name(rc.run_checks(make(unit, quectel="yes\niot.1nce.net")), "cellular profile").status == "fail"
    assert by_name(rc.run_checks(make(unit, quectel=None)), "cellular profile").status == "fail"
    assert by_name(rc.run_checks(make(unit, transport="lora", quectel=None)), "cellular profile").status == "info"


def test_cellular_mtu(unit):
    assert by_name(rc.run_checks(make(unit, quectel="no\niot.1nce.net\n1460")), "cellular MTU").status == "pass"
    assert by_name(rc.run_checks(make(unit, quectel="no\niot.1nce.net\nauto")), "cellular MTU").status == "warn"
    for outside in ("1500", "1461", "1359"):
        c = by_name(rc.run_checks(make(unit, quectel=f"no\niot.1nce.net\n{outside}")), "cellular MTU")
        assert c.status == "warn" and "outside 1360-1460" in c.detail, outside
    assert by_name(rc.run_checks(make(unit, quectel="no\niot.1nce.net\n1360")), "cellular MTU").status == "pass"
    assert by_name(rc.run_checks(make(unit, transport="lora", quectel="no\niot.1nce.net\n1500")),
                   "cellular MTU").status == "info"
    assert by_name(rc.run_checks(make(unit, transport="lora", quectel="no\niot.1nce.net\n0")),
                   "cellular MTU").status == "info"


def test_cellular_site_needs_ip_upload(unit):
    repo, _ = unit
    (repo / "runtime_config.json").write_text(json.dumps({"ip_upload": {"enabled": False}}))
    assert by_name(rc.run_checks(make(unit)), "IP upload").status == "fail"


def test_stuck_nir_filter_fails(unit):
    repo, _ = unit
    (repo / "images/20261118-120000/capture_status.json").write_text(json.dumps({"nir_filter": "not_switching"}))
    assert by_name(rc.run_checks(make(unit)), "IR-cut filter").status == "fail"


def test_under_voltage_since_boot_warns(unit):
    assert by_name(rc.run_checks(make(unit, throttled="0x50000")), "power flags").status == "warn"


def test_nothing_mutating_is_run(unit):
    ctx = make(unit, stage="deployed")
    rc.run_checks(ctx)
    for argv in ctx.run.calls:
        line = " ".join(argv)
        assert not any(w in line for w in ("enable ", "start", "stop", "modify", "connection up", "AT+")), line


def test_a_broken_check_doesnt_hide_the_rest(unit, monkeypatch):
    def boom(ctx):
        raise ValueError("bad")
    monkeypatch.setattr(rc, "CHECKS", [boom, rc.check_power])
    checks = rc.run_checks(make(unit))
    assert checks[0].status == "warn" and "bad" in checks[0].detail and len(checks) > 1


def test_json_and_exit_codes(unit, capsys):
    assert rc.main(["--json"], ctx=make(unit)) == 0
    out = json.loads(capsys.readouterr().out)
    assert {"name", "status", "detail", "fix"} <= set(out["checks"][0])
    assert rc.main([], ctx=make(unit, throttled="0x50000")) == 0
    assert rc.main(["--strict"], ctx=make(unit, throttled="0x50000")) == 1
    assert rc.main([], ctx=make(unit, stage="deployed")) == 1


def test_mdot_info_reads_without_setting():
    sent = []

    def query(cmd, timeout, done):
        sent.append(cmd)
        if cmd == b"ATI\r\n":
            return ["ATI", "MultiTech mDot", "Firmware: 4.1.5-wc2610-sw9", "OK"]
        if cmd == b"AT+WDOG?\r\n":
            return ["AT+WDOG?", "20,3,0", "OK"]
        return ["ERROR"]
    h = LoRaHandler.__new__(LoRaHandler)
    h._at_query = query
    info = h.mdot_info()
    assert info["ati"] == "MultiTech mDot\nFirmware: 4.1.5-wc2610-sw9" and info["wdog"] == "20,3,0"
    assert info["silence"] == "ERROR"
    assert all(c.endswith(b"?\r\n") or c == b"ATI\r\n" for c in sent)
    assert b"ATZ\r\n" not in sent
    assert lora_daemon.ACTIONS["mdot_info"] is lora_daemon._do_mdot_info


def test_journal_in_ram_warns_on_the_bench_and_fails_deployed(unit):
    assert by_name(rc.run_checks(make(unit)), "journal").status == "pass"
    assert by_name(rc.run_checks(make(unit, storage="volatile")), "journal").status == "warn"
    assert by_name(rc.run_checks(make(unit, stage="deployed", storage="volatile")), "journal").status == "fail"


def test_a_broken_check_fails_at_the_deployed_stage(unit, monkeypatch):
    def boom(ctx):
        raise ValueError("bad")
    monkeypatch.setattr(rc, "CHECKS", [boom])
    assert rc.run_checks(make(unit, stage="deployed"))[0].status == "fail"


def test_unreadable_mdot_fails_at_the_deployed_stage(unit):
    ctx = make(unit, stage="deployed", mdot={"error": "LoRa daemon: timed out"})
    c = by_name(rc.run_checks(ctx), "mDot")
    assert c.status == "fail" and "timed out" in c.detail


@pytest.mark.parametrize("wdog,status,text", [(None, "warn", "timed out"), ("ERROR", "warn", "not supported"),
                                              ("garbage", "warn", "unreadable")])
def test_watchdog_replies(unit, wdog, status, text):
    info = {"ati": ATI, "wdog": wdog, "silence": "60", "fsb": "1", "njs": "1", "error": None}
    c = by_name(rc.run_checks(make(unit, mdot=info)), "mDot watchdog")
    assert c.status == status and text in c.detail


def test_daemon_error_is_not_reported_as_not_joined(unit):
    ctx = make(unit, transport="lora", mdot={"error": "LoRa daemon: connection refused"})
    c = by_name(rc.run_checks(ctx), "LoRa session")
    assert "unknown" in c.detail and "refused" in c.detail and "not joined" not in c.detail


def test_joined_read_from_njs(unit):
    info = {"ati": ATI, "wdog": "20,0,0", "njs": "0", "error": None}
    assert "not joined" in by_name(rc.run_checks(make(unit, transport="lora", mdot=info)), "LoRa session").detail


def test_install_warnings_are_shown(unit, monkeypatch):
    # stand in for tools/install_system.py
    import types
    from dataclasses import dataclass

    @dataclass
    class Action:
        kind: str
        target: str
        detail: str
        pending: bool = False

    class Fake:
        def __init__(self, **kw):
            self.actions = [Action("warn", "max-awake.timer", "not enabled: held")]

        def plan(self):
            pass
    mod = types.ModuleType("tools.install_system")
    mod.Installer = Fake
    monkeypatch.setitem(sys.modules, "tools.install_system", mod)
    import tools
    monkeypatch.setattr(tools, "install_system", mod, raising=False)
    checks = real_check_system_files(make(unit))
    assert checks[0].status == "pass" and any("held" in c.detail and c.status == "warn" for c in checks)


def test_unknown_accept_name_is_an_error(unit, capsys):
    assert rc.main(["--accept", "mdot_firmwear"], ctx=make(unit)) == 2
    assert "no check named mdot_firmwear" in capsys.readouterr().err


def test_accepted_check_has_no_fix_line(unit):
    info = {"ati": "Firmware: 4.1.5-wc2610-sw7", "wdog": "20,0,0", "njs": "1", "error": None}
    c = by_name(rc.run_checks(make(unit, mdot=info), accept={"mdot_firmware"}), "mdot_firmware")
    assert c.status == "info" and c.fix == ""


def test_old_nir_verdict_warns(unit):
    repo, _ = unit
    f = repo / "images/20261118-120000/capture_status.json"
    old = time.time() - 40 * 86400
    os.utime(f, (old, old))
    assert by_name(rc.run_checks(make(unit)), "IR-cut filter").status == "warn"


def test_mdot_info_timeout_and_partial_replies_are_no_answer():
    replies = {b"ATI\r\n": ["ATI", "MultiTech mDot"],          # cut off before OK
               b"AT+WDOG?\r\n": [],                              # timed out
               b"AT+SILENCE?\r\n": ["AT+SILENCE?", "ERROR"]}     # unknown command
    h = LoRaHandler.__new__(LoRaHandler)
    h._at_query = lambda cmd, timeout, done: replies.get(cmd, [cmd.decode().strip(), "1", "OK"])
    info = h.mdot_info()
    assert info["ati"] is None and info["wdog"] is None and info["silence"] == "ERROR" and info["fsb"] == "1"


# ── Witty Pi settings and recovery boot ───────────────────────────────────────

def test_wittypi_settings_pass_when_as_deployed(unit):
    assert by_name(rc.run_checks(make(unit)), "Witty Pi settings").status == "pass"


def test_default_on_off_fails_and_a_delay_off_warns(unit):
    checks = rc.run_checks(make(unit, wittypi={17: 0, 47: 0}))
    assert by_name(checks, "Witty Pi Default ON").status == "fail"
    assert by_name(checks, "Witty Pi Default ON delay (s)").status == "warn"
    assert not [c for c in checks if c.name == "Witty Pi settings"]


def test_ignore_power_mode_set_fails_and_other_power_mode_warns(unit):
    checks = rc.run_checks(make(unit, wittypi={41: 1, 7: 1}))
    assert by_name(checks, "Witty Pi ignore power mode").status == "fail"
    assert by_name(checks, "Witty Pi power mode").status == "warn"


def test_unreadable_wittypi_warns_and_reads_with_the_full_path(unit):
    ctx = make(unit, wittypi={17: None, 21: None, 41: None, 47: None})
    checks = rc.run_checks(ctx)
    assert by_name(checks, "Witty Pi settings").status == "warn"
    # i2cget is in /usr/sbin, not on pi's PATH in an ssh session
    assert all(c[0] == "/usr/sbin/i2cget" for c in ctx.run.calls if c[0].endswith("i2cget"))


def test_recovery_boot_off_fails_once_deployed(unit):
    repo, root = unit
    cfg = json.loads((repo / "runtime_config.json").read_text())
    cfg["hold_awake"] = False
    (repo / "runtime_config.json").write_text(json.dumps(cfg))
    (root / "home/pi/wittypi/schedule.wpi").write_text("BEGIN")
    checks = rc.run_checks(make(unit, stage="deployed", enabled=SERVICES | {"ticktalk.service"}))
    assert by_name(checks, "wittypi-recovery").status == "fail"
    assert by_name(rc.run_checks(make(unit, stage="deployed", enabled=SERVICES | {"ticktalk.service"}),
                                 accept=("wittypi-recovery",)), "wittypi-recovery").status == "info"


def test_unreadable_default_on_fails_once_deployed(unit):
    checks = rc.run_checks(make(unit, stage="deployed", wittypi={17: None, 21: None, 41: None, 47: None}))
    assert by_name(checks, "Witty Pi settings").status == "fail"
    checks = rc.run_checks(make(unit, stage="deployed", wittypi={17: None}))
    assert by_name(checks, "Witty Pi Default ON").status == "fail"


@pytest.fixture(autouse=True)
def _no_i2c_retry_pause(monkeypatch):
    from tools import wittypi_settings
    monkeypatch.setattr(wittypi_settings, "READ_PAUSE_S", 0)


def test_power_mode_reported_even_when_the_settings_cant_be_read(unit):
    checks = rc.run_checks(make(unit, wittypi={7: 1, 17: None, 21: None, 41: None, 47: None}))
    assert by_name(checks, "Witty Pi power mode").status == "warn"
    assert by_name(checks, "Witty Pi settings").status == "warn"


def test_a_failed_i2c_read_is_retried(unit):
    from tools import wittypi_settings as wps
    answers = iter([subprocess.CompletedProcess([], 1, "", "busy"), subprocess.CompletedProcess([], 0, "0x01\n", "")])
    assert wps.read_register(17, lambda argv: next(answers)) == 1


def _fake_installer(monkeypatch, actions):
    import types
    mod = types.ModuleType("tools.install_system")

    class Fake:
        def __init__(self, **kw):
            self.actions = actions

        def plan(self):
            pass
    mod.Installer = Fake
    monkeypatch.setitem(sys.modules, "tools.install_system", mod)
    import tools
    monkeypatch.setattr(tools, "install_system", mod, raising=False)


def _action(target, detail, pending=True):
    from types import SimpleNamespace
    return SimpleNamespace(kind="copy", target=target, detail=detail, pending=pending)


def test_unreadable_system_file_warns_and_is_not_a_difference(unit, monkeypatch):
    # pi can't read /etc/polkit-1/rules.d (#356): "could not check", not "differs"
    unreadable = "unreadable here (run with sudo to compare)"
    _fake_installer(monkeypatch, [_action("/etc/polkit-1/rules.d/50-x.rules", unreadable),
                                  _action("/etc/other.conf", "content differs", pending=False)])
    checks = real_check_system_files(make(unit))
    assert [(c.name, c.status) for c in checks] == [("system files (not read)", "warn")]
    assert "could not check 1" in checks[0].detail and "differ" not in checks[0].detail


def test_real_difference_still_fails_beside_an_unreadable_file(unit, monkeypatch):
    _fake_installer(monkeypatch, [_action("/etc/polkit-1/rules.d/50-x.rules", "unreadable here (run with sudo to compare)"),
                                  _action("/etc/other.conf", "content differs")])
    checks = {c.name: c for c in real_check_system_files(make(unit))}
    assert checks["system files"].status == "fail" and "1 differ: other.conf" in checks["system files"].detail
    assert checks["system files (not read)"].status == "warn"


# --- installation-day checks: bench leftovers, DNS, Tailscale -----------------------------------

def test_no_shutdown_leftovers_pass_and_each_fail_case(unit):
    repo, root = unit
    cfg = json.loads((repo / "runtime_config.json").read_text())
    cfg["hold_awake"] = False
    (repo / "runtime_config.json").write_text(json.dumps(cfg))
    assert by_name(rc.run_checks(make(unit, stage="deployed")), "no-shutdown leftovers").status == "pass"
    # hold_awake in runtime_config.json
    cfg["hold_awake"] = True
    (repo / "runtime_config.json").write_text(json.dumps(cfg))
    c = by_name(rc.run_checks(make(unit, stage="deployed")), "no-shutdown leftovers")
    assert c.status == "fail" and "hold_awake" in c.detail
    assert by_name(rc.run_checks(make(unit)), "no-shutdown leftovers").status == "warn"   # bench: intended
    cfg["hold_awake"] = False
    (repo / "runtime_config.json").write_text(json.dumps(cfg))
    # the old flag file, then the drop-in
    for path in (rc.HOLD_FLAG, rc.NO_SHUTDOWN_DROPIN):
        f = root / path.lstrip("/")
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("")
        c = by_name(rc.run_checks(make(unit, stage="deployed")), "no-shutdown leftovers")
        assert c.status == "fail" and path in c.detail
        f.unlink()


# DNS and Tailscale can still be fixed on the bench: WARN there, FAIL once deployed
BAD = {"bench": "warn", "deployed": "fail"}


@pytest.mark.parametrize("stage", rc.STAGES)
def test_resolved_must_be_active_and_resolv_conf_the_stub(unit, stage):
    repo, root = unit
    ok = rc.run_checks(make(unit, stage=stage))
    assert by_name(ok, "systemd-resolved").status == "pass" and by_name(ok, "resolv.conf").status == "pass"
    down = rc.run_checks(make(unit, stage=stage, active=("lora_daemon.service", "segformer_daemon.service")))
    assert by_name(down, "systemd-resolved").status == BAD[stage]
    resolv = root / "etc/resolv.conf"
    resolv.unlink()
    resolv.write_text("nameserver 127.0.0.53\noptions edns0\n")           # a copy of the stub address is accepted
    assert by_name(rc.run_checks(make(unit, stage=stage)), "resolv.conf").status == "pass"
    resolv.write_text("nameserver 192.168.1.1\n")
    assert by_name(rc.run_checks(make(unit, stage=stage)), "resolv.conf").status == BAD[stage]
    resolv.unlink()
    assert by_name(rc.run_checks(make(unit, stage=stage)), "resolv.conf").status == BAD[stage]
    resolv.symlink_to("/run/NetworkManager/no-stub-resolv.conf")
    assert by_name(rc.run_checks(make(unit, stage=stage)), "resolv.conf").status == BAD[stage]


@pytest.mark.parametrize("stage", rc.STAGES)
def test_tailscale_running_ssh_and_key_expiry(unit, stage):
    ok = rc.run_checks(make(unit, stage=stage))
    for n in ("tailscale", "tailscale SSH", "tailscale key expiry"):
        assert by_name(ok, n).status == "pass", n
    stopped = rc.run_checks(make(unit, stage=stage, tailscale={"BackendState": "Stopped", "Self": {}}))
    assert by_name(stopped, "tailscale").status == BAD[stage]
    no_ssh = rc.run_checks(make(unit, stage=stage, ts_prefs={"RunSSH": False}))
    assert by_name(no_ssh, "tailscale SSH").status == BAD[stage]
    soon = rc.run_checks(make(unit, stage=stage, tailscale={"BackendState": "Running", "Self": {"KeyExpiry": _in_days(100)}}))
    assert by_name(soon, "tailscale key expiry").status == BAD[stage]
    never = rc.run_checks(make(unit, stage=stage, tailscale={"BackendState": "Running", "Self": {"KeyExpiry": None}}))
    assert by_name(never, "tailscale key expiry").status == "pass"
    absent = rc.run_checks(make(unit, stage=stage, tailscale={"BackendState": "Running", "Self": {}}))
    assert by_name(absent, "tailscale key expiry").status == "pass"


@pytest.mark.parametrize("stage", rc.STAGES)
def test_tailscale_missing_or_hanging_fails_without_raising(unit, stage):
    missing = rc.run_checks(make(unit, stage=stage, tailscale="missing"))
    assert by_name(missing, "tailscale").status == BAD[stage]
    ctx = make(unit, stage=stage)

    def hang(argv, timeout=30):
        raise subprocess.TimeoutExpired(argv, timeout)
    ctx.run = hang
    assert by_name(rc.check_tailscale(ctx), "tailscale").status == BAD[stage]


def test_the_wittypi_boot_mark_service_must_be_enabled(unit):
    # recovery_boot and the graph-load shutdown tell this boot's Witty Pi log lines by its mark
    assert by_name(rc.run_checks(make(unit)), "wittypi-boot-mark.service").status == "pass"
    off = rc.run_checks(make(unit, enabled=SERVICES - {"wittypi-boot-mark.service"}))
    assert by_name(off, "wittypi-boot-mark.service").status == "fail"


# ── time zone: reported, never changed ──

def test_time_zone_matching_the_wanted_zone_passes(unit):
    c = by_name(rc.run_checks(make(unit, stage="deployed")), "time zone")
    assert c.status == "pass" and "America/New_York" in c.detail


def test_time_zone_mismatch_fails_on_the_bench_too(unit):
    c = by_name(rc.run_checks(make(unit, timezone="Etc/UTC")), "time zone")
    assert c.status == "fail" and "wanted zone is America/New_York" in c.detail
    assert "--step timezone" in c.fix


def test_no_wanted_zone_passes_on_the_new_york_default(unit):
    _, root = unit
    (root / "etc/watercam/timezone").unlink()
    c = by_name(rc.run_checks(make(unit, stage="deployed")), "time zone")
    assert c.status == "pass" and "no wanted zone set" in c.detail and "default America/New_York" in c.detail


def test_no_wanted_zone_off_the_default_warns_but_never_fails(unit):
    _, root = unit
    (root / "etc/watercam/timezone").unlink()
    for stage in ("bench", "deployed"):
        c = by_name(rc.run_checks(make(unit, stage=stage, timezone="Etc/UTC")), "time zone")
        assert c.status == "warn" and "not the default America/New_York" in c.detail
        assert "--step timezone" in c.fix


def test_no_wanted_zone_and_an_unreadable_zone_is_not_a_pass(unit):
    _, root = unit
    (root / "etc/watercam/timezone").unlink()
    c = by_name(rc.run_checks(make(unit, stage="deployed", timezone="")), "time zone")
    assert c.status == "fail" and "not set" in c.detail


def test_an_unreadable_zone_is_not_a_pass(unit):
    assert by_name(rc.run_checks(make(unit, stage="deployed", timezone="")), "time zone").status == "fail"


def test_the_readiness_check_never_sets_the_zone(unit):
    ctx = make(unit, timezone="Etc/UTC")
    rc.run_checks(ctx)
    assert not [a for a in ctx.run.calls if a[:1] == ["timedatectl"] and "show" not in a]
