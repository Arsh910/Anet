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


def _handoff(on: bool):
    """Set orchestration.chain_handoff for one test."""
    from contextlib import contextmanager

    @contextmanager
    def cm():
        saved = coordmod._chain_handoff_enabled
        coordmod._chain_handoff_enabled = lambda: on
        try:
            yield
        finally:
            coordmod._chain_handoff_enabled = saved
    return cm()


_POOL = [{"name": "code_agent"}, {"name": "research_agent"}, {"name": "checker_agent"}]


def test_mixed_chain_hands_over_where_the_agent_changes():
    chain = _chain(4, ["research_agent", "code_agent", "code_agent", "checker_agent"])
    with _handoff(True):
        result, calls, status = _run_turn(chain, _POOL)
    assert [a["name"] for a, _ in calls] == ["research_agent", "code_agent", "checker_agent"]
    first, second, last = (p for _, p in calls)
    assert all("do a, then b, then c" in p for p in (first, second, last))
    assert "Already done" not in first and "- code_agent: step 1" in first
    assert "## Already done by research_agent\nchain done" in second
    assert "1. step 1\n2. step 2" in second and "1. step 0" not in second
    assert "You write the answer" in last and "You write the answer" not in second
    assert result.reply == "chain done" and len(result.step_results) == 3
    assert any("research_agent → code_agent → checker_agent" in s for s in status), status


def test_handoff_groups_by_resolved_agent():
    # An unknown or missing agent falls back to code_agent: still one loop.
    with _handoff(True):
        _, calls, _ = _run_turn(_chain(3, ["code_agent", "", "nope"]), _POOL)
    assert len(calls) == 1


def test_handoff_stops_at_the_first_failure():
    seen = []

    async def flaky(agent, tool_map, prompt, history, on_status):
        seen.append(agent["name"])
        raise RuntimeError("not logged in")

    saved = (orchestrator.run, decomposer.decompose, decomposer.to_dag, routermod.log_route)
    orchestrator.run = flaky
    decomposer.decompose = lambda *a, **k: _done(_Decomp())
    decomposer.to_dag = lambda d: _chain(2, ["research_agent", "code_agent"])
    routermod.log_route = lambda *a, **k: None
    store = FakeStore()
    try:
        with _handoff(True):
            result = asyncio.run(AdaptOrchEngine(_POOL, {}).run_turn("t", store, "x"))
    finally:
        (orchestrator.run, decomposer.decompose, decomposer.to_dag, routermod.log_route) = saved
    assert seen == ["research_agent"]
    assert result.reply == "[chain failed: research_agent: not logged in]"
    assert len(store.appended) == 2


def _verified_chain(verdict, boom=False):
    """research → code → checker, where the checker returns `verdict`."""
    seen = []

    async def run(agent, tool_map, prompt, history, on_status):
        seen.append((agent["name"], prompt))
        if agent.get("verifier"):
            if boom:
                raise RuntimeError("no checker")
            return {"text": verdict}
        return {"text": f"{agent['name']} answer {len(seen)}"}

    saved = (orchestrator.run, decomposer.decompose, decomposer.to_dag, routermod.log_route)
    orchestrator.run = run
    decomposer.decompose = lambda *a, **k: _done(_Decomp())
    decomposer.to_dag = lambda d: _chain(3, ["research_agent", "code_agent", "checker_agent"])
    routermod.log_route = lambda *a, **k: None
    pool = [{"name": "code_agent"}, {"name": "research_agent"},
            {"name": "checker_agent", "verifier": True}]
    try:
        with _handoff(True):
            result = asyncio.run(AdaptOrchEngine(pool, {}).run_turn("t", FakeStore(), "x"))
    finally:
        (orchestrator.run, decomposer.decompose, decomposer.to_dag, routermod.log_route) = saved
    return result, seen


def test_a_verifier_never_writes_the_reply():
    result, seen = _verified_chain('{"status": "success", "reason": "ok"}')
    assert result.reply == "code_agent answer 2" and len(seen) == 3
    assert "You write the answer" in seen[1][1]
    assert "Judge whether" in seen[2][1]


def test_an_objection_gets_one_correction():
    result, seen = _verified_chain('{"status":"partial","adjustment":"add units"}')
    assert [n for n, _ in seen] == ["research_agent", "code_agent", "checker_agent", "code_agent"]
    assert result.reply == "code_agent answer 4" and "add units" in seen[3][1]


def test_unclear_or_failed_reviews_keep_the_answer():
    for kw in ({"verdict": '{"status":"inconclusive"}'}, {"verdict": "looks fine"},
               {"verdict": "", "boom": True}):
        result, seen = _verified_chain(**kw)
        assert result.reply == "code_agent answer 2" and len(seen) == 3


def test_the_real_checker_is_marked_as_a_verifier():
    from anet.AnetAgents.agents_config import AGENTS
    assert [a["name"] for a in AGENTS if a.get("verifier")] == ["checker_agent"]


def test_long_handoffs_are_cut():
    p = coordmod._handoff_prompt("u", "", [{"agent": "a", "result": "x" * 20000}],
                                 [Subtask(id="s", description="d", agent="b")], None)
    assert p.count("x") < coordmod._HANDOFF_CHARS + 50 and "[... cut]" in p


def test_chain_agent_is_the_one_assigned_the_most_subtasks():
    agents = [{"name": "code_agent"}, {"name": "research_agent"}]
    with _handoff(False):
        _, calls, _ = _run_turn(
            _chain(3, ["research_agent", "code_agent", "code_agent"]), agents)
    assert len(calls) == 1
    assert calls[0][0]["name"] == "code_agent"


def test_ties_go_to_the_agent_of_the_first_subtask():
    agents = [{"name": "code_agent"}, {"name": "research_agent"}]
    with _handoff(False):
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
    # every parallel agent sees the user's own words, then its own part
    for prompt, part in zip(sorted(calls, key=lambda c: c[-1]), "xyz"):
        assert prompt.index("three things") < prompt.index(f"## Your task\n{part}")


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
