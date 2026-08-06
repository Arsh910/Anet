"""
orchestrate_tool — hand a multi-part sub-problem to an orchestration engine.

The counterpart to spawn_tool. spawn_tool delegates to ONE specialist; this
delegates to a whole engine (AdaptOrch / QweenBee), which decomposes the task,
builds a dependency DAG, routes each part to an agent, and synthesises the
results.

Why it exists: engines used to be the front door — every turn, however small,
paid the decomposer tax and risked a one-command task fanning out into a
three-subtask multi-agent plan. Now anet's own loop is the front door and
orchestration is opt-in, invoked from inside that loop when the agent judges
the task genuinely needs several interdependent parts.

Engine choice comes from orchestration.delegate_engine (default 'adaptorch');
orchestration.engine keeps selecting the FRONT DOOR, so the two are
independent — the main loop up front, adaptorch for delegation.

Recursion guard: shares spawn_tool's depth ContextVar, so an engine's own
sub-agents (which run at depth >= 1) cannot orchestrate again. One counter
governs both delegation paths; no engine-inside-engine-inside-engine.

Wired up at startup via configure(tool_map, agents), same as spawn_tool.
"""
from __future__ import annotations

import uuid

_tool_map: dict = {}
_agents:   list = []

SCHEMA: dict = {
    "type": "function",
    "function": {
        "name": "orchestrate_tool",
        "description": (
            "Delegate a LARGE, multi-part sub-problem to an orchestration engine. It "
            "decomposes the task, runs the parts across several specialist agents "
            "(in parallel where they are independent), and returns one synthesised "
            "result. Costs a planning pass, so use it only when the work genuinely "
            "has several interdependent parts. For a single piece of work that one "
            "specialist can finish, use spawn_tool instead. For anything you can do "
            "yourself with your own tools, just do it."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "task": {
                    "type": "string",
                    "description": (
                        "The sub-problem to orchestrate, stated in full. The engine "
                        "starts with no knowledge of your conversation — spell out "
                        "the goal and what 'done' looks like."
                    ),
                },
                "context": {
                    "type": "string",
                    "description": (
                        "Optional context to pass down (file paths, prior findings, "
                        "constraints, things already tried)."
                    ),
                },
            },
            "required": ["task"],
        },
    },
}


def configure(tool_map: dict, agents: list) -> None:
    """Called from app.py after _merge_all(), same as spawn_tool.configure."""
    global _tool_map, _agents
    _tool_map = tool_map
    _agents   = agents


class _ScratchStore:
    """In-memory stand-in for ConversationStore, scoped to one orchestration.

    The engine gets a clean thread: no history bleeding in, and nothing written
    to the real conversation db. Implements exactly the four methods engines
    touch (load / append / get_summary / set_summary).
    """

    def __init__(self) -> None:
        self._messages: list[dict] = []
        self._summary = ""
        self._count = 0

    async def load(self, _thread_id: str) -> list[dict]:
        return list(self._messages)

    async def append(self, _thread_id: str, role: str, content: str) -> None:
        self._messages.append({"role": role, "content": content})

    async def get_summary(self, _thread_id: str) -> tuple[str, int]:
        return self._summary, self._count

    async def set_summary(self, _thread_id: str, summary: str,
                          summarized_count: int) -> None:
        self._summary, self._count = summary, summarized_count


def _delegate_engine_name() -> str:
    """orchestration.delegate_engine -> 'adaptorch'. Deliberately NOT
    orchestration.engine: that one picks the front door, and 'anet' there must
    not make this tool a no-op that just runs another plain agent loop."""
    try:
        from anet.core.config_loader import load
        name = ((load() or {}).get("orchestration") or {}).get("delegate_engine")
    except Exception:
        name = None
    name = str(name or "adaptorch").lower()
    return name if name in ("adaptorch", "qweenbee") else "adaptorch"


def _build_engine():
    name = _delegate_engine_name()
    if name == "qweenbee":
        from anet.QweenBee.coordinator import QweenBeeEngine
        return QweenBeeEngine(_agents, _tool_map, manager_tools={})
    from anet.core.AdaptOrch.coordinator import AdaptOrchEngine
    return AdaptOrchEngine(_agents, _tool_map, manager_tools={})


async def run(params: dict) -> dict:
    task    = (params.get("task") or "").strip()
    context = (params.get("context") or "").strip()

    if not task:
        return {"error": "task is required"}
    if not _agents:
        return {"error": "orchestrate_tool is not configured (no agents available)."}

    # Recursion guard — shared with spawn_tool so both delegation paths count
    # against one depth. Only the top-level agent loop may orchestrate.
    from anet.AnetTools.spawn_tool import _spawn_depth
    depth = _spawn_depth.get()
    if depth >= 1:
        return {
            "error": (
                "Cannot orchestrate from inside a delegated task — you are already "
                "running as a sub-agent. Do the work with your own tools, or use "
                "spawn_tool for a single specialist."
            )
        }

    message = f"{task}\n\nContext from parent agent:\n{context}" if context else task

    from anet.core.context import on_status as _status_var
    _status_var.get()(f"orchestrate: handing off to {_delegate_engine_name()}...")

    token = _spawn_depth.set(depth + 1)
    try:
        engine = _build_engine()
        result = await engine.run_turn(f"orchestrate-{uuid.uuid4().hex[:8]}",
                                       _ScratchStore(), message)
    except Exception as exc:
        return {"error": f"Orchestration failed: {exc}"}
    finally:
        _spawn_depth.reset(token)

    text = (getattr(result, "reply", "") or "").strip()
    if not text:
        return {"error": "Orchestration returned no output."}
    return {"result": text}
