"""Unit tests for anet.core.context_window — token accounting and, above all,
the turn-boundary guarantee: now that history contains tool messages, a window
that cuts mid-turn produces an orphaned `role:"tool"` message, which providers
reject outright. Pure logic, no I/O."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from anet.core import context_window as cw


def _turn(task: str, out: str, cid: str) -> list[dict]:
    """One user task answered via one tool call: 4 messages, indivisible."""
    return [
        {"role": "user", "content": task},
        {"role": "assistant", "content": "",
         "tool_calls": [{"id": cid, "type": "function",
                         "function": {"name": "file_tool", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": cid, "content": out},
        {"role": "assistant", "content": "done: " + task},
    ]


CONVO = _turn("task one", "x" * 4000, "c1") + _turn("task two", "y" * 4000, "c2")


# ── 1. Token accounting ───────────────────────────────────────────────────────

def test_msg_tokens_counts_tool_call_payloads():
    empty = {"role": "assistant", "content": ""}
    with_calls = {"role": "assistant", "content": "", "tool_calls": [
        {"id": "c1", "function": {"name": "shell_tool",
                                  "arguments": '{"command": "ls -la /very/long/path"}'}}
    ]}
    assert cw.msg_tokens(with_calls) > cw.msg_tokens(empty) + 5


def test_msg_tokens_survives_unserialisable_tool_calls():
    assert cw.msg_tokens({"role": "assistant", "content": "hi",
                          "tool_calls": [{"fn": object()}]}) > 0


# ── 2. Turn-boundary snapping ─────────────────────────────────────────────────

def _assert_no_orphan(messages, keep_from):
    if keep_from >= len(messages):
        return
    head = messages[keep_from]
    assert head.get("role") != "tool", "window starts on an orphaned tool result"
    assert cw.is_turn_start(head), "window starts mid-turn"


def test_plan_window_never_starts_on_a_tool_message():
    # Sweep every budget: whatever the cut lands on, it must snap to a boundary.
    for budget in range(0, 4000, 37):
        keep_from, overflow = cw.plan_window(CONVO, budget, 1, 0)
        _assert_no_orphan(CONVO, keep_from)
        assert overflow == CONVO[:keep_from]


def test_plan_window_never_splits_tool_calls_from_their_results():
    # min_recent lands the raw cut inside the second turn; snapping must pull it
    # back to that turn's user message, keeping the pair together.
    keep_from, _ = cw.plan_window(CONVO, 10, 2, 0)
    _assert_no_orphan(CONVO, keep_from)
    kept = CONVO[keep_from:]
    ids = {tc["id"] for m in kept for tc in (m.get("tool_calls") or [])}
    answered = {m["tool_call_id"] for m in kept if m.get("role") == "tool"}
    assert ids == answered


def test_plan_window_respects_summarized_floor():
    keep_from, overflow = cw.plan_window(CONVO, 10, 1, 4)
    assert keep_from >= 4 and overflow == CONVO[4:keep_from]


def test_plan_window_generous_budget_keeps_everything():
    keep_from, overflow = cw.plan_window(CONVO, 10 ** 6, 1, 0)
    assert keep_from == 0 and overflow == []


def test_snap_to_turn_start_stops_at_floor():
    assert cw.snap_to_turn_start(CONVO, 6, floor=5) == 5
    assert cw.snap_to_turn_start(CONVO, 6, floor=0) == 4


# ── 3. Text-only rendering (AdaptOrch / QweenBee working context) ─────────────

def test_render_for_prompt_skips_tool_traffic():
    out = cw.render_for_prompt(CONVO, "", 0)
    assert "xxxx" not in out and "yyyy" not in out
    assert "USER: task one" in out and "ASSISTANT: done: task two" in out


def test_render_for_prompt_keeps_summary_and_exclude_last():
    out = cw.render_for_prompt(CONVO, "SUM", 0, exclude_last=True)
    assert out.startswith("Summary of earlier conversation:\nSUM")
    assert "done: task two" not in out


# ── 4. Summariser input ───────────────────────────────────────────────────────

def test_build_summary_messages_truncates_tool_output():
    msgs = cw.build_summary_messages("prior", CONVO)
    user = msgs[1]["content"]
    assert "prior" in user and "task one" in user
    assert "…[truncated]" in user
    assert user.count("x") <= cw._TOOL_SNIPPET


if __name__ == "__main__":
    for n, f in list(globals().items()):
        if n.startswith("test_") and callable(f):
            f(); print(f"  ok  {n}")
    print("PASS: context_window")
