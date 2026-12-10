"""tools/held_capture.sh with stand-ins for systemctl, systemd-run and journalctl:
each run starts from iteration_count 0, and --ip takes LoRa away for the wake."""
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "tools" / "held_capture.sh"

# systemctl: services' states in $STATE/<name>; "start ticktalk" plays a wake
# (one capture, the config and lora_daemon's state as the wake saw them, the
# journal, USB powered for the modem and the shutdown, both through the
# stand-in doas).
SYSTEMCTL = r"""#!/bin/bash
echo "systemctl $*" >> "$STATE/calls.log"
case "$1" in
  is-active) svc=${@: -1}; [ "$(cat "$STATE/$svc" 2>/dev/null)" = active ]; exit $? ;;
  stop) echo inactive > "$STATE/${@: -1}" ;;
  start)
    svc=${@: -1}
    if [ "$svc" = ticktalk ]; then
      cp "$WATERCAM_REPO/runtime_config.json" "$STATE/wake_config.json"
      cat "$STATE/lora_daemon" > "$STATE/wake_lora_daemon" 2>/dev/null
      # What else touches the config during the wake (the wake itself, a command)
      [ -n "$WAKE_EDIT" ] && "$WATERCAM_REPO/venv/bin/python" -c "$WAKE_EDIT" "$WATERCAM_REPO/runtime_config.json"
      mkdir -p "$WATERCAM_REPO/images/20261112-213015"
      printf '%s\n' "$WAKE_JOURNAL" > "$STATE/journal"
      # A real wake writes its schedule and arms the next start-up, as on 005
      echo "BEGIN 2026-11-13 08:00:00 (written by the wake)" > "$HELD_CAPTURE_WITTYPI_DIR/schedule.wpi"
      echo "14 08:00:00" > "$HELD_CAPTURE_WITTYPI_DIR/.startup"
      PATH="$HELD_CAPTURE_RUN_DIR/bin:$PATH" doas /usr/sbin/uhubctl -l 2 -a on
      if [ -n "$WAKE_STEPS_CLOCK" ]; then
        # A wake that runs a few seconds and steps the clock a day forward early on (#419)
        echo active > "$STATE/ticktalk"
        ( sleep 1; touch "$STATE/clock_stepped"; sleep 2; PATH="$HELD_CAPTURE_RUN_DIR/bin:$PATH" doas /usr/sbin/shutdown -h now
          echo inactive > "$STATE/ticktalk" ) &
      else
        PATH="$HELD_CAPTURE_RUN_DIR/bin:$PATH" doas /usr/sbin/shutdown -h now
      fi
    else
      echo active > "$STATE/$svc"
    fi ;;
esac
exit 0
"""
SYSTEMD_RUN = r"""#!/bin/bash
# systemd-run --wait -q -p User=pi -p Environment=PATH=... CMD...: run CMD with that PATH
path=$PATH
while [ $# -gt 0 ]; do
  case "$1" in
    -p) case "$2" in Environment=PATH=*) path=${2#Environment=PATH=} ;; esac; shift 2 ;;
    -*) shift ;;
    *) break ;;
  esac
done
PATH="$path" "$@"
"""
# The Witty Pi's utilities.sh: the alarms kept in files beside it
UTILITIES = r"""
get_startup_time() { cat ./.startup 2>/dev/null || echo "00 00:00:00"; }
get_shutdown_time() { cat ./.shutdown 2>/dev/null || echo "00 00:00:00"; }
set_startup_time() { printf '%02d %02d:%02d:%02d\n' "$1" "$2" "$3" "$4" > ./.startup; }
set_shutdown_time() { printf '%02d %02d:%02d:%02d\n' "$1" "$2" "$3" "$4" > ./.shutdown; }
clear_startup_time() { echo "00 00:00:00" > ./.startup; }
clear_shutdown_time() { echo "00 00:00:00" > ./.shutdown; }
"""
# The real doas: records what reached it
REAL_DOAS = r"""#!/bin/bash
echo "$*" >> "$STATE/real_doas.log"
exit 0
"""
JOURNALCTL = r"""#!/bin/bash
echo "journalctl $*" >> "$STATE/journalctl.log"
case "$*" in
  *--show-cursor*) [ -n "$NO_CURSOR" ] || echo "-- cursor: s=abc;i=7" ;;
  *"-u ticktalk"*) cat "$STATE/journal" 2>/dev/null ;;
esac
exit 0
"""
# date, a day ahead once the wake has stepped the clock
DATE = r"""#!/bin/bash
[ -f "$STATE/clock_stepped" ] && exec "$REAL_DATE" -d "@$(( $("$REAL_DATE" +%s) + 86400 ))" "$@"
exec "$REAL_DATE" "$@"
"""


@pytest.fixture
def held(tmp_path):
    repo = tmp_path / "repo"
    (repo / "venv" / "bin").mkdir(parents=True)
    (repo / "venv" / "bin" / "python").symlink_to(sys.executable)
    (repo / "data").mkdir()
    (repo / "images").mkdir()
    state = tmp_path / "state"
    state.mkdir()
    wittypi = tmp_path / "wittypi"
    wittypi.mkdir()
    (wittypi / "utilities.sh").write_text(UTILITIES)
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    for name, text in (("systemctl", SYSTEMCTL), ("systemd-run", SYSTEMD_RUN), ("journalctl", JOURNALCTL), ("real-doas", REAL_DOAS), ("date", DATE)):
        (bin_ / name).write_text(text)
        (bin_ / name).chmod(0o755)
    config = {"iteration_count": 3, "shutdown_iteration_limit": 2,
              "ip_upload": {"enabled": False, "server_url": "https://x"}}

    def run(*args, lora="active", journal="", config=config, wake_edit="", steps_clock=False, no_cursor=False):
        cfg = repo / "runtime_config.json"
        cfg.write_text(json.dumps(config))
        cfg.chmod(0o600)
        (state / "lora_daemon").write_text(lora)
        (state / "ticktalk").write_text("inactive")
        out = tmp_path / "out"
        env = {**os.environ, "PATH": f"{bin_}:{os.environ['PATH']}", "STATE": str(state),
               "WATERCAM_REPO": str(repo), "WAKE_JOURNAL": journal, "WAKE_EDIT": wake_edit,
               "WAKE_STEPS_CLOCK": "1" if steps_clock else "", "NO_CURSOR": "1" if no_cursor else "",
               "REAL_DATE": shutil.which("date"),
               "HELD_CAPTURE_RUN_DIR": str(tmp_path / "run"),
               "HELD_CAPTURE_DROPIN": str(tmp_path / "dropin" / "zz-test.conf"),
               "HELD_CAPTURE_LORA_HEALTH": str(tmp_path / "lora-health.json"),
               "HELD_CAPTURE_SETTLE_S": "0", "HELD_CAPTURE_WITTYPI_DIR": str(wittypi),
               "HELD_CAPTURE_REAL_DOAS": str(bin_ / "real-doas")}
        r = subprocess.run(["bash", str(SCRIPT), *args, str(out)], env=env, capture_output=True,
                           text=True, timeout=60)

        def read(p):
            return p.read_text() if p.exists() else ""
        return {"rc": r.returncode, "result": json.loads(read(out / "result.json") or "{}"),
                "log": read(out / "runner.log"), "calls": read(state / "calls.log"),
                "wake_config": json.loads(read(state / "wake_config.json") or "{}"),
                "wake_lora": read(state / "wake_lora_daemon").strip(), "lora_after": read(state / "lora_daemon").strip(),
                "config_after": json.loads(cfg.read_text()), "mode_after": cfg.stat().st_mode & 0o777,
                "captures": read(out / "captures.txt").split(), "doas": read(out / "doas.log"),
                "real_doas": read(state / "real_doas.log"),
                "run_dir_left": (tmp_path / "run").exists(), "dropin_left": (tmp_path / "dropin" / "zz-test.conf").exists(),
                "health_cache": tmp_path / "lora-health.json"}
    run.state = state
    run.wittypi = wittypi
    run.out = tmp_path / "out"
    return run


def test_each_run_starts_from_iteration_zero_and_restores_the_config(held):
    r = held()
    assert r["result"]["status"] == "done" and r["result"]["mode"] == "lora"
    assert r["wake_config"]["iteration_count"] == 0           # was 3: one capture only, before
    assert r["wake_config"]["ip_upload"]["enabled"] is False  # untouched without --ip
    assert r["config_after"]["iteration_count"] == 3          # the original is back
    assert r["mode_after"] == 0o600                           # written in place: mode kept
    assert "probe" in r["doas"] and "shutdown -h now" in r["doas"]
    assert len(r["captures"]) == 1
    assert not r["run_dir_left"] and not r["dropin_left"]


def test_only_power_off_is_intercepted(held):
    # USB power (cellular modem, GPS) must reach the real doas, or a held wake
    # can't bring cellular up ("No suitable device found" on 008, 2026-11-18)
    r = held("--ip", config={"iteration_count": 3, "shutdown_iteration_limit": 2,
                             "ip_upload": {"enabled": True, "server_url": "https://x"}},
             journal="IP uplink OK: 26 channels sent (attempt 1)")
    assert "passed through: /usr/sbin/uhubctl -l 2 -a on" in r["doas"]
    assert r["real_doas"].split("\n")[0] == "/usr/sbin/uhubctl -l 2 -a on"
    assert "intercepted: /usr/sbin/shutdown -h now" in r["doas"]
    assert "shutdown" not in r["real_doas"] and "probe" not in r["real_doas"]


def test_a_lora_run_leaves_lora_daemon_alone(held):
    r = held()
    assert "lora_daemon" not in r["calls"] and r["wake_lora"] == "active"


def test_ip_takes_lora_away_for_the_wake_and_gives_it_back(held):
    r = held("--ip", journal="✅ IP uplink OK: 12 channels sent")
    assert r["result"]["status"] == "done" and r["result"]["mode"] == "ip"
    assert r["wake_lora"] == "inactive"                       # LoRa off while the wake ran
    assert r["wake_config"]["ip_upload"]["enabled"] is True
    assert r["wake_config"]["iteration_count"] == 0
    assert r["lora_after"] == "active"                        # started again
    assert r["config_after"]["ip_upload"]["enabled"] is False
    assert "IP uploads delivered: 1" in r["log"]
    assert not r["health_cache"].exists()


def test_ip_clears_a_cached_healthy_link(held, tmp_path):
    # A healthy assessment from earlier in the boot would keep the wake on LoRa
    (tmp_path / "lora-health.json").write_text('{"result": {"healthy": true}}')
    r = held("--ip", journal="✅ IP uplink OK")
    assert not r["health_cache"].exists() and r["result"]["status"] == "done"


def test_ip_without_an_ip_upload_fails(held):
    r = held("--ip", journal="📡 IP uplink disabled")
    assert r["result"]["status"] == "error"
    assert "no IP upload" in r["result"]["reason"]
    assert r["lora_after"] == "active"


def test_ip_does_not_start_a_lora_daemon_that_was_off(held):
    r = held("--ip", lora="inactive", journal="✅ IP uplink OK")
    assert r["lora_after"] == "inactive" and "start lora_daemon" not in r["calls"]


def test_bad_arguments_and_an_unwritable_config(held):
    assert held("--lora")["rc"] == 2
    r = held(config=None)          # "null": not a settings object
    assert r["result"]["status"] == "error" and "test settings" in r["result"]["reason"]
    assert "start --no-block ticktalk" not in r["calls"]


# ── the Witty Pi schedule and alarms the wake set are put back ───────────────

def _wp(held, name):
    p = held.wittypi / name
    return p.read_text().strip() if p.exists() else None


def test_no_schedule_before_none_after_and_the_alarm_cleared(held):
    r = held()
    assert r["result"]["status"] == "done"
    assert not (held.wittypi / "schedule.wpi").exists()            # there was none: removed
    assert "written by the wake" in (held.out / "schedule.wpi.from-wake").read_text()
    assert _wp(held, ".startup") == "00 00:00:00"                   # the wake's 14 08:00:00 cleared
    assert "alarms set back: startup 00 00:00:00, shutdown 00 00:00:00" in r["log"]


def test_an_existing_schedule_and_alarms_are_put_back(held):
    (held.wittypi / "schedule.wpi").write_text("BEGIN the bench's own\n")
    (held.wittypi / ".startup").write_text("09 07:05:00\n")
    (held.wittypi / ".shutdown").write_text("09 07:15:30\n")
    r = held()
    assert (held.wittypi / "schedule.wpi").read_text() == "BEGIN the bench's own\n"
    assert "written by the wake" in (held.out / "schedule.wpi.from-wake").read_text()
    assert _wp(held, ".startup") == "09 07:05:00" and _wp(held, ".shutdown") == "09 07:15:30"


def test_keep_schedule_leaves_what_the_wake_set(held):
    r = held("--keep-schedule")
    assert r["result"]["status"] == "done"
    assert "written by the wake" in (held.wittypi / "schedule.wpi").read_text()
    assert _wp(held, ".startup") == "14 08:00:00"
    assert not (held.out / "schedule.wpi.from-wake").exists()


def test_unreadable_alarms_are_left_alone_but_the_schedule_is_put_back(held):
    (held.wittypi / "utilities.sh").write_text("get_startup_time() { echo garbage; }\n")
    r = held()
    assert "could not read the Witty Pi alarms" in r["log"]
    assert not (held.wittypi / "schedule.wpi").exists()
    assert "alarms set back" not in r["log"]


# ── the config: only the test's settings go back, under the lock (#401) ──────

# Edits the config the way a writer in tools/ does (config_io.locked + write_json)
EDIT = """
import sys
sys.path.insert(0, %r)
import config_io
path = sys.argv[1]
with config_io.locked(path):
    cfg = config_io.read_json(path)
%s
    config_io.write_json(path, cfg)
""" % (str(ROOT / "tools"), "{}")


def _edit(*lines):
    return EDIT.replace("{}", "\n".join("    " + line for line in lines))


def test_a_setting_a_command_changed_during_the_run_is_kept(held):
    r = held("--ip", journal="✅ IP uplink OK", wake_edit=_edit(
        'cfg["iteration_count"] = 2',                       # the wake counts its captures
        'cfg["iteration_boot_id"] = "this-boot"',
        'cfg["ip_upload"]["cellular_data_cap_mb"] = 80',    # 1C 9C raised the cap
        'cfg["shutdown_iteration_limit"] = 4'))             # a settings downlink
    assert r["result"]["status"] == "done"
    after = r["config_after"]
    assert after["iteration_count"] == 3 and "iteration_boot_id" not in after   # as before
    assert after["ip_upload"]["enabled"] is False                               # as before
    assert after["ip_upload"]["cellular_data_cap_mb"] == 80                     # kept
    assert after["ip_upload"]["server_url"] == "https://x"
    assert after["shutdown_iteration_limit"] == 4                               # kept
    assert "kept ip_upload.cellular_data_cap_mb" in r["log"]
    assert "kept shutdown_iteration_limit" in r["log"]
    assert "kept iteration" not in r["log"]          # the test's own settings aren't news
    assert r["mode_after"] == 0o600


def test_without_changes_the_config_comes_back_as_it_was(held):
    config = {"iteration_count": 5, "iteration_boot_id": "old", "x": [1, 2]}
    r = held("--ip", journal="✅ IP uplink OK", config=config)
    assert r["wake_config"]["ip_upload"] == {"enabled": True}
    assert r["config_after"] == config             # the ip_upload the test made is gone
    assert "kept" not in r["log"]


def test_a_failed_run_exits_1_and_a_good_one_0(held):
    assert held(config=None)["rc"] == 1      # first: later runs leave a .bak it would recover from
    assert held()["rc"] == 0
    assert held("--ip", journal="📡 IP uplink disabled")["rc"] == 1


def test_the_restore_waits_for_the_lock_and_gives_up_without_writing(tmp_path):
    sys.path.insert(0, str(ROOT / "tools"))
    import config_io
    import held_capture_config as hc
    cfg = tmp_path / "runtime_config.json"
    cfg.write_text(json.dumps({"iteration_count": 3}))
    out = tmp_path / "out"
    out.mkdir()
    assert hc.main(["apply", str(cfg), "lora", str(out)]) == 0
    assert json.loads(cfg.read_text())["iteration_count"] == 0
    with config_io.locked(str(cfg)):
        with pytest.raises(config_io.ConfigLockTimeout):
            hc.restore(str(cfg), str(out), lock_timeout_s=0.2)
        assert json.loads(cfg.read_text())["iteration_count"] == 0     # not written unlocked
    assert hc.restore(str(cfg), str(out)) == 0
    assert json.loads(cfg.read_text())["iteration_count"] == 3


def test_apply_gives_up_on_a_held_lock(tmp_path, monkeypatch):
    sys.path.insert(0, str(ROOT / "tools"))
    import config_io
    import held_capture_config as hc
    monkeypatch.setattr(config_io, "LOCK_TIMEOUT_S", 0.2)
    cfg = tmp_path / "runtime_config.json"
    cfg.write_text(json.dumps({"iteration_count": 3}))
    with config_io.locked(str(cfg)):
        assert hc.main(["apply", str(cfg), "ip", str(tmp_path)]) == 1
    assert json.loads(cfg.read_text()) == {"iteration_count": 3}
    assert not (tmp_path / "runtime_config.json.orig").exists()   # so finish() restores nothing


def test_as_root_the_lock_file_goes_to_the_config_owner(tmp_path, monkeypatch):
    sys.path.insert(0, str(ROOT / "tools"))
    import held_capture_config as hc
    cfg = tmp_path / "runtime_config.json"
    cfg.write_text("{}")
    calls = []
    monkeypatch.setattr(hc.os, "geteuid", lambda: 0)
    real_fstat = os.fstat

    def fstat(fd):              # the lock file as root would have made it
        st = real_fstat(fd)
        return os.stat_result((st.st_mode, st.st_ino, st.st_dev, st.st_nlink, 0, 0, *st[6:]))
    monkeypatch.setattr(hc.os, "fstat", fstat)
    monkeypatch.setattr(hc.os, "fchown", lambda fd, uid, gid: calls.append((uid, gid)))
    hc._own_lock_file(str(cfg))
    assert (tmp_path / "runtime_config.json.lock").exists()
    assert calls == [(cfg.stat().st_uid, cfg.stat().st_gid)]


def _hc():
    sys.path.insert(0, str(ROOT / "tools"))
    import held_capture_config
    return held_capture_config


def test_an_unreadable_config_at_the_end_gets_the_whole_original(tmp_path):
    hc = _hc()
    cfg = tmp_path / "runtime_config.json"
    cfg.write_text(json.dumps({"iteration_count": 3, "a": 1}))
    assert hc.apply(str(cfg), "lora", str(tmp_path)) == 0
    for p in (cfg, tmp_path / "runtime_config.json.bak"):
        p.write_text("{broken")
    assert hc.restore(str(cfg), str(tmp_path)) == 0
    assert json.loads(cfg.read_text()) == {"iteration_count": 3, "a": 1}


def test_ip_with_a_null_ip_upload_is_refused(tmp_path):
    hc = _hc()
    cfg = tmp_path / "runtime_config.json"
    cfg.write_text(json.dumps({"ip_upload": None}))
    assert hc.apply(str(cfg), "ip", str(tmp_path)) == 1
    assert json.loads(cfg.read_text()) == {"ip_upload": None}


def test_a_reused_out_dir_never_restores_an_older_run(tmp_path, monkeypatch):
    hc = _hc()
    import config_io
    cfg = tmp_path / "runtime_config.json"
    (tmp_path / "runtime_config.json.orig").write_text(json.dumps({"iteration_count": 99}))
    cfg.write_text(json.dumps({"iteration_count": 3}))
    monkeypatch.setattr(config_io, "LOCK_TIMEOUT_S", 0.2)
    with config_io.locked(str(cfg)):
        assert hc.main(["apply", str(cfg), "lora", str(tmp_path)]) == 1
    assert not (tmp_path / "runtime_config.json.orig").exists()


def test_a_wake_that_steps_the_clock_a_day_is_not_cut_short(held):
    # The cap counts seconds since boot: by the wall clock the wake ran a day (005, 12-10)
    r = held("--ip", journal="IP uplink OK: 25 channels sent", steps_clock=True)
    assert r["result"]["status"] == "done", r["log"]
    assert "still running" not in r["log"]


def test_the_wake_journal_is_read_by_cursor_not_by_wall_clock(held):
    r = held("--ip", journal="IP uplink OK: 25 channels sent")
    calls = (held.state / "journalctl.log").read_text()
    assert "journalctl -u ticktalk --after-cursor s=abc;i=7" in calls
    assert "--since" not in calls


def test_without_a_cursor_the_journal_falls_back_to_since(held):
    r = held("--ip", journal="IP uplink OK: 25 channels sent", no_cursor=True)
    assert "journalctl -u ticktalk --since" in (held.state / "journalctl.log").read_text()
    assert r["result"]["status"] == "done"
