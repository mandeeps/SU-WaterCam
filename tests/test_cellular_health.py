"""tools/cellular_health.py: backoff, brownout guard and daily budget for cellular-only wakes."""
import json
from unittest.mock import patch

import pytest

from tools import cellular_health as ch


@pytest.fixture
def boot(monkeypatch):
    b = {"id": "boot-1"}
    monkeypatch.setattr(ch, "_boot", lambda: b["id"])
    return b


def test_clean_state_allows_everything(boot):
    p = ch.policy()
    assert p.try_cellular and p.long_wait and p.warmup and p.reason == ""


def test_failures_count_once_per_wake_and_success_resets(boot):
    ch.record_attempt(False, 90)
    ch.record_attempt(False, 90)          # second iteration of the same wake
    assert ch.policy().long_wait          # one failed wake so far
    boot["id"] = "boot-2"
    ch.record_attempt(False, 90)
    p = ch.policy()
    assert not p.long_wait and not p.warmup and "2 failed" in p.reason
    ch.record_attempt(True, 25)
    assert ch.policy().long_wait


def test_skip_every_other_wake_after_many_failures(boot):
    for i in range(ch.SKIP_AFTER):
        boot["id"] = f"b{i}"
        ch.record_attempt(False, 30)
    decisions = []
    for i in range(4):
        boot["id"] = f"later{i}"
        decisions.append(ch.policy().try_cellular)
        assert ch.policy().try_cellular == decisions[-1]   # same answer within a wake
    assert decisions == [False, True, False, True]


def test_emergency_and_requested_never_skipped(boot):
    for i in range(ch.SKIP_AFTER):
        boot["id"] = f"b{i}"
        ch.record_attempt(False, 30)
    boot["id"] = "now"
    assert ch.policy(emergency=True).try_cellular
    boot["id"] = "now2"
    p = ch.policy(requested=True)
    assert p.try_cellular and not p.long_wait


def test_brownout_this_boot_and_on_the_last_wake(boot):
    p = ch.policy(undervolt=True)
    assert p.try_cellular and not p.warmup and "this boot" in p.reason
    boot["id"] = "boot-2"
    p = ch.policy(undervolt=False)
    assert not p.long_wait and "last wake" in p.reason
    boot["id"] = "boot-3"
    assert ch.policy(undervolt=False).long_wait      # a clean wake in between


def test_note_brownout_carries_to_next_wake(boot):
    ch.policy(undervolt=False)
    ch.note_brownout(undervolt=True)
    boot["id"] = "boot-2"
    assert not ch.policy(undervolt=False).warmup


def test_daily_budget(boot, monkeypatch):
    monkeypatch.setattr(ch, "_daily_budget_s", lambda: 100)
    ch.record_attempt(True, 60)
    ch.record_searching(30)
    assert ch.policy().long_wait
    ch.record_attempt(True, 20)
    p = ch.policy()
    assert p.try_cellular and not p.long_wait and "budget" in p.reason
    monkeypatch.setattr(ch, "_today", lambda: "2099-01-01")
    assert ch.policy().long_wait               # a new day


def test_unreadable_state_still_tries_cellular(boot):
    with open(ch.STATE_PATH, "w") as f:
        f.write("{not json")
    assert ch.policy().try_cellular


def test_undervolt_bits(monkeypatch):
    from types import SimpleNamespace
    monkeypatch.undo()                          # the real reader, with a fake vcgencmd
    for out, want in (("throttled=0x0", False), ("throttled=0x50005", True),
                      ("throttled=0x10000", True), ("throttled=0x80000", False)):
        with patch("subprocess.run", return_value=SimpleNamespace(stdout=out)):
            assert ch.throttled_undervolt() is want


def test_attempt_cut_off_still_counts_and_flags_a_brownout(boot):
    ch.record_start()                      # power cut before record_attempt
    boot["id"] = "boot-2"
    ch.record_start()
    boot["id"] = "boot-3"
    p = ch.policy()
    assert not p.long_wait and "2 failed" in p.reason and "last wake" in p.reason


def test_start_then_success_clears_the_failure(boot):
    ch.record_start()
    ch.record_attempt(True, 25)
    boot["id"] = "boot-2"
    p = ch.policy()
    assert p.long_wait and p.warmup and p.reason == ""


def test_unfinished_warmup_counts_as_brownout_not_failure(boot):
    ch.record_start(count_failure=False)   # warm-up wait cut off
    boot["id"] = "boot-2"
    p = ch.policy()
    assert "last wake" in p.reason and "failed" not in p.reason
    ch.record_start(count_failure=False)
    ch.record_searching(18)                # this one finished
    boot["id"] = "boot-3"
    assert ch.policy().warmup


def test_warmup_does_not_use_up_the_skip_decision(boot):
    for i in range(ch.SKIP_AFTER):
        boot["id"] = f"b{i}"
        ch.record_attempt(False, 30)
    seq = []
    for i in range(4):
        boot["id"] = f"later{i}"
        ch.policy(decide_skip=False)       # warm-up at wake start
        seq.append(ch.policy().try_cellular)
    assert seq == [False, True, False, True]


def test_last_wake_flag_follows_each_upload(boot):
    ch.note_brownout(undervolt=True)       # boot A flagged
    boot["id"] = "B"
    ch.note_brownout(undervolt=False)      # boot B: an upload over WiFi, clean
    boot["id"] = "C"
    assert ch.policy(undervolt=False).warmup


def test_boot_fallback_is_stable(monkeypatch):
    monkeypatch.setattr("tools.config_io.current_boot_id", lambda: "")
    a = ch._boot()
    assert a.startswith("t") and ch._boot() == a


def test_warmup_record_does_not_close_the_uploads_attempt(boot):
    ch.record_start()                       # the upload's bring-up
    ch.record_start(count_failure=False)    # the warm-up, alongside
    ch.record_searching(20)                 # the warm-up finishes first
    boot["id"] = "boot-2"                   # power cut during the upload
    assert "last wake" in ch.policy().reason


def test_failed_recently_times_from_the_latest_failure(boot, monkeypatch):
    clock = {"t": 1000.0}
    monkeypatch.setattr(ch.time, "time", lambda: clock["t"])
    ch.record_start()
    ch.record_attempt(False, 90)
    clock["t"] += ch.RECENT_FAILURE_S + 100       # an hour later, same boot (bench)
    assert not ch.failed_recently()
    ch.record_start()
    ch.record_attempt(False, 90)
    assert ch.failed_recently()


def test_success_this_wake_is_not_undone_by_a_later_failure(boot):
    ch.record_start()                 # upload A brings cellular up
    ch.record_attempt(True, 0)        # upload B delivers over it
    ch.record_attempt(False, 30)      # A's own POST failed, reported later
    boot["id"] = "boot-2"
    p = ch.policy()
    assert p.long_wait and "failed" not in p.reason


def test_unwritable_state_fails_safe(boot, monkeypatch):
    def boom(*a, **k):
        raise OSError("read-only file system")
    monkeypatch.setattr("tools.config_io.write_json", boom)
    p = ch.policy()
    assert p.try_cellular and not p.long_wait and not p.warmup and "unavailable" in p.reason


def test_policy_flags_brownout_and_budget(boot, monkeypatch):
    assert not ch.policy(undervolt=True).budget_used
    assert ch.policy(undervolt=False).brownout          # this boot
    monkeypatch.setattr(ch, "_daily_budget_s", lambda: 10)
    ch.record_attempt(True, 20)
    assert ch.policy(undervolt=False).budget_used


def test_failure_after_success_marks_failed_recently(boot):
    ch.record_attempt(True, 20)
    ch.record_attempt(False, 30)
    assert ch.failed_recently()
    boot["id"] = "boot-2"
    assert "failed" not in ch.policy().reason        # not counted toward backoff


def test_damaged_state_file_fails_safe(boot):
    with open(ch.STATE_PATH, "w") as f:
        f.write("{not json")
    p = ch.policy()
    assert p.try_cellular and not p.long_wait and not p.warmup and "unavailable" in p.reason


def test_damaged_state_file_is_moved_aside_so_the_next_wake_starts_clean(boot):
    with open(ch.STATE_PATH, "w") as f:
        f.write("{not json")
    with open(ch.STATE_PATH + ".bak", "w") as f:
        f.write("{also not json")
    assert "unavailable" in ch.policy().reason      # this wake: fail safe
    p = ch.policy()                                 # the next: clean state, normal policy
    assert "unavailable" not in p.reason and p.try_cellular
    ch.record_attempt(False, 5)
    assert ch._load(ch.STATE_PATH)                  # bookkeeping works again


def test_an_unlocked_read_never_moves_the_state_aside(boot):
    # failed_recently() reads without the lock: it must not move files a locked writer may be replacing
    with open(ch.STATE_PATH, "w") as f:
        f.write("{not json")
    from tools import config_io
    with pytest.raises(config_io.ConfigUnreadable):
        ch.failed_recently()
    assert open(ch.STATE_PATH).read() == "{not json"


@pytest.fixture
def usage_file(tmp_path, monkeypatch):
    from tools import cellular_usage
    p = tmp_path / "cellular_usage.json"
    monkeypatch.setattr(cellular_usage, "STATE_PATH", str(p))
    return p


def test_under_data_cap_is_normal(boot, usage_file):
    usage_file.write_text('{"total_bytes": 449000000}')
    p = ch.policy()
    assert p.try_cellular and p.long_wait and p.warmup and p.reason == ""


def test_over_data_cap_blocks_routine_cellular(boot, usage_file, monkeypatch):
    usage_file.write_text('{"total_bytes": 451000000}')
    monkeypatch.setattr(ch, "_today", lambda: "2026-12-06")
    assert not ch.policy(decide_skip=False).try_cellular     # the warm-up: never
    first = ch.policy()                                      # the day's first upload: one short try
    assert first.try_cellular and not first.warmup and not first.long_wait
    assert "cap" in first.reason and "451 MB" in first.reason and "connection a day" in first.reason and "try 1 of" in first.reason
    assert ch.policy().try_cellular                          # no bring-up yet (skipped): still allowed
    ch.record_start()                                        # the bring-up starts
    ch.record_attempt(True, 30.0)                            # and delivers
    p = ch.policy()                                          # the rest of the day: no
    assert not p.try_cellular and not p.warmup and not p.long_wait
    assert "made" in p.reason
    assert not ch.policy(decide_skip=False).try_cellular
    monkeypatch.setattr(ch, "_today", lambda: "2026-12-07")
    assert ch.policy().try_cellular                          # the next day: one again
    ch.record_start()
    ch.record_attempt(True, 30.0)
    assert not ch.policy().try_cellular


def test_over_data_cap_a_failed_try_leaves_the_days_connection(boot, usage_file, monkeypatch):
    # A modem fault (009, 12-03 to 12-04) or no signal: the try delivers
    # nothing, so a later wake tries again, up to CAP_TRIES_PER_DAY a day
    usage_file.write_text('{"total_bytes": 451000000}')
    monkeypatch.setattr(ch, "_today", lambda: "2026-12-06")
    for n in range(1, ch.CAP_TRIES_PER_DAY + 1):
        boot["id"] = f"t{n}"                                 # one wake each
        p = ch.policy()
        assert p.try_cellular and not p.long_wait and f"try {n} of" in p.reason
        ch.record_start()
        ch.record_attempt(False, 90.0)
    boot["id"] = "t9"
    p = ch.policy()
    assert not p.try_cellular and "tries failed" in p.reason
    monkeypatch.setattr(ch, "_today", lambda: "2026-12-07")
    assert ch.policy().try_cellular                          # the next day: tries again


def test_over_data_cap_a_try_cut_by_power_loss_counts(boot, usage_file, monkeypatch):
    # record_start with no record_attempt (the wake lost power mid-try) is a try
    usage_file.write_text('{"total_bytes": 451000000}')
    monkeypatch.setattr(ch, "_today", lambda: "2026-12-06")
    for n in range(ch.CAP_TRIES_PER_DAY):
        boot["id"] = f"t{n}"
        ch.record_start()
    boot["id"] = "t9"
    assert not ch.policy().try_cellular


def test_over_data_cap_a_delivery_after_failed_tries_ends_the_day(boot, usage_file, monkeypatch):
    usage_file.write_text('{"total_bytes": 451000000}')
    monkeypatch.setattr(ch, "_today", lambda: "2026-12-06")
    boot["id"] = "t1"
    ch.record_start()
    ch.record_attempt(False, 90.0)
    boot["id"] = "t2"
    assert ch.policy().try_cellular
    ch.record_start()
    ch.record_attempt(True, 30.0)
    boot["id"] = "t3"
    assert not ch.policy().try_cellular


def test_the_warmups_registration_wait_does_not_use_the_days_connection(boot, usage_file, monkeypatch):
    usage_file.write_text('{"total_bytes": 451000000}')
    monkeypatch.setattr(ch, "_today", lambda: "2026-12-06")
    ch.record_start(count_failure=False)                     # the warm-up's wait
    assert ch.policy().try_cellular


def test_over_data_cap_with_unreadable_state_makes_no_connection(boot, usage_file):
    usage_file.write_text('{"total_bytes": 451000000}')
    with open(ch.STATE_PATH, "w") as f:
        f.write("{not json")
    assert not ch.policy().try_cellular


def test_over_data_cap_allows_emergency_and_requested(boot, usage_file):
    usage_file.write_text('{"total_bytes": 451000000}')
    assert ch.policy(emergency=True).try_cellular
    assert ch.policy(requested=True).try_cellular


def test_missing_or_corrupt_counter_is_zero(boot, usage_file):
    assert ch.policy().try_cellular                  # no file
    usage_file.write_text("{not json")
    p = ch.policy()
    assert p.try_cellular and "cap" not in p.reason


# --- 1C 9C: raising the data cap after a SIM top-off -------------------------

@pytest.fixture
def runtime_cfg(tmp_path, monkeypatch):
    from tools import transmit_ip
    p = tmp_path / "runtime_config.json"
    p.write_text(json.dumps({"area_threshold": 10, "ip_upload": {"enabled": True}}))
    monkeypatch.setattr(transmit_ip, "_DEFAULT_CONFIG_PATH", str(p))
    return p


def _cap(p):
    return json.loads(p.read_text())["ip_upload"].get("cellular_data_cap_mb")


def test_one_top_off_raises_the_cap_to_900_and_lifts_the_block(boot, usage_file, runtime_cfg, monkeypatch):
    usage_file.write_text('{"total_bytes": 451000000}')
    monkeypatch.setattr(ch, "_today", lambda: "2026-12-06")
    ch.record_start()
    ch.record_attempt(True, 30.0)
    assert not ch.policy().try_cellular                         # capped, today's connection made
    ok, msg = ch.raise_data_cap(2)                               # SIM: 2 x 500 MB
    assert ok and "450 MB to 900 MB" in msg
    assert _cap(runtime_cfg) == 900
    assert json.loads(runtime_cfg.read_text())["area_threshold"] == 10     # the rest kept
    p = ch.policy()
    assert p.try_cellular and p.long_wait and p.reason == ""    # the next wake is uncapped


def test_the_cap_is_only_raised(runtime_cfg):
    ok, msg = ch.raise_data_cap(1)                               # 450 = the default
    assert not ok and "450 MB" in msg and "would not raise" in msg
    assert _cap(runtime_cfg) is None
    assert ch.raise_data_cap(3)[0] and _cap(runtime_cfg) == 1350
    ok, msg = ch.raise_data_cap(2)                               # 900 < 1350
    assert not ok and "would not raise" in msg and _cap(runtime_cfg) == 1350
    assert not ch.raise_data_cap(3)[0]                           # a repeat changes nothing


def test_absurd_values_are_refused(runtime_cfg):
    for bad in (0, ch.MAX_SIM_BLOCKS + 1, 255, True, 2.0, "2", None):
        ok, msg = ch.raise_data_cap(bad)
        assert not ok and "not changed" in msg, bad
    assert _cap(runtime_cfg) is None
    assert ch.raise_data_cap(ch.MAX_SIM_BLOCKS)[0]
    assert _cap(runtime_cfg) == ch.MAX_SIM_BLOCKS * 450


def test_a_hand_set_cap_counts_as_the_one_in_force(runtime_cfg):
    runtime_cfg.write_text(json.dumps({"ip_upload": {"cellular_data_cap_mb": 1000}}))
    assert not ch.raise_data_cap(2)[0]                           # 900 < 1000
    assert ch.raise_data_cap(3)[0] and _cap(runtime_cfg) == 1350
    runtime_cfg.write_text(json.dumps({"ip_upload": {"cellular_data_cap_mb": "junk"}}))
    assert ch.raise_data_cap(2)[0] and _cap(runtime_cfg) == 900   # unusable value: the default applied


def test_no_config_file_is_not_created(tmp_path, monkeypatch):
    from tools import transmit_ip
    p = tmp_path / "runtime_config.json"
    monkeypatch.setattr(transmit_ip, "_DEFAULT_CONFIG_PATH", str(p))
    ok, msg = ch.raise_data_cap(2)
    assert not ok and "could not update" in msg and "FileNotFoundError" in msg and not p.exists()


def test_a_non_object_ip_upload_is_left_alone(runtime_cfg):
    runtime_cfg.write_text(json.dumps({"ip_upload": [1, 2]}))
    assert not ch.raise_data_cap(2)[0]
    assert json.loads(runtime_cfg.read_text())["ip_upload"] == [1, 2]


def test_cap_mb_for_is_90_percent_of_the_sim():
    assert [ch.cap_mb_for(n) for n in (1, 2, 3, 20)] == [450, 900, 1350, 9000]
