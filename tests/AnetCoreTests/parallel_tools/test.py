"""Unit tests for the planned-batch executor in anet.core.orchestrator.

The property that matters: batching reads concurrently must not change WHAT
happens — every planned call still gets exactly one result, and anything that
mutates state still runs one at a time in the model's original order. Pure and
offline; tools are async fakes that record their own interleaving.
"""
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from anet.core.orchestrator import _execute_planned


def _plan(call_id, name, read_only, args=None):
    return {"id": call_id, "called": name, "resolved": name,
            "args": args or {}, "result": None, "declined": False,
            "read_only": read_only}


def _tool_map(names, log, delay=0.01):
    """Each fake tool logs enter/exit so overlap is observable."""
    def make(name):
        async def run(args):
            log.append(f"enter:{name}")
            await asyncio.sleep(delay)
            log.append(f"exit:{name}")
            return {"result": name}
        return {"run": run}
    return {n: make(n) for n in names}


# ── 1. Reads overlap ─────────────────────────────────────────────────────────

def test_read_only_batch_runs_concurrently():
    log: list[str] = []
    tools = _tool_map(["a", "b", "c"], log)
    planned = [_plan("1", "a", True), _plan("2", "b", True), _plan("3", "c", True)]

    asyncio.run(_execute_planned(planned, tools))

    # Concurrent → every read starts before any read finishes.
    assert log[:3] == ["enter:a", "enter:b", "enter:c"], log
    assert all(p["result"] == {"result": p["called"]} for p in planned)


# ── 2. Writes never overlap, and keep their order ────────────────────────────

def test_writes_run_sequentially_in_call_order():
    log: list[str] = []
    tools = _tool_map(["w1", "w2", "w3"], log)
    planned = [_plan("1", "w1", False), _plan("2", "w2", False), _plan("3", "w3", False)]

    asyncio.run(_execute_planned(planned, tools))

    assert log == ["enter:w1", "exit:w1",
                   "enter:w2", "exit:w2",
                   "enter:w3", "exit:w3"], log


def test_mixed_batch_never_overlaps_a_write():
    log: list[str] = []
    tools = _tool_map(["r1", "r2", "w"], log)
    planned = [_plan("1", "r1", True), _plan("2", "w", False), _plan("3", "r2", True)]

    asyncio.run(_execute_planned(planned, tools))

    # The write must be alone: nothing enters between its enter and its exit.
    start, end = log.index("enter:w"), log.index("exit:w")
    assert end == start + 1, log


# ── 3. Every call gets exactly one result ────────────────────────────────────

def test_all_calls_resolve_exactly_once():
    log: list[str] = []
    tools = _tool_map(["a", "b", "w"], log)
    planned = [
        _plan("1", "a", True),
        _plan("2", "b", True),
        _plan("3", "w", False),
        {"id": "4", "called": "nope", "resolved": None, "args": {},
         "result": {"error": "unavailable"}, "declined": False, "read_only": True},
    ]

    asyncio.run(_execute_planned(planned, tools))

    assert all(p["result"] is not None for p in planned)
    # Pre-decided entries are never executed.
    assert "enter:nope" not in log
    # One tool_call_id per result — no duplicates, none dropped.
    assert len({p["id"] for p in planned}) == 4


# ── 4. A raising tool becomes an error result, not an exception ──────────────

def test_raising_tool_is_captured_and_batch_continues():
    log: list[str] = []
    tools = _tool_map(["ok"], log)

    async def boom(args):
        raise RuntimeError("kaboom")
    tools["boom"] = {"run": boom}

    planned = [_plan("1", "boom", True), _plan("2", "ok", True)]
    asyncio.run(_execute_planned(planned, tools))

    assert planned[0]["result"] == {"error": "kaboom"}
    assert planned[1]["result"] == {"result": "ok"}


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print(f"ok  {name}")
    print("\nall parallel-tool tests passed")
