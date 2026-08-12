"""Unit tests for the trajectory orchestrator.run() hands back for persistence.

The contract anet_loop depends on: the system prompt is never in it, the final
plain-text answer always is (the loop breaks before appending it), and no
tool_call is left unanswered — an orphan is a hard provider error when the
trajectory is replayed as history next turn. agent_runner is faked; offline.
"""
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from anet.core import agent_runner, orchestrator
from anet.core.orchestrator import _trajectory


# ── Fakes for the model layer ─────────────────────────────────────────────────

class _Fn:
    def __init__(self, name, arguments):
        self.name, self.arguments, self.model_extra = name, arguments, None


class _Call:
    def __init__(self, cid, name, arguments):
        self.id, self.type, self.function = cid, "function", _Fn(name, arguments)
        self.model_extra = None


class _Msg:
    def __init__(self, content, tool_calls=None):
        self.content, self.tool_calls, self.model_extra = content, tool_calls, None


def _run_with(responses, tool_map=None, **agent_over):
    """Drive orchestrator.run with a scripted sequence of model responses."""
    agent = {"name": "tester", "system_prompt": "SYS", "tools": [],
             "model": "m", "provider": "p", "max_steps": 10, **agent_over}
    queue = list(responses)

    async def fake_run(_agent, _tools, _messages):
        return queue.pop(0)

    saved = agent_runner.run
    agent_runner.run = fake_run
    try:
        return asyncio.run(orchestrator.run(
            agent, tool_map or {}, "do the thing", [], lambda _s: None))
    finally:
        agent_runner.run = saved


def _echo_tool():
    async def run(args):
        return {"result": "file contents"}
    return {"file_tool": {"run": run, "schema": {}}}


# ── 1. Shape of the returned trajectory ───────────────────────────────────────

def test_trajectory_excludes_system_prompt_and_includes_final_answer():
    result = _run_with([_Msg("the answer")])
    traj = result["trajectory"]
    assert all(m["role"] != "system" for m in traj)
    assert traj[0]["role"] == "user" and traj[0]["content"].endswith("do the thing")
    assert traj[-1] == {"role": "assistant", "content": "the answer"}


def test_trajectory_carries_tool_calls_and_results():
    result = _run_with(
        [_Msg("", [_Call("c1", "file_tool", '{"action": "read_file"}')]),
         _Msg("it says hello")],
        _echo_tool(),
    )
    roles = [m["role"] for m in result["trajectory"]]
    assert roles == ["user", "assistant", "tool", "assistant"]
    traj = result["trajectory"]
    assert traj[1]["tool_calls"][0]["id"] == "c1"
    assert traj[2]["tool_call_id"] == "c1"
    assert "file contents" in traj[2]["content"]


def test_trajectory_present_on_the_model_error_path():
    async def boom(_a, _t, _m):
        raise RuntimeError("provider down")

    saved = agent_runner.run
    agent_runner.run = boom
    try:
        result = asyncio.run(orchestrator.run(
            {"name": "t", "system_prompt": "SYS", "max_steps": 3},
            {}, "hi", [], lambda _s: None))
    finally:
        agent_runner.run = saved

    assert result["trajectory"][-1]["role"] == "assistant"
    assert result["trajectory"][-1]["content"] == result["text"]


# ── 2. No orphans — the property that breaks replay if violated ───────────────

def _assert_well_formed(traj):
    requested = [tc["id"] for m in traj for tc in (m.get("tool_calls") or [])]
    answered = [m["tool_call_id"] for m in traj if m.get("role") == "tool"]
    assert sorted(requested) == sorted(answered), traj


def test_trajectory_seals_tool_calls_a_mid_loop_break_left_unanswered():
    # The stuck/cancelled shape: an assistant message asked for two tools and the
    # loop broke after answering one.
    messages = [
        {"role": "system", "content": "SYS"},
        {"role": "user", "content": "go"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "a"}, {"id": "b"}]},
        {"role": "tool", "tool_call_id": "a", "content": "{}"},
    ]
    traj = _trajectory(messages, "best effort answer")
    _assert_well_formed(traj)
    assert traj[-1] == {"role": "assistant", "content": "best effort answer"}


def test_trajectory_well_formed_after_a_clean_tool_turn():
    result = _run_with(
        [_Msg("", [_Call("c1", "file_tool", "{}")]), _Msg("done")], _echo_tool())
    _assert_well_formed(result["trajectory"])


def test_trajectory_well_formed_when_the_safety_cap_fires():
    # Never stops calling tools → cap path, which salvages an answer.
    cap = 3
    responses = [_Msg("", [_Call(f"c{i}", "file_tool", "{}")]) for i in range(cap)]
    responses.append(_Msg("wrapped up"))   # consumed by _final_answer
    result = _run_with(responses, _echo_tool(), max_steps=cap)
    _assert_well_formed(result["trajectory"])
    assert result["trajectory"][-1]["content"] == result["text"]


def test_trajectory_omits_the_final_answer_scaffolding():
    cap = 1
    result = _run_with(
        [_Msg("", [_Call("c1", "file_tool", "{}")]), _Msg("wrapped up")],
        _echo_tool(), max_steps=cap)
    assert not any(
        "step budget" in (m.get("content") or "") for m in result["trajectory"])


if __name__ == "__main__":
    for n, f in list(globals().items()):
        if n.startswith("test_") and callable(f):
            f(); print(f"  ok  {n}")
    print("PASS: trajectory")
