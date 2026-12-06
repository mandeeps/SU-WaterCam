"""tools/cellular_health.py: backoff, brownout guard and daily budget for cellular-only wakes."""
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


def test_unreadable_state_starts_clean(boot):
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
