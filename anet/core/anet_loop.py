"""
anet_loop.py — the main agent loop. Not an engine: the front door itself.

AnetLoop answers every turn with a single pass through the standard agent loop
(orchestrator.run): the model sees the persona, the conversation window, and a
curated toolset, then replies or calls tools until done. No decomposer, no
routing, no synthesis up front — the fixed per-turn classification cost the
orchestrating engines pay (measured: AdaptOrch's decomposer spends ~720 tokens
to answer "hi" before any real work starts) is zero here.

It still inherits BaseEngine, which owns the rolling summary and persistence
every turn needs. That is plumbing, not a claim that this is one of the
orchestration engines — AdaptOrch and QweenBee are now things the loop CALLS
(via orchestrate_tool), not things that call it.

Toolset defaults to filesystem + shell + web + code_intel + verify plus the
COMMON baseline — NOT every loaded tool. Merging every tool (including MCP
servers wired for one specialist's narrow purpose) was tried first and measured
at ~18.9k input tokens for a plain "hello" with no prompt caching to soften it
on non-Claude models — worse than the decomposer tax this design exists to
avoid. Overridable per pack via orchestration.anet.{toolsets,tools}.

Delegation is opt-in, per turn, never forced: spawn_tool hands one piece of
work to a specialist, orchestrate_tool hands a genuinely multi-part problem to
an orchestration engine.
"""
from __future__ import annotations

import os

from anet.core import deferred_tools, orchestrator
from anet.core.engine_base import BaseEngine, EngineResult
from anet.core.context import on_status as _status_var


_ROLE = (
    "You are {name}, a capable general assistant with tools for web "
    "research, file operations, shell commands, and code intelligence. "
    "Answer directly when you can; use tools when the task needs them. "
    "Prefer the fewest tool calls that finish the job — for an open-ended "
    "question, gather enough to answer well and then stop rather than "
    "exhaustively searching.\n\n"
    "DELEGATION — try these in order, and stop at the first that fits:\n"
    "1. Do it yourself. You have file, shell, web and code tools; most tasks "
    "are a few tool calls. Delegating something you could have run yourself "
    "costs far more time and tokens than doing it.\n"
    "2. spawn_tool — one piece of work that needs a specialist's skills. For "
    "research/analysis delegations pass read_only=true; keep writes in your "
    "own hands.\n"
    "3. orchestrate_tool — only for a genuinely large problem with several "
    "interdependent parts that need planning across multiple agents. It runs "
    "a full decompose-plan-execute-synthesise pipeline, so it is the most "
    "expensive option; never use it for a task that is really one command.\n\n"
    "BATCH INDEPENDENT CALLS — when you need several lookups with no dependency "
    "between them (multiple file reads, searches, or fetches), issue them as "
    "multiple tool calls in a SINGLE response; they execute concurrently. Only "
    "serialize calls whose inputs depend on a previous call's output."
)

_DEFAULT_TOOLSETS = ["filesystem", "shell", "web", "code_intel", "verify"]

# CodeAct (Wang et al., ICML 2024, arXiv:2402.01030): letting the agent express a
# multi-step action as ONE Python snippet instead of N JSON tool-call round trips
# cut actions ~30% on their benchmarks. ANet already has the sandbox, so this is
# purely a prompt policy — opt in per pack with orchestration.anet.style: codeact.
# Off by default: the system prompt must stay byte-identical for existing users,
# or every one of their sessions starts from a cold prompt cache.
_CODEACT_BLOCK = (
    "EXECUTION STYLE: when a task needs several related file/data operations, "
    "prefer ONE code_execution call whose Python script does them all (read, "
    "transform, write, print a summary), over many single-step tool calls. "
    "Print everything you need to see — only stdout comes back. Still use "
    "dedicated tools for single-step actions and anything interactive."
)

# Step budget. Deliberately well below code_agent's 60: that cap exists for
# grinding through a repo, where every step is aimed at a concrete goal. A
# generalist answering an open-ended question ("what's the news?") has no such
# stopping point, and each extra tool result is resent on every later step —
# so a loose cap compounds. Measured: 13 steps (9 searches + 2 fetches, 214.6k
# input) on a news query that a specialist with max_steps=10 finished in 3.
# Orchestrated engines get this ceiling for free by routing to a bounded
# specialist; the main loop has to set it explicitly.
# Raised from 20 when this became the front door: it now carries long tasks that
# used to be routed away to a specialist. Delegation absorbs the genuinely long
# tail (spawn_tool / orchestrate_tool run their own budgets), so this only has
# to cover the work the loop keeps for itself.
# Raise via orchestration.anet.max_steps for genuinely long single-agent work.
_DEFAULT_MAX_STEPS = 30


def _loop_settings() -> dict:
    """The orchestration.anet block, falling back to the legacy
    orchestration.solo name so packs written before the rename keep working."""
    try:
        from anet.core.config_loader import load
        orch = (load() or {}).get("orchestration") or {}
    except Exception:
        return {}
    return orch.get("anet") or orch.get("solo") or {}


def _loop_config() -> dict:
    """orchestration.anet.{model,provider,max_steps} -> manager -> defaults."""
    cfg = _loop_settings()
    try:
        from anet.core.config_loader import manager_config
        mgr = manager_config() or {}
    except Exception:
        mgr = {}
    return {
        "model":     cfg.get("model")    or mgr.get("model")    or "gemini-2.5-flash",
        "provider":  cfg.get("provider") or mgr.get("provider") or "openrouter",
        "max_steps": int(cfg.get("max_steps") or _DEFAULT_MAX_STEPS),
    }


def _loop_toolsets() -> tuple[list[str], list[str]]:
    """orchestration.anet.{toolsets,tools} -> the curated default. An
    explicit [] for toolsets means "none" (not "unset, use default") — only
    a missing/non-list key falls back."""
    cfg = _loop_settings()
    toolsets = cfg.get("toolsets")
    if not isinstance(toolsets, list):
        toolsets = list(_DEFAULT_TOOLSETS)
    extra = cfg.get("tools")
    if not isinstance(extra, list):
        extra = []
    return list(toolsets), list(extra)


def _build_agent(tools: dict) -> dict:
    """The synthetic generalist agent: persona + role, a curated toolset
    filtered to what's actually loaded."""
    from anet.AnetTools.toolsets import expand_tools

    name = os.getenv("ASSISTANT_NAME", "Anet")
    system = _ROLE.format(name=name)
    try:
        from anet.core.config_loader import load_soul
        soul = load_soul()
        if soul:
            system = f"{soul}\n\n{system}"
    except Exception:
        pass

    toolsets, extra_tools = _loop_toolsets()
    resolved = expand_tools({"toolsets": toolsets, "tools": extra_tools})

    # CodeAct: the policy is useless without the sandbox, so pull code_execution
    # in even if the configured toolsets left it out.
    if str(_loop_settings().get("style", "react")).lower() == "codeact":
        system = f"{system}\n\n{_CODEACT_BLOCK}"
        if "code_execution" not in resolved:
            resolved.append("code_execution")

    agent_tools = [t for t in resolved if t in tools]

    # Deferred tools: rarely-used schemas sit behind one `use_tool` entry
    # instead of riding on every request (see deferred_tools.py).
    settings = _loop_settings()
    deferred: list[str] = []
    if settings.get("defer_tools", True) is not False:
        core = settings.get("core_tools")
        agent_tools, deferred = deferred_tools.split(
            agent_tools, core if isinstance(core, list) else None)
        if deferred:
            agent_tools.append(deferred_tools.PROXY)

    cfg = _loop_config()
    return {
        "name": "anet",
        "system_prompt": system,
        "tools": agent_tools,
        "deferred_tools": deferred,
        "model": cfg["model"],
        "provider": cfg["provider"],
        "max_steps": cfg["max_steps"],
    }


def _emit(text: str) -> None:
    """Stream the finished reply once through the token sink (orchestrator.run
    is not itself streaming; without this the live preview would stay empty
    until the turn fully completes). Same helper QweenBee's coordinator uses
    for the same reason — its reply is also a non-streamed final text."""
    try:
        from anet.core.context import on_token
        if text:
            on_token.get()(text)
    except Exception:
        pass


class AnetLoop(BaseEngine):
    async def run_turn(self, thread_id: str, store, user_input: str) -> EngineResult:
        on_status = _status_var.get()
        history: list[dict] = []
        trajectory: list[dict] = []
        try:
            messages = await store.load(thread_id)
            convo = messages + [{"role": "user", "content": user_input}]
            summary, keep_from = await self._maintain_summary(store, thread_id, convo)

            # History = rolling summary (as a user/assistant pair, only when
            # non-empty) + the verbatim recent window, minus the current
            # user_input (orchestrator.run appends that itself). `convo` now
            # carries the previous turns' tool-call and tool-result messages too;
            # they pass through verbatim and in order, which is the whole point.
            if summary.strip():
                history.append({"role": "user",
                                "content": f"[Summary of earlier conversation]\n{summary.strip()}"})
                history.append({"role": "assistant", "content": "Understood."})
            history.extend(convo[keep_from:-1])

            agent = _build_agent(self._tools)
            tool_map = (deferred_tools.with_proxy(self._tools, agent["deferred_tools"])
                        if agent["deferred_tools"] else self._tools)
            on_status("anet: thinking...")
            result = await orchestrator.run(agent, tool_map, user_input, history, on_status)
            reply = (result or {}).get("text", "") or "Done."
            trajectory = (result or {}).get("trajectory") or []
        except Exception as exc:
            self._notify(f"anet: error ({exc})")
            reply = f"Sorry — something went wrong while handling that turn: {exc}"

        # Persist AS SENT, append-only. Everything the orchestrator added past the
        # history it was handed — the user message including its per-turn
        # skill/memory block, every tool call, every tool result, the reply. The
        # block is deliberately NOT stripped: replaying byte-identical messages is
        # what makes the provider cache hit next turn.
        try:
            if trajectory:
                for m in trajectory[len(history):]:
                    await store.append_message(thread_id, m)
            else:
                # No trajectory (the turn blew up before/inside orchestrator.run)
                # — fall back to the plain pair so no turn is ever lost.
                await self._persist(store, thread_id, user_input, reply, False)
        except Exception:
            pass
        _emit(reply)
        return EngineResult(reply=reply)
