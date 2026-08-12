"""Unit tests for Phase 4: chain collapse in the AdaptOrch coordinator, and
read-only delegation in spawn_tool / toolsets.

The property under test for 4A: a chain (ω=1) or a one-node DAG costs exactly ONE
agent loop and zero synthesis — not N loops joined by a truncated text handoff.
Offline: orchestrator.run, the decomposer, and the router log are all faked."""
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

import anet.core.orchestrator as orchestrator
from anet.AnetTools import spawn_tool
from anet.AnetTools.toolsets import READ_ONLY_SAFE, TOOLSETS, strip_writes
from anet.core.AdaptOrch import coordinator as coordmod
from anet.core.AdaptOrch import decomposer, router as routermod, synthesizer
from anet.core.AdaptOrch.coordinator import AdaptOrchEngine
from anet.core.AdaptOrch.dag import Subtask, build


class FakeStore:
    def __init__(self):
        self.appended = []

    async def load(self, thread_id):
        return []

    async def get_summary(self, thread_id):
        return ("", 0)

    async def set_summary(self, thread_id, summary, count):
        pass

    async def append_message(self, thread_id, message):
        self.appended.append(message)

    async def append(self, thread_id, role, content):
        await self.append_message(thread_id, {"role": role, "content": content})


class _Decomp:
    trivial = False
    reply = ""
    request_class = "coding"


def _chain(n: int, agents: list[str] | None = None):
    agents = agents or ["code_agent"] * n
    subs = [
        Subtask(id=f"s{i}", description=f"step {i}", agent=agents[i],
                depends_on=([f"s{i - 1}"] if i else []))
        for i in range(n)
    ]
    return build(subs)


def _run_turn(dag, agents=None, on_status_sink=None):
    """Drive _adaptorch_turn with everything but the collapse path faked out.
    Returns (result, orchestrator_call_count, captured_prompts, status_lines)."""
    calls: list[tuple[dict, str]] = []
    status: list[str] = []

    async def fake_orch_run(agent, tool_map, prompt, history, on_status):
        calls.append((agent, prompt))
        return {"text": "chain done"}

    async def fake_decompose(task, agents_, memory_ctx=""):
        return _Decomp()

    async def explode(*a, **k):
        raise AssertionError("synthesizer must not run for a collapsed chain")

    saved = (orchestrator.run, decomposer.decompose, decomposer.to_dag,
             synthesizer.synthesize, routermod.log_route)
    orchestrator.run = fake_orch_run
    decomposer.decompose = fake_decompose
    decomposer.to_dag = lambda d: dag
    synthesizer.synthesize = explode
    routermod.log_route = lambda *a, **k: None

    from anet.core.context import on_status as _sv
    token = _sv.set(status.append)
    try:
        engine = AdaptOrchEngine(agents or [{"name": "code_agent"}], {"file_tool": {}})
        result = asyncio.run(engine.run_turn("t", FakeStore(), "do a, then b, then c"))
    finally:
        _sv.reset(token)
        (orchestrator.run, decomposer.decompose, decomposer.to_dag,
         synthesizer.synthesize, routermod.log_route) = saved

    return result, calls, status


# ── 1. Chain collapse (4A) ────────────────────────────────────────────────────

def test_three_node_chain_runs_exactly_one_loop_and_no_synthesis():
    result, calls, status = _run_turn(_chain(3))

    assert len(calls) == 1, f"expected one agent loop, got {len(calls)}"
    assert result.reply == "chain done"
    assert any("single code_agent loop (3 steps)" in s for s in status), status


def test_collapsed_prompt_carries_the_ordered_plan():
    _, calls, _ = _run_turn(_chain(3))
    prompt = calls[0][1]

    assert "## Your task\ndo a, then b, then c" in prompt
    assert "## Plan (work through in order; use todo_tool to track)" in prompt
    assert prompt.index("1. step 0") < prompt.index("2. step 1") < prompt.index("3. step 2")


def test_single_node_dag_also_collapses_and_skips_the_plan_section():
    result, calls, status = _run_turn(_chain(1))

    assert len(calls) == 1
    assert result.reply == "chain done"
    assert "## Plan" not in calls[0][1]      # nothing to enumerate for one step
    assert any("(1 step)" in s for s in status), status


def test_chain_agent_is_the_one_assigned_the_most_subtasks():
    agents = [{"name": "code_agent"}, {"name": "research_agent"}]
    _, calls, _ = _run_turn(
        _chain(3, ["research_agent", "code_agent", "code_agent"]), agents)
    assert calls[0][0]["name"] == "code_agent"


def test_ties_go_to_the_agent_of_the_first_subtask():
    agents = [{"name": "code_agent"}, {"name": "research_agent"}]
    _, calls, _ = _run_turn(_chain(2, ["research_agent", "code_agent"]), agents)
    assert calls[0][0]["name"] == "research_agent"


def test_a_failing_chain_loop_still_persists_and_reports():
    async def boom(*a, **k):
        raise RuntimeError("model down")

    saved = (orchestrator.run, decomposer.decompose, decomposer.to_dag,
             routermod.log_route)
    orchestrator.run = boom
    decomposer.decompose = lambda *a, **k: _done(_Decomp())
    decomposer.to_dag = lambda d: _chain(3)
    routermod.log_route = lambda *a, **k: None
    store = FakeStore()
    try:
        engine = AdaptOrchEngine([{"name": "code_agent"}], {})
        result = asyncio.run(engine.run_turn("t", store, "a then b"))
    finally:
        (orchestrator.run, decomposer.decompose, decomposer.to_dag,
         routermod.log_route) = saved

    assert "chain failed" in result.reply
    assert result.step_results[0]["status"] == "failed"
    assert len(store.appended) == 2          # user + reply, turn not lost


async def _done(v):
    return v


# ── 2. Wide DAGs still orchestrate ────────────────────────────────────────────

def test_a_parallel_dag_does_not_take_the_collapse_path():
    dag = build([
        Subtask(id="a", description="x", agent="code_agent"),
        Subtask(id="b", description="y", agent="code_agent"),
        Subtask(id="c", description="z", agent="code_agent"),
    ])
    assert dag.omega > 1
    assert routermod.route(dag).topology is not routermod.Topology.SEQUENTIAL

    calls: list = []

    async def fake_orch_run(agent, tool_map, prompt, history, on_status):
        calls.append(prompt)
        return {"text": "step done"}

    class _Synth:
        output, consistency, rerouted, iterations = "merged", 1.0, False, 1
        operator, method = "merge", "merge"

    async def fake_synth(*a, **k):
        return _Synth()

    saved = (orchestrator.run, decomposer.decompose, decomposer.to_dag,
             synthesizer.synthesize, routermod.log_route)
    orchestrator.run = fake_orch_run
    decomposer.decompose = lambda *a, **k: _done(_Decomp())
    decomposer.to_dag = lambda d: dag
    synthesizer.synthesize = fake_synth
    routermod.log_route = lambda *a, **k: None
    try:
        engine = AdaptOrchEngine([{"name": "code_agent"}], {})
        result = asyncio.run(engine.run_turn("t", FakeStore(), "three things"))
    finally:
        (orchestrator.run, decomposer.decompose, decomposer.to_dag,
         synthesizer.synthesize, routermod.log_route) = saved

    assert len(calls) == 3 and result.reply == "merged"


# ── 3. Read-only delegation (4B) ──────────────────────────────────────────────

def test_strip_writes_keeps_only_read_tools():
    assert strip_writes(["file_tool", "shell_tool", "grep_tool", "web_fetch"]) \
        == ["grep_tool", "web_fetch"]


def test_read_only_safe_excludes_the_dangerous_and_the_recursive():
    for name in ("file_tool", "edit_tool", "shell_tool", "code_execution",
                 "memory_tool", "spawn_tool", "orchestrate_tool", "ask_user",
                 "open_app", "download_file"):
        assert name not in READ_ONLY_SAFE, name


def test_research_bundle_exists_and_is_read_only():
    assert set(TOOLSETS["research"]) <= READ_ONLY_SAFE


def _spawn(read_only):
    captured = {}

    async def fake_orch_run(agent, tool_map, user_message, history, on_status):
        captured["agent"] = agent
        captured["tool_map"] = tool_map
        captured["message"] = user_message
        return {"text": "findings"}

    all_tools = {n: {"schema": {}, "run": None} for n in
                 ("file_tool", "edit_tool", "shell_tool", "grep_tool", "web_search")}
    spawn_tool.configure(all_tools, [{
        "name": "research_agent",
        "tools": ["file_tool", "edit_tool", "shell_tool", "grep_tool", "web_search"],
    }])

    saved = orchestrator.run
    orchestrator.run = fake_orch_run
    try:
        out = asyncio.run(spawn_tool.run(
            {"agent": "research_agent", "task": "compare X and Y",
             **({"read_only": True} if read_only else {})}))
    finally:
        orchestrator.run = saved
    return out, captured


def test_read_only_spawn_gets_no_write_tools():
    out, cap = _spawn(read_only=True)

    assert out == {"result": "findings"}
    assert cap["agent"]["tools"] == ["grep_tool", "web_search"]
    # Structural, not advisory: the tool_map itself cannot reach a writer.
    assert set(cap["tool_map"]) == {"grep_tool", "web_search"}
    assert "You are read-only" in cap["message"]


def test_normal_spawn_keeps_every_tool():
    _, cap = _spawn(read_only=False)

    assert "shell_tool" in cap["agent"]["tools"] and "edit_tool" in cap["tool_map"]
    assert "You are read-only" not in cap["message"]


def test_read_only_does_not_mutate_the_registered_agent_config():
    _spawn(read_only=True)
    _, cap = _spawn(read_only=False)
    assert "edit_tool" in cap["agent"]["tools"]   # the shared config survived


if __name__ == "__main__":
    for n, f in list(globals().items()):
        if n.startswith("test_") and callable(f):
            f(); print(f"  ok  {n}")
    print("PASS: chain_collapse")
