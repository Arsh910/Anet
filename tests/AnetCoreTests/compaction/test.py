"""Unit tests for threshold compaction (Phase 2): `plan_compaction` in
context_window.py and the `_maintain_summary` dispatch in engine_base.py.

The property the whole design rests on: between compactions `_maintain_summary`
is a pure read that returns the IDENTICAL (summary, keep_from) every turn — that
is what keeps the prompt prefix byte-stable and the provider cache hitting — and
exactly one summariser call fires, on the turn the threshold is crossed.
Offline: the compaction call is monkeypatched and counted."""
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

import anet.core.AdaptOrch.stage_models as stage_models
import anet.core.config_loader as cl
from anet.core import context_window as cw
from anet.core.engine_base import BaseEngine, ContextSettings, _context_settings


def _turn(i: int, payload_chars: int = 0) -> list[dict]:
    """One user turn answered via one tool call: 4 messages, indivisible."""
    return [
        {"role": "user", "content": f"task {i}"},
        {"role": "assistant", "content": "",
         "tool_calls": [{"id": f"c{i}", "type": "function",
                         "function": {"name": "file_tool", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": f"c{i}", "content": "x" * payload_chars},
        {"role": "assistant", "content": f"done {i}"},
    ]


def _convo(turns: int, payload_chars: int = 0) -> list[dict]:
    return [m for i in range(turns) for m in _turn(i, payload_chars)]


class FakeStore:
    def __init__(self, summary="", count=0):
        self.summary, self.count = summary, count
        self.writes = 0

    async def get_summary(self, thread_id):
        return (self.summary, self.count)

    async def set_summary(self, thread_id, summary, summarized_count):
        self.summary, self.count = summary, summarized_count
        self.writes += 1


# ── 1. plan_compaction — threshold math ───────────────────────────────────────

def test_no_compaction_below_threshold():
    convo = _convo(10, payload_chars=100)
    assert cw.plan_compaction(convo, 0, 120_000, 0.75, 3) == (False, 0)


def test_compacts_once_over_threshold():
    convo = _convo(10, payload_chars=8000)     # ~20k tokens of tool output
    should, keep = cw.plan_compaction(convo, 0, 20_000, 0.75, 3)
    assert should and keep > 0


def test_threshold_measured_on_the_uncovered_region_only():
    """Messages already folded into the summary must not re-trigger compaction."""
    convo = _convo(10, payload_chars=8000)
    should, _ = cw.plan_compaction(convo, 0, 20_000, 0.75, 3)
    assert should
    # Everything but the last 3 turns already summarised → back under budget.
    assert cw.plan_compaction(convo, 28, 20_000, 0.75, 3) == (False, 28)


# ── 2. plan_compaction — boundaries and guards ────────────────────────────────

def test_new_keep_from_is_always_a_turn_start():
    convo = _convo(12, payload_chars=8000)
    _, keep = cw.plan_compaction(convo, 0, 20_000, 0.75, 3)
    assert cw.is_turn_start(convo[keep])
    # …and the kept tail is self-contained: no orphaned tool results.
    kept = convo[keep:]
    ids = {tc["id"] for m in kept for tc in (m.get("tool_calls") or [])}
    assert ids == {m["tool_call_id"] for m in kept if m.get("role") == "tool"}


def test_keeps_exactly_keep_tail_turns():
    convo = _convo(12, payload_chars=8000)
    for tail in (1, 2, 3, 5):
        _, keep = cw.plan_compaction(convo, 0, 20_000, 0.75, tail)
        assert sum(1 for m in convo[keep:] if cw.is_turn_start(m)) == tail


def test_never_compacts_when_there_are_too_few_turns():
    convo = _convo(3, payload_chars=40_000)    # way over budget, only 3 turns
    assert cw.plan_compaction(convo, 0, 1000, 0.75, 3) == (False, 0)


def test_no_op_when_the_boundary_would_not_advance():
    convo = _convo(4, payload_chars=40_000)
    # Already summarised up to the start of the last 3 turns → nothing to fold.
    should, keep = cw.plan_compaction(convo, 4, 1000, 0.75, 3)
    assert (should, keep) == (False, 4)


def test_keep_tail_turns_zero_is_clamped_not_catastrophic():
    convo = _convo(8, payload_chars=8000)
    should, keep = cw.plan_compaction(convo, 0, 20_000, 0.75, 0)
    assert should and keep < len(convo)   # never folds the whole transcript


# ── 3. Chunking ───────────────────────────────────────────────────────────────

def test_chunk_overflow_splits_only_when_oversized():
    convo = _convo(4, payload_chars=200)
    assert len(cw.chunk_overflow(convo)) == 1
    chunks = cw.chunk_overflow(convo, max_chars=300)
    assert len(chunks) > 1
    assert [m for c in chunks for m in c] == convo   # nothing lost or reordered


# ── 4. _maintain_summary — call counting and byte stability ───────────────────

class _Engine(BaseEngine):
    async def run_turn(self, *a, **k):
        raise NotImplementedError


def _with_compaction(cfg: dict, body):
    """Run `body(calls)` with config faked and the compaction call counted."""
    calls: list[list[dict]] = []

    async def fake_stage_call(stage, messages, **kw):
        assert stage == "compress"
        calls.append(messages)
        return f"COMPACTED-{len(calls)}"

    saved_load, saved_call = cl.load, stage_models.stage_call
    cl.load = lambda: {"context": cfg}
    stage_models.stage_call = fake_stage_call
    try:
        return body(calls)
    finally:
        cl.load, stage_models.stage_call = saved_load, saved_call


def test_zero_summariser_calls_until_the_threshold_then_exactly_one():
    convo = _convo(12, payload_chars=8000)
    cfg = {"mode": "full", "window_tokens": 20_000,
           "compact_ratio": 0.75, "keep_tail_turns": 3}

    def body(calls):
        engine, store = _Engine([], {}), FakeStore()
        # Growing transcript, one turn at a time — quiet until it gets big.
        for turns in range(1, 6):
            asyncio.run(engine._maintain_summary(store, "t", _convo(turns, 8000)))
        assert calls == [], "compacted before the threshold"

        summary, keep = asyncio.run(engine._maintain_summary(store, "t", convo))
        assert len(calls) == 1, calls
        assert summary == "COMPACTED-1" and keep > 0
        assert (store.summary, store.count) == (summary, keep)

        # Same transcript again → no second call, identical answer.
        assert asyncio.run(engine._maintain_summary(store, "t", convo)) == (summary, keep)
        assert len(calls) == 1

    _with_compaction(cfg, body)


def test_byte_stable_between_compactions():
    """Consecutive turns that don't cross the threshold must return the exact
    same (summary, keep_from) — a moving keep_from busts the provider cache."""
    cfg = {"mode": "full", "window_tokens": 20_000,
           "compact_ratio": 0.75, "keep_tail_turns": 3}

    def body(calls):
        engine, store = _Engine([], {}), FakeStore(summary="PRIOR", count=8)
        convo = _convo(6, payload_chars=100)
        first = asyncio.run(engine._maintain_summary(store, "t", convo))
        for extra in range(1, 4):
            again = asyncio.run(
                engine._maintain_summary(store, "t", convo + _convo(extra, 100)))
            assert again == first == ("PRIOR", 8)
        assert calls == [] and store.writes == 0

    _with_compaction(cfg, body)


def test_compaction_failure_never_advances_the_boundary():
    cfg = {"mode": "full", "window_tokens": 20_000,
           "compact_ratio": 0.75, "keep_tail_turns": 3}

    async def boom(stage, messages, **kw):
        raise RuntimeError("summariser down")

    saved_load, saved_call = cl.load, stage_models.stage_call
    cl.load = lambda: {"context": cfg}
    stage_models.stage_call = boom
    try:
        engine, store = _Engine([], {}), FakeStore(summary="PRIOR", count=0)
        got = asyncio.run(engine._maintain_summary(store, "t", _convo(12, 8000)))
    finally:
        cl.load, stage_models.stage_call = saved_load, saved_call

    assert got == ("PRIOR", 0)
    assert store.writes == 0


def test_folded_summary_carries_the_prior_summary_forward():
    cfg = {"mode": "full", "window_tokens": 20_000,
           "compact_ratio": 0.75, "keep_tail_turns": 3}

    def body(calls):
        engine, store = _Engine([], {}), FakeStore(summary="PRIOR FACTS", count=0)
        asyncio.run(engine._maintain_summary(store, "t", _convo(12, 8000)))
        assert "PRIOR FACTS" in calls[0][1]["content"]

    _with_compaction(cfg, body)


# ── 5. Legacy window mode still reachable ─────────────────────────────────────

def test_window_mode_dispatches_to_the_legacy_path():
    cfg = {"mode": "window", "recent_tokens": 50, "min_recent": 1}
    hit = {}

    async def fake_window(self, store, thread_id, messages, settings):
        hit["settings"] = settings
        return ("WINDOW", 7)

    saved_load = cl.load
    saved_window = BaseEngine._maintain_summary_window
    cl.load = lambda: {"context": cfg}
    BaseEngine._maintain_summary_window = fake_window
    try:
        got = asyncio.run(_Engine([], {})._maintain_summary(FakeStore(), "t", _convo(4)))
    finally:
        cl.load = saved_load
        BaseEngine._maintain_summary_window = saved_window

    assert got == ("WINDOW", 7)
    assert (hit["settings"].recent_tokens, hit["settings"].min_recent) == (50, 1)


# ── 6. Settings resolution ────────────────────────────────────────────────────

def test_context_settings_defaults_and_overrides():
    saved = cl.load
    cl.load = lambda: {}
    try:
        assert _context_settings() == ContextSettings()
    finally:
        cl.load = saved

    cl.load = lambda: {"context": {"mode": "WINDOW", "compact_ratio": "0.5",
                                   "keep_tail_turns": "6"}}
    try:
        got = _context_settings()
    finally:
        cl.load = saved
    assert (got.mode, got.compact_ratio, got.keep_tail_turns) == ("window", 0.5, 6)


def test_context_settings_rejects_an_unknown_mode():
    saved = cl.load
    cl.load = lambda: {"context": {"mode": "turbo"}}
    try:
        assert _context_settings().mode == "full"
    finally:
        cl.load = saved


if __name__ == "__main__":
    for n, f in list(globals().items()):
        if n.startswith("test_") and callable(f):
            f(); print(f"  ok  {n}")
    print("PASS: compaction")
