"""A token waiting at a two-input step must outlive the next iteration (#381).

The graph runs once a minute (TTPeriod 60 s). Tokens carry [t - 0.5 s, t + 0.5 s]
on the wall clock and match only tokens whose intervals overlap, so iterations
never cross-match. When a step fires, clean_ports() garbage-collects waiting
tokens older than staleness_duration before the firing set. At 30 s, a capture
still waiting at a two-input step (e.g. its coregistration held up by the power
lock) was deleted when the next iteration fired that step 60 s later, and the
capture was lost.
"""
from types import SimpleNamespace

from ticktalkpython.Clock import TTClock
from ticktalkpython.FiringRule import TTFiringRule, TTFiringRuleType
from ticktalkpython.SQSync import TTSQSync
from ticktalkpython.Tag import TTTag
from ticktalkpython.Time import TTTime
from ticktalkpython.TTToken import TTToken

S = 1_000_000           # root clock ticks per second (microseconds)
T0 = 1_800_000_000 * S
HALF = S // 2


def _sync():
    sq = SimpleNamespace(sq_name="segformer",
                         ipp_records=[SimpleNamespace(is_streaming=False)] * 2)
    return TTSQSync(TTFiringRule(TTFiringRuleType.Timed), 2, sq)


def _token(t, port, value=None):
    time = TTTime(TTClock.root(), t - HALF, t + HALF)
    return TTToken(value if value is not None else f"p{port}@{t}", time, False,
                   TTTag(1, "segformer", port, "ens"))



def test_default_staleness_outlasts_the_graph_period():
    import inspect
    default = inspect.signature(TTSQSync.time_based_garbage_collection).parameters[
        "staleness_duration"].default
    assert default >= 3600 * S


def test_a_waiting_token_survives_the_next_iteration_firing_the_step():
    sync = _sync()
    a = T0                    # iteration A: one input arrives, its partner is late
    b = T0 + 60 * S           # iteration B, a minute later: both inputs arrive
    assert sync.receive_token(_token(a, 0, "A0"))[0] is None
    assert sync.receive_token(_token(b, 0, "B0"))[0] is None
    assert sync.receive_token(_token(b, 1, "B1"))[0] is not None    # B fires (GC runs here)
    # A's partner arrives 90 s late: A must still fire, with A's own tokens
    ctx, _ = sync.receive_token(_token(a, 1, "A1"))
    assert ctx is not None
    assert {tok.value for tok in ctx.inputs} == {"A0", "A1"}


def test_a_leftover_token_never_fires_a_step_twice():
    # A token left waiting (its partner never came) is not matched by a later
    # iteration, and each iteration fires the step exactly once
    sync = _sync()
    assert sync.receive_token(_token(T0, 0, "A0"))[0] is None
    fired = []
    for i in range(1, 4):
        t = T0 + i * 60 * S
        assert sync.receive_token(_token(t, 0, f"I{i}0"))[0] is None
        ctx, _ = sync.receive_token(_token(t, 1, f"I{i}1"))
        assert ctx is not None and "A0" not in {tok.value for tok in ctx.inputs}
        fired.append(ctx)
    assert len(fired) == 3


def test_tokens_older_than_the_staleness_are_still_collected():
    sync = _sync()
    assert sync.receive_token(_token(T0, 0, "old"))[0] is None
    later = T0 + 2 * 3600 * S
    assert sync.receive_token(_token(later, 0, "L0"))[0] is None
    assert sync.receive_token(_token(later, 1, "L1"))[0] is not None
    assert len(sync.token_store.ports[0].storage) == 0      # "old" was collected
