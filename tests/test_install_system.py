"""tools/install_system.py: installing a release's system files, against a fake root.

Every destination goes under a temporary directory (install_system.ROOT) and every
command through a fake runner, so nothing here touches the machine running the tests.
"""
import json
import os
import subprocess
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from tools import install_system as ins  # noqa: E402

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
MUTATING = ("enable", "disable", "restart", "daemon-reload", "systemd-run", "udevadm", "runuser",
            "fetch", "checkout", "pip", "modify", "mask")


class FakeRunner:
    """Answers systemctl/dpkg/ip like a node; remembers what was enabled."""

    def __init__(self, enabled=(), doas_ok=True, route="default via 10.0.0.1 dev wlan0", gsm_mtu="auto"):
        self.calls = []
        self.gsm_mtu = gsm_mtu  # the Quectel profile's gsm.mtu; None: no such profile
        self.enabled = set(enabled)
        self.masked = set()
        self.doas_ok = doas_ok
        self.route = route
        self.inactive = {f"{ins.FIREWALL_ROLLBACK_UNIT}.timer"}
        self.nft_ok = True
        self.fail = set()      # commands (joined) that fail

    def __call__(self, argv, timeout=120):
        self.calls.append(list(argv))
        out, rc = "", 0
        if " ".join(argv) in self.fail:
            return subprocess.CompletedProcess(argv, 1, "", "failed")
        if argv[0] == "systemd-run":
            self.inactive.discard(f"{ins.FIREWALL_ROLLBACK_UNIT}.timer")
        elif argv[:2] == ["systemctl", "stop"] and argv[2] == f"{ins.FIREWALL_ROLLBACK_UNIT}.timer":
            self.inactive.add(argv[2])
        elif argv[:2] == ["systemctl", "disable"]:
            self.enabled.discard(argv[-1])
        elif argv[:2] == ["nft", "-c"]:
            rc = 0 if self.nft_ok else 1
        if argv[:2] == ["systemctl", "is-enabled"]:
            out = ("masked" if argv[2] in self.masked
                   else "enabled" if argv[2] in self.enabled else "disabled")
        elif argv[:2] == ["systemctl", "mask"]:
            self.masked.add(argv[-1])
        elif argv[:2] == ["systemctl", "enable"]:
            self.enabled.add(argv[-1])
        elif argv[0] == "dpkg-query":
            out = "\n".join(f"{p} installed" for p in ins.PACKAGES)
        elif argv[:2] == ["doas", "-C"]:
            rc = 0 if self.doas_ok else 1
        elif argv[:2] == ["ip", "route"]:
            out = self.route
        elif argv[:2] == ["systemctl", "is-active"]:
            out = "inactive" if argv[2] in self.inactive else "active"
        elif argv[0] == "nmcli" and "gsm.mtu" in argv:
            if self.gsm_mtu is None:
                return subprocess.CompletedProcess(argv, 10, "", "Error: no such connection profile.")
            if self.gsm_mtu == "NM down":
                return subprocess.CompletedProcess(argv, 8, "", "Error: NetworkManager is not running.")
            if argv[1:3] == ["connection", "modify"]:
                self.gsm_mtu = argv[-1]
            else:
                out = self.gsm_mtu + "\n"
        return subprocess.CompletedProcess(argv, rc, out, "" if rc == 0 else "syntax error")

    def mutating(self):
        return [c for c in self.calls if any(m in " ".join(c) for m in MUTATING)
                and c[:2] != ["systemctl", "is-enabled"]]


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setattr(ins, "ROOT", str(tmp_path))
    monkeypatch.setattr(ins, "REPO", REPO)
    (tmp_path / "etc/default").mkdir(parents=True)
    (tmp_path / "etc/default/gpsd").write_text('START_DAEMON="true"\nDEVICES="/dev/ttyUSB1"\n')
    (tmp_path / "etc/default/tailscaled").write_text('# Set the port\nPORT="41641"\n\n# Extra flags\nFLAGS=""\n')
    (tmp_path / "etc/systemd/journald.conf.d").mkdir(parents=True)
    (tmp_path / "etc/systemd/journald.conf.d/zz-watercam-journal.conf").write_text("old\n")
    return tmp_path


def files_under(path):
    return sorted(os.path.relpath(os.path.join(d, f), path) for d, _, fs in os.walk(path) for f in fs)


def plan(run, **kw):
    inst = ins.Installer(repo=REPO, run=run, backup_stamp="T", **kw)
    inst.plan()
    return inst


def by_target(inst, target):
    return [a for a in inst.actions if a.target == target]


def test_manifest_sources_exist():
    for item in ins.MANIFEST:
        assert os.path.isfile(os.path.join(REPO, item.src)), item.src
    for src, _ in ins.JOURNALD_CHOICES.values():
        assert os.path.isfile(os.path.join(REPO, src)), src


def test_manifest_destinations_unique():
    dests = [i.dest for i in ins.MANIFEST]
    assert len(dests) == len(set(dests))


def test_dry_run_changes_nothing(root):
    before = {f: (root / f).read_bytes() for f in files_under(root)}
    run = FakeRunner()
    inst = plan(run)
    assert any(a.pending for a in inst.actions)
    assert {f: (root / f).read_bytes() for f in files_under(root)} == before
    assert run.mutating() == []


def test_apply_installs_then_nothing_left(root):
    run = FakeRunner(enabled={"ticktalk.service"})
    inst = plan(run)
    assert inst.apply()
    unit = root / "etc/systemd/system/lora_daemon.service"
    assert unit.read_bytes() == open(os.path.join(REPO, "config/lora_daemon.service"), "rb").read()
    assert oct((root / "usr/local/sbin/watercam-set-clock").stat().st_mode & 0o777) == "0o755"
    assert 'DEVICES=""' in (root / "etc/default/gpsd").read_text()
    # the replaced journal drop-in and gpsd defaults were backed up
    assert (root / "var/backups/watercam/T/etc/default/gpsd").read_text().endswith('"/dev/ttyUSB1"\n')
    assert (root / "var/backups/watercam/T/etc/systemd/journald.conf.d/zz-watercam-journal.conf").exists()
    assert ins.confirm_firewall(run) == 0
    again = plan(run)
    assert [a.target for a in again.actions if a.pending] == []


def test_powerlog_only_updated_where_installed(root):
    inst = plan(FakeRunner())
    assert by_target(inst, f"{ins.SYSTEMD}/powerlog.service")[0].kind == "info"
    p = root / "etc/systemd/system"
    p.mkdir(parents=True, exist_ok=True)
    (p / "powerlog.service").write_text("old")
    assert by_target(plan(FakeRunner()), f"{ins.SYSTEMD}/powerlog.service")[0].pending


def test_bad_doas_conf_is_not_installed(root):
    (root / "etc/doas.conf").write_text("permit nopass :pi as root cmd /old\n")
    run = FakeRunner(doas_ok=False)
    inst = plan(run)
    assert not inst.apply()
    assert (root / "etc/doas.conf").read_text() == "permit nopass :pi as root cmd /old\n"
    act = by_target(inst, "/etc/doas.conf")[0]
    assert act.status == "failed" and "doas -C" in act.error
    # independent steps still ran
    assert (root / "etc/systemd/system/ticktalk.service").exists()


def test_retired_units_removed(root):
    d = root / "etc/systemd/system/watercam-cellular-usage.service.d"
    d.mkdir(parents=True)
    (d / "standalone.conf").write_text("x")
    (root / "etc/systemd/system/usb-power-on.timer").write_text("x")
    run = FakeRunner()
    inst = plan(run)
    inst.apply()
    assert not d.exists() and not (root / "etc/systemd/system/usb-power-on.timer").exists()
    assert ["systemctl", "disable", "--now", "usb-power-on.timer"] in run.calls
    assert (root / "var/backups/watercam/T/etc/systemd/system/usb-power-on.timer").exists()


def test_deployment_units_never_enabled(root):
    run = FakeRunner()
    plan(run).apply()
    for unit in ins.DEPLOYMENT_UNITS:
        assert not any(c[:2] == ["systemctl", "enable"] and c[-1] == unit for c in run.calls)


def test_max_awake_held_back_on_an_unheld_bench_unit(root):
    run = FakeRunner()   # ticktalk disabled, no hold
    inst = plan(run)
    act = by_target(inst, "max-awake.timer")[0]
    assert act.kind == "warn" and not act.pending
    (root / "etc/watercam").mkdir(parents=True)
    (root / "etc/watercam/hold-awake").write_text("")
    assert by_target(plan(FakeRunner()), "max-awake.timer")[0].pending
    assert by_target(plan(FakeRunner(), allow_max_awake=True), "max-awake.timer")[0].pending


def test_firewall_last_with_rollback_armed_first(root):
    run = FakeRunner(enabled={"ticktalk.service"})
    plan(run).apply()
    names = [" ".join(c) for c in run.calls]
    arm = next(i for i, c in enumerate(names) if c.startswith("systemd-run"))
    load = names.index("systemctl restart watercam-firewall.service")
    assert arm < load
    assert load == max(i for i, c in enumerate(names) if "enable" in c or "restart" in c)


def test_firewall_current_means_no_reload(root):
    run = FakeRunner(enabled={"ticktalk.service"})
    plan(run).apply()
    assert ins.confirm_firewall(run) == 0
    run2 = FakeRunner(enabled=run.enabled)
    inst = plan(run2)
    assert not by_target(inst, "watercam-firewall.service")[0].pending


def test_daemons_restart_only_when_their_units_change(root):
    run = FakeRunner(enabled={"ticktalk.service"})
    plan(run).apply()
    assert ["systemctl", "restart", "lora_daemon.service", "segformer_daemon.service"] in run.calls
    run2 = FakeRunner(enabled=run.enabled)
    plan(run2).apply()
    assert ["systemctl", "restart", "lora_daemon.service", "segformer_daemon.service"] not in run2.calls


def test_check_exit_codes(root, capsys):
    assert ins.main(["--check"], run=FakeRunner()) == 3
    assert ins.main(["--dry-run"], run=FakeRunner()) == 0


def test_json_output(root, capsys):
    ins.main(["--json"], run=FakeRunner())
    out = json.loads(capsys.readouterr().out)
    assert out["dry_run"] is True and out["pending"] > 0
    assert {"kind", "target", "detail", "status"} <= set(out["actions"][0])


def test_release_refused_over_cellular(root, capsys):
    run = FakeRunner(route="default via 10.64.0.1 dev wwan0 proto static")
    assert ins.main(["--release", "v9999.1.0", "--apply"], run=run) in (2,)
    assert not any("fetch" in c for c in run.calls)


def test_firewall_stopped_by_a_rollback_is_loaded_again(root):
    run = FakeRunner(enabled={"ticktalk.service"})
    plan(run).apply()
    run2 = FakeRunner(enabled=run.enabled)
    run2.inactive |= {"watercam-firewall.service"}
    act = by_target(plan(run2), "watercam-firewall.service")[0]
    assert act.pending and "load the input firewall" in act.detail


def test_journal_switched_from_ram_to_the_card_by_default(root):
    jd = root / "etc/systemd/journald.conf.d"
    (jd / "zz-watercam-journal.conf").unlink()
    (jd / "journald-volatile.conf").write_text("[Journal]\nStorage=volatile\n")
    run = FakeRunner(enabled={"ticktalk.service"})
    inst = plan(run)
    assert by_target(inst, f"{ins.JOURNALD_DIR}/zz-watercam-journal.conf")[0].pending
    assert by_target(inst, f"{ins.JOURNALD_DIR}/journald-volatile.conf")[0].kind == "remove"
    assert inst.apply()
    assert "Storage=persistent" in (jd / "zz-watercam-journal.conf").read_text()
    assert not (jd / "journald-volatile.conf").exists()
    assert (root / "var/backups/watercam/T/etc/systemd/journald.conf.d/journald-volatile.conf").exists()
    assert ["systemctl", "restart", "systemd-journald"] in run.calls


def test_volatile_journal_on_request(root):
    jd = root / "etc/systemd/journald.conf.d"
    inst = plan(FakeRunner(enabled={"ticktalk.service"}), volatile_journal=True)
    assert by_target(inst, f"{ins.JOURNALD_DIR}/zz-watercam-journal.conf")[0].kind == "remove"
    assert inst.apply()
    assert "Storage=volatile" in (jd / "journald-volatile.conf").read_text()
    assert not (jd / "zz-watercam-journal.conf").exists()


def test_firewall_on_trial_is_not_enabled_for_boot(root):
    # a reboot before --confirm-firewall must come back without the new rules
    run = FakeRunner(enabled={"ticktalk.service", "watercam-firewall.service"})
    plan(run).apply()
    assert "watercam-firewall.service" not in run.enabled
    arm = next(c for c in run.calls if c[0] == "systemd-run")
    assert arm[-3:] == ["disable", "--now", "watercam-firewall.service"]
    # a re-run while on trial doesn't re-arm it, it reminds
    act = by_target(plan(run), "watercam-firewall.service")[0]
    assert act.kind == "warn" and not act.pending
    assert ins.confirm_firewall(run) == 0
    assert "watercam-firewall.service" in run.enabled


def test_firewall_rules_rejected_by_nft_are_not_loaded(root):
    run = FakeRunner(enabled={"ticktalk.service"})
    run.nft_ok = False
    inst = plan(run)
    assert not inst.apply()
    assert ["systemctl", "restart", "watercam-firewall.service"] not in run.calls
    assert not any(c[0] == "systemd-run" for c in run.calls)


def test_confirm_reports_a_failed_timer_stop(root, capsys):
    run = FakeRunner()
    run.fail = {f"systemctl stop {ins.FIREWALL_ROLLBACK_UNIT}.timer"}
    assert ins.confirm_firewall(run) == 1
    assert "kept" not in capsys.readouterr().out
    assert ["systemctl", "enable", "watercam-firewall.service"] not in run.calls


def test_check_counts_a_pending_release(root, capsys):
    run = FakeRunner()
    assert ins.main(["--check", "--release", "v9999.1.0"], run=run) == 3
    assert "Nothing to change" not in capsys.readouterr().out


def test_rebuilt_args_never_carry_release():
    a = ins.argparse.Namespace(apply=True, check=False, dry_run=False, allow_cellular=True, allow_max_awake=False,
                               volatile_journal=True, no_restart=False, json=True)
    assert ins.rebuild_args(a) == ["--apply", "--allow-cellular", "--volatile-journal", "--json"]


def test_release_actions_reach_the_new_script(root, capsys, monkeypatch):
    pre = [{"kind": "release", "target": "v1", "detail": "pip install failed", "status": "failed"}]
    monkeypatch.setenv("WATERCAM_INSTALL_PRE", json.dumps(pre))
    assert ins.main(["--json", "--_after-release", "abc"], run=FakeRunner()) == 1
    out = json.loads(capsys.readouterr().out)
    assert any(x["detail"] == "pip install failed" for x in out["actions"])


def test_tailscaled_log_uploads_turned_off_without_a_restart(root):
    run = FakeRunner()
    inst = plan(run)
    assert inst.apply()
    text = (root / "etc/default/tailscaled").read_text()
    assert 'FLAGS="--no-logs-no-support"' in text and 'PORT="41641"' in text and "# Extra flags" in text
    assert (root / "var/backups/watercam/T/etc/default/tailscaled").read_text().endswith('FLAGS=""\n')
    assert not [c for c in run.calls if "tailscaled.service" in c or c[-1:] == ["tailscaled"]]   # never restarted here
    assert not [a for a in plan(run).actions if a.target == ins.TAILSCALED_DEFAULTS and a.pending]


@pytest.mark.parametrize("before, after", [
    ('FLAGS="--verbose=1"\n', 'FLAGS="--verbose=1 --no-logs-no-support"\n'),
    ("FLAGS='--verbose=1'\n", 'FLAGS="--verbose=1 --no-logs-no-support"\n'),
    ('PORT="41641"\n', 'PORT="41641"\nFLAGS="--no-logs-no-support"\n'),
    # an indented FLAGS line still counts (systemd strips the indent): keep its flags
    ('PORT="41641"\n  FLAGS="--verbose=1"\n', 'PORT="41641"\nFLAGS="--verbose=1 --no-logs-no-support"\n'),
    # two FLAGS lines: the last one counts
    ('FLAGS="--no-logs-no-support"\nFLAGS="--verbose=1"\n',
     'FLAGS="--no-logs-no-support"\nFLAGS="--verbose=1 --no-logs-no-support"\n'),
])
def test_tailscaled_flags_kept_or_added(root, before, after):
    (root / "etc/default/tailscaled").write_text(before)
    run = FakeRunner()
    inst = plan(run)
    assert inst.apply()
    assert (root / "etc/default/tailscaled").read_text() == after


def test_tailscaled_flag_already_set_is_left_alone(root):
    (root / "etc/default/tailscaled").write_text('FLAGS="--no-logs-no-support --verbose=1"\n')
    inst = plan(FakeRunner())
    assert [a.pending for a in by_target(inst, ins.TAILSCALED_DEFAULTS)] == [False]


def test_cellular_filter_and_gpsd_reloaded_when_changed(root):
    run = FakeRunner(enabled={"ticktalk.service"})
    plan(run).apply()
    assert ["systemctl", "try-restart", "watercam-cellular-filter.service"] in run.calls
    assert ["systemctl", "try-restart", "gpsd.service"] in run.calls


def test_file_in_an_unreadable_directory_is_not_missing(root, monkeypatch):
    real = os.access
    monkeypatch.setattr(ins.os, "access", lambda p, m: False if p.endswith("rules.d") else real(p, m))
    (root / "etc/polkit-1/rules.d").mkdir(parents=True)
    act = by_target(plan(FakeRunner()), "/etc/polkit-1/rules.d/50-watercam-networkmanager.rules")[0]
    assert "unreadable" in act.detail


class _ReleaseRunner(FakeRunner):
    """Answers the git commands of a release install; the fetched tag object
    carries the name `signed_as`."""

    def __init__(self, signed_as, **kw):
        super().__init__(**kw)
        self.signed_as = signed_as

    def __call__(self, argv, timeout=120):
        if argv[:1] == ["git"]:
            self.calls.append(list(argv))
            args = argv[3:]     # after git -C REPO
            out = ""
            if args == ["rev-parse", "HEAD"]:
                out = "a" * 40
            elif args[:1] == ["cat-file"]:
                out = (f"object {'b' * 40}\ntype commit\ntag {self.signed_as}\n"
                       "tagger Release <r@example.org> 0 +0000\n\nrelease\n")
            return subprocess.CompletedProcess(argv, 0, out, "")
        return super().__call__(argv, timeout)


def test_release_refused_when_the_signed_tag_has_another_name(monkeypatch):
    monkeypatch.setattr(ins, "as_repo_owner", lambda argv: argv)
    run = _ReleaseRunner("v2026.1.0")
    out = []
    with pytest.raises(SystemExit) as e:
        ins.update_release("v2026.12.0", apply=True, allow_cellular=False, run=run, out=out)
    assert e.value.code == 2
    assert not any("checkout" in c for c in run.calls)
    assert out[-1].status == "failed" and "v2026.1.0" in out[-1].detail


def test_release_checked_out_when_the_signed_tag_name_matches(monkeypatch, tmp_path):
    import hashlib
    monkeypatch.setattr(ins, "as_repo_owner", lambda argv: argv)
    monkeypatch.setattr(ins, "REPO", str(tmp_path))
    (tmp_path / "output").mkdir()
    (tmp_path / "output/ticktalk_main.pickle").write_bytes(b"pickle")
    (tmp_path / "output/ticktalk_main.pickle.sha256").write_text(hashlib.sha256(b"pickle").hexdigest() + "\n")
    run = _ReleaseRunner("v2026.12.0")
    out = []
    ins.update_release("v2026.12.0", apply=True, allow_cellular=False, run=run, out=out)
    assert ["checkout", "-q", "refs/tags/v2026.12.0^{commit}"] in [c[3:] for c in run.calls]
    assert out[-1].status == "done"


# ── cellular MTU default (#377, stage 2) ────────────────────────────────────

MTU_TARGET = "NetworkManager connection 'Quectel'"
SET_1420 = ["nmcli", "connection", "modify", "Quectel", "gsm.mtu", "1420"]


@pytest.fixture(autouse=True)
def _default_connection(monkeypatch, request):
    """These tests use the real repo, whose local runtime_config.json may name another connection."""
    if "configured_connection" not in request.node.name:
        monkeypatch.setattr(ins.Installer, "cellular_connection", lambda self: "Quectel")


@pytest.mark.parametrize("auto", ["auto", "0"])
def test_cellular_mtu_automatic_gets_1420(root, auto):
    run = FakeRunner(gsm_mtu=auto)
    inst = plan(run)
    act = by_target(inst, MTU_TARGET)[0]
    assert act.pending and "1420" in act.detail
    assert SET_1420 not in run.calls           # dry run: read only
    assert inst.apply()
    assert SET_1420 in run.calls and run.gsm_mtu == "1420"
    assert not by_target(plan(run), MTU_TARGET)[0].pending   # a second run finds it set


@pytest.mark.parametrize("set_value", ["1460", "1430", "1280"])
def test_cellular_mtu_already_set_at_or_under_the_cap_is_never_changed(root, set_value):
    run = FakeRunner(gsm_mtu=set_value)
    inst = plan(run)
    act = by_target(inst, MTU_TARGET)[0]
    assert not act.pending and set_value in act.detail
    assert inst.apply()
    assert not [c for c in run.calls if c[:3] == ["nmcli", "connection", "modify"]]
    assert run.gsm_mtu == set_value


@pytest.mark.parametrize("set_value", ["1500", "1461"])
def test_cellular_mtu_above_the_cap_is_lowered_to_it(root, set_value):
    run = FakeRunner(gsm_mtu=set_value)
    inst = plan(run)
    act = by_target(inst, MTU_TARGET)[0]
    assert act.pending and "1460" in act.detail
    assert inst.apply()
    assert ["nmcli", "connection", "modify", "Quectel", "gsm.mtu", "1460"] in run.calls and run.gsm_mtu == "1460"
    assert not by_target(plan(run), MTU_TARGET)[0].pending


def test_cellular_mtu_above_the_cap_kept_when_told(root):
    run = FakeRunner(gsm_mtu="1500")
    inst = ins.Installer(run=run, keep_cellular_mtu=True)
    inst.plan_cellular_mtu()
    act = by_target(inst, MTU_TARGET)[0]
    assert act.kind == "warn" and not act.pending and "--keep-cellular-mtu" in act.detail
    assert inst.apply()
    assert not [c for c in run.calls if c[:3] == ["nmcli", "connection", "modify"]]


def test_keep_cellular_mtu_is_handed_to_the_new_release():
    import argparse
    assert "--keep-cellular-mtu" in ins.rebuild_args(argparse.Namespace(keep_cellular_mtu=True))
    assert "--keep-cellular-mtu" not in ins.rebuild_args(argparse.Namespace(keep_cellular_mtu=False))


def test_cellular_mtu_no_profile_or_unreadable_left_alone(root):
    # only nmcli's "no such connection" (exit 10) is info: NetworkManager down is a warning
    for value, kind in ((None, "info"), ("NM down", "warn"), ("garbage", "warn"), ("", "warn")):
        run = FakeRunner(gsm_mtu=value)
        inst = plan(run)
        act = by_target(inst, MTU_TARGET)[0]
        assert act.kind == kind and not act.pending, value
        assert inst.apply()
        assert not [c for c in run.calls if c[:3] == ["nmcli", "connection", "modify"]]


def test_cellular_mtu_uses_the_configured_connection(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    cfg = repo / "runtime_config.json"
    cfg.write_text(json.dumps({"ip_upload": {"cellular_connection": "Cell2"}}))
    assert ins.Installer(repo=str(repo), run=FakeRunner()).cellular_connection() == "Cell2"
    assert ins.Installer(repo=str(tmp_path / "none"), run=FakeRunner()).cellular_connection() == "Quectel"
    # not a usable name: the default, not a crash in subprocess (Runner doesn't catch TypeError)
    for bad in (5, "", "  ", None, ["Quectel"]):
        cfg.write_text(json.dumps({"ip_upload": {"cellular_connection": bad}}))
        assert ins.Installer(repo=str(repo), run=FakeRunner()).cellular_connection() == "Quectel", bad


def test_reboot_targets_are_masked_once(root):
    run = FakeRunner(enabled={"ticktalk.service"})
    inst = plan(run)
    for t in ins.NO_REBOOT_TARGETS:
        (a,) = by_target(inst, t)
        assert a.pending and "mask" in a.detail
    inst.apply()
    assert {tuple(c) for c in run.calls if c[:2] == ["systemctl", "mask"]} == \
        {("systemctl", "mask", t) for t in ins.NO_REBOOT_TARGETS}
    again = plan(run)
    assert [a for a in again.actions if a.target in ins.NO_REBOOT_TARGETS and a.pending] == []


def test_halt_targets_are_never_masked():
    assert not {"poweroff.target", "halt.target", "shutdown.target"} & set(ins.NO_REBOOT_TARGETS)


# ── time zone: reported, never changed ──

def test_time_zone_mismatch_is_a_warning_and_is_never_fixed(root):
    run = FakeRunner()
    (root / "etc/watercam").mkdir(parents=True)
    (root / "etc/watercam/timezone").write_text("America/New_York\n")
    (root / "etc/localtime").symlink_to("/usr/share/zoneinfo/Etc/UTC")
    inst = plan(run)
    [act] = by_target(inst, "time zone")
    assert act.kind == "warn" and "zone Etc/UTC, wanted America/New_York" in act.detail and act.run is None
    assert not [c for c in run.calls if c[:1] == ["timedatectl"] and "show" not in c]


def test_time_zone_as_wanted_or_unset_on_the_default_adds_nothing(root):
    (root / "etc/watercam").mkdir(parents=True)
    (root / "etc/localtime").symlink_to("/usr/share/zoneinfo/America/New_York")
    assert by_target(plan(FakeRunner()), "time zone") == []
    (root / "etc/watercam/timezone").write_text("America/New_York\n")
    assert by_target(plan(FakeRunner()), "time zone") == []


def test_time_zone_unset_off_the_default_warns(root):
    (root / "etc/watercam").mkdir(parents=True)
    (root / "etc/localtime").symlink_to("/usr/share/zoneinfo/Etc/UTC")
    [act] = by_target(plan(FakeRunner()), "time zone")
    assert act.kind == "warn" and "no wanted zone" in act.detail
