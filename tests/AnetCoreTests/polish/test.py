"""Unit tests for Phase 5: plan recitation, cheap auxiliary-stage models, and
the optional CodeAct execution style.

Two invariants run through all of it: recitation is APPEND-ONLY (it must never
touch an already-sent message), and every default-config path stays
byte-identical to before this phase — a changed system prompt is a cold prompt
cache for every existing user. Offline; the model layer is faked."""
import asyncio
import copy
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

import anet.core.config_loader as cl
from anet.core import agent_runner, anet_loop, orchestrator, todo_state
from anet.core.AdaptOrch.stage_models import _CHEAP_STAGE_DEFAULTS, stage_model


# ── Fakes ─────────────────────────────────────────────────────────────────────

class _Fn:
    def __init__(self, name, arguments):
        self.name, self.arguments, self.model_extra = name, arguments, None


class _Call:
    def __init__(self, cid, name="todo_tool"):
        args = json.dumps({"action": "list", "n": cid})
        self.id, self.type, self.function = cid, "function", _Fn(name, args)
        self.model_extra = None


class _Msg:
    def __init__(self, content, tool_calls=None):
        self.content, self.tool_calls, self.model_extra = content, tool_calls, None


def _drive(steps, cfg=None):
    """Run a `steps`-long tool loop, snapshotting messages before every call."""
    snapshots = []
    responses = [_Msg("", [_Call(f"c{i}")]) for i in range(steps)] + [_Msg("done")]

    async def tool_run(args):
        return {"result": "ok"}

    async def fake_model(_a, _t, messages):
        snapshots.append(copy.deepcopy(messages))
        return responses.pop(0)

    saved_run, saved_load = agent_runner.run, cl.load
    agent_runner.run = fake_model
    cl.load = lambda: (cfg or {})
    try:
        result = asyncio.run(orchestrator.run(
            {"name": "t", "system_prompt": "SYS", "max_steps": steps + 2},
            {"todo_tool": {"run": tool_run, "schema": {}}},
            "build the whole thing", [], lambda _s: None))
    finally:
        agent_runner.run, cl.load = saved_run, saved_load
    return result, snapshots


def _recitations(messages):
    return [m for m in messages
            if m.get("role") == "user"
            and (m.get("content") or "").startswith("[progress checkpoint")]


# ── 1. Plan recitation (5A) ───────────────────────────────────────────────────

def test_no_todos_means_no_recitation_ever():
    todo_state.clear_todos()
    result, _ = _drive(25)
    assert _recitations(result["trajectory"]) == []


def test_recites_at_every_tenth_step_when_todos_exist():
    todo_state.set_todos([
        {"id": "1", "content": "read the spec", "status": "completed"},
        {"id": "2", "content": "write the code", "status": "in_progress"},
    ])
    try:
        result, _ = _drive(25)
    finally:
        todo_state.clear_todos()

    recites = _recitations(result["trajectory"])
    assert len(recites) == 2                       # steps 10 and 20
    body = recites[0]["content"]
    assert "Original task: build the whole thing" in body
    assert "[x] read the spec" in body and "[ ] write the code" in body


def test_recitation_is_append_only():
    todo_state.set_todos([{"id": "1", "content": "do it", "status": "pending"}])
    try:
        _, snapshots = _drive(25)
    finally:
        todo_state.clear_todos()

    for before, after in zip(snapshots, snapshots[1:]):
        assert after[:len(before)] == before, "recitation rewrote an earlier message"


def test_short_loops_never_recite():
    todo_state.set_todos([{"id": "1", "content": "do it", "status": "pending"}])
    try:
        result, _ = _drive(5)
    finally:
        todo_state.clear_todos()
    assert _recitations(result["trajectory"]) == []


def test_render_todos_survives_a_broken_todo_state():
    todo_state.set_todos([{"id": "1"}])            # no content key
    try:
        assert orchestrator._render_todos() == ""
    finally:
        todo_state.clear_todos()


# ── 2. Cheap auxiliary models (5B) ────────────────────────────────────────────

def _stage(name, cfg):
    saved = cl.load
    cl.load = lambda: cfg
    try:
        return stage_model(name)
    finally:
        cl.load = saved


def test_aux_stages_do_not_inherit_an_expensive_manager_model():
    cfg = {"manager": {"model": "claude-opus-5", "provider": "anthropic"}}
    for name in _CHEAP_STAGE_DEFAULTS:
        assert _stage(name, cfg) == ("gemini-2.5-flash", "openrouter"), name


def test_explicit_stage_config_beats_the_cheap_default():
    cfg = {"orchestration": {"compress": {"model": "m1", "provider": "p1"}},
           "manager": {"model": "claude-opus-5", "provider": "anthropic"}}
    assert _stage("compress", cfg) == ("m1", "p1")


def test_partial_stage_config_fills_from_the_cheap_default():
    cfg = {"orchestration": {"skills": {"model": "m1"}},
           "manager": {"model": "claude-opus-5", "provider": "anthropic"}}
    assert _stage("skills", cfg) == ("m1", "openrouter")


def test_unlisted_stages_still_follow_the_manager():
    cfg = {"manager": {"model": "claude-opus-5", "provider": "anthropic"}}
    assert "synthesizer" not in _CHEAP_STAGE_DEFAULTS
    assert _stage("synthesizer", cfg) == ("claude-opus-5", "anthropic")


def test_diet_reflect_model_routes_through_the_diet_stage():
    from anet.core import diet
    cfg = {"manager": {"model": "claude-opus-5", "provider": "anthropic"}}
    saved = cl.load
    cl.load = lambda: cfg
    try:
        assert diet._reflect_model({}) == ("gemini-2.5-flash", "openrouter")
        # diet's own keys still win outright.
        assert diet._reflect_model({"model": "m1", "provider": "p1"}) == ("m1", "p1")
    finally:
        cl.load = saved


# ── 3. CodeAct style (5C) ─────────────────────────────────────────────────────

def _agent(cfg):
    saved = cl.load
    cl.load = lambda: cfg
    try:
        return anet_loop._build_agent(
            {"file_tool": {}, "grep_tool": {}, "code_execution": {}})
    finally:
        cl.load = saved


def test_default_style_leaves_the_prompt_untouched():
    plain = _agent({})
    assert anet_loop._CODEACT_BLOCK not in plain["system_prompt"]
    assert _agent({"orchestration": {"anet": {"style": "react"}}})["system_prompt"] \
        == plain["system_prompt"]


def test_codeact_adds_the_block_and_the_sandbox():
    agent = _agent({"orchestration": {"anet": {"style": "codeact"}}})
    assert anet_loop._CODEACT_BLOCK in agent["system_prompt"]
    assert "code_execution" in agent["tools"]


def test_codeact_pulls_in_code_execution_even_without_the_shell_toolset():
    agent = _agent({"orchestration": {"anet": {
        "style": "codeact", "toolsets": ["filesystem"]}}})
    assert "code_execution" in agent["tools"]


def test_code_execution_still_requires_confirmation_under_codeact():
    # The style is a prompt policy, never a permission change.
    assert orchestrator._needs_confirm("code_execution", {"code": "print(1)"}) is True


if __name__ == "__main__":
    for n, f in list(globals().items()):
        if n.startswith("test_") and callable(f):
            f(); print(f"  ok  {n}")
    print("PASS: polish")
