"""The capture stream (get_time's TimedRetrigger) survives a clock step.

Each firing sends a retrigger token covering [this trigger, next trigger], the
next trigger timed from the clock's now. A clock stepped back (a fast RTC
corrected) put the next trigger before this one: the interval ended before it
started, matched nothing ("ignoring retrigger control token"), and the stream,
and with it every later capture and the wake's shutdown, stopped.
"""
from types import SimpleNamespace

import pytest

from ticktalkpython.Clock import TTClock
from ticktalkpython.FiringRule import TTFiringRule, TTFiringRuleType
from ticktalkpython.SQSync import TTSQSync
from ticktalkpython.Tag import TTTag
from ticktalkpython.Time import TTTime, TTTimeSpec
from ticktalkpython.TTToken import TTToken

S = 1_000_000
PERIOD = 60 * S
T0 = 1_800_000_000 * S + 17 * S     # 17 s past a minute


@pytest.fixture
def clock(monkeypatch):
    root = TTClock.root()
    now = {"t": T0}
    monkeypatch.setattr(root, "root_now", lambda: now["t"])
    return root, now


def _stream(root):
    rule = TTFiringRule(TTFiringRuleType.TimedRetrigger, {})
    rule.clock, rule.period, rule.phase = root, PERIOD, 0
    sq = SimpleNamespace(sq_name="get_time", ipp_records=[SimpleNamespace(is_streaming=False)])
    return TTSQSync(rule, 1, sq, is_streaming=True)


def _as_time(token, root):
    if isinstance(token.time, TTTimeSpec):
        token.time = token.time.to_time(clock=root)
    return token


def _start(sync, root):
    """The graph input (an infinite interval, as RuntimeManager sends it) starts the stream."""
    data = TTToken(0xDEADBEEF, TTTime(root, -TTTime.MAX_TIMESTAMP, TTTime.MAX_TIMESTAMP),
                   False, TTTag(1, "get_time", 0, "ens"))
    ctx, trigger = sync.receive_token(data)
    assert ctx is None and trigger is not None
    return _as_time(trigger, root)


def _fire(sync, root, now, token, step=0):
    """Release the retrigger token as TimedEventProcess.wait_until does: it turns
    the release time into one relative sleep, so a clock step of `step` during
    the sleep leaves the clock reading stop_tick + step at the release."""
    now["t"] = token.time.stop_tick + step
    ctx, nxt = sync.receive_token(token)
    return ctx, (_as_time(nxt, root) if nxt is not None else None)


def test_stream_runs_every_period(clock):
    root, now = clock
    sync = _stream(root)
    token = _start(sync, root)
    for _ in range(3):
        ctx, token = _fire(sync, root, now, token)
        assert ctx is not None and token is not None
        assert token.time.start_tick < token.time.stop_tick


def test_stream_survives_the_clock_stepping_back_300_s(clock):
    root, now = clock
    sync = _stream(root)
    ctx, token = _fire(sync, root, now, _start(sync, root))
    assert ctx is not None
    # the RTC was fast: the clock is corrected 300 s back during the wait
    ctx, token = _fire(sync, root, now, token, step=-300 * S)
    assert ctx is not None                    # this iteration still runs
    assert token.time.start_tick < token.time.stop_tick
    for _ in range(2):                        # and so do the ones after it
        ctx, token = _fire(sync, root, now, token)
        assert ctx is not None and token is not None


def test_stream_survives_the_clock_stepping_forward_5_h(clock):
    # The stream goes on; the iteration in flight at the step is lost to the
    # token garbage collection (1 h), which is why the install sets the clock first
    root, now = clock
    sync = _stream(root)
    ctx, token = _fire(sync, root, now, _start(sync, root))
    ctx, token = _fire(sync, root, now, token, step=5 * 3600 * S)
    assert ctx is not None and token.time.start_tick < token.time.stop_tick
    for _ in range(3):
        ctx, token = _fire(sync, root, now, token)
        assert ctx is not None and token is not None
        assert token.time.start_tick < token.time.stop_tick
