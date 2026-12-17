"""
pack_setup.py — build the active pack's setup: agents, tools and the engine.

One place for what the CLI does at startup (and on a hot reload), so anything
else that wants "the pack exactly as the CLI runs it" — the SWE-bench runner,
for one — builds the same thing instead of an approximation:

  1. ExTools + ExAgents from exanet.config.yaml (and each ExAgent's .env)
  2. extra tools / MCP servers / task types attached to built-in agents
  3. anet.config.yaml model/provider/max_steps per agent, else the manager's
  4. MCP servers connected for every agent that lists one
  5. each agent's tools resolved (COMMON baseline + toolsets + explicit)
  6. delegation tools (spawn / orchestrate) wired to the live agent pool
  7. the engine named by orchestration.engine
"""
from __future__ import annotations

_ENGINE_ALIASES = {"solo": "anet"}
ENGINES = ("anet", "adaptorch", "qweenbee")


def normalize_engine(name) -> str:
    """Lowercase, resolve legacy aliases, fall back to the main loop."""
    name = _ENGINE_ALIASES.get(str(name).lower(), str(name).lower())
    return name if name in ENGINES else "anet"


def active_engine() -> str:
    """orchestration.engine for the current pack."""
    try:
        from anet.core.config_loader import load
        return normalize_engine(((load() or {}).get("orchestration") or {}).get("engine", "anet"))
    except Exception:
        return "anet"


async def build_setup(base_agents: list[dict], tool_map: dict) -> tuple[list[dict], dict, dict, int]:
    """Load all agents and tools: built-ins + ExTools/ExAgents + MCP.
    base_agents are the enabled built-ins; tool_map is load_tools().
    Returns (agents, tools, manager_tools, external_agent_count)."""
    from anet.core import paths as _anet_paths
    from anet.core.ex_loader import (load_ex_tools, load_ex_agents,
                                     get_extra_for_builtins, get_builtin_attachments)
    from anet.core.mcp_loader import load_mcp_tools_for_agents
    from anet.core.config_loader import manager_config

    # ── 1. ExTools from exanet.config.yaml ───────────────────────────────────
    ex_tools = load_ex_tools()

    # ── 2. ExAgents from exanet.config.yaml ──────────────────────────────────
    ex_agents = load_ex_agents()

    # ── 3. Load .env files for ExAgents that have one ─────────────────────────
    _exagents_dir = _anet_paths.exagents_dir()
    for agent in ex_agents:
        env_file = _exagents_dir / agent["name"] / ".env"
        if env_file.exists():
            from dotenv import load_dotenv as _ldenv
            _ldenv(env_file, override=True)

    # ── 4. Merge all tools ────────────────────────────────────────────────────
    combined_tools = {**tool_map, **ex_tools}

    # ── 5. Apply extra_tools/mcp/task_types to built-ins ──────────────────────
    # Sources: anet.config.yaml (user-managed) + exanet.config.yaml
    # `attach:` (written by the smiths, which never touch anet.config.yaml).
    extra_map = get_extra_for_builtins()
    for _name, _att in get_builtin_attachments().items():
        _e = extra_map.setdefault(_name, {"tools": [], "mcp": [], "task_types": []})
        _e["tools"] = list(_e.get("tools") or []) + _att.get("tools", [])
        _e["mcp"]   = list(_e.get("mcp") or []) + _att.get("mcp", [])
    merged_builtins = [dict(a) for a in base_agents]
    # Re-apply anet.config.yaml model/provider/max_steps here (not just at
    # agents_config import): a /settings edit clears the config cache and
    # rebuilds via this function, but the module-level AGENTS list keeps its
    # startup values — so without this, model edits need a restart.
    try:
        from anet.core.config_loader import agent_overrides as _ovr
        _ov = _ovr()
        for agent in merged_builtins:
            _patch = _ov.get(agent["name"], {})
            for _k in ("model", "provider", "max_steps"):
                if _k in _patch:
                    agent[_k] = _patch[_k]
    except Exception:
        pass
    # An agent with no model/provider of its own runs on the manager's
    # (as documented). Without this it fell through to agent_runner's
    # openrouter default — a paid API on a subscription-only setup.
    try:
        _mgr = manager_config() or {}
        for agent in merged_builtins:
            if not agent.get("provider") and _mgr.get("provider"):
                agent["provider"] = _mgr["provider"]
                if not agent.get("model"):
                    agent["model"] = _mgr.get("model")
    except Exception:
        pass
    for agent in merged_builtins:
        extra = extra_map.get(agent["name"], {})
        for t in extra.get("tools", []):
            existing = agent.get("tools") or []
            if t not in existing:
                agent["tools"] = existing + [t]
        for tt in extra.get("task_types", []):
            if tt not in agent.get("task_types", []):
                agent["task_types"] = agent.get("task_types", []) + [tt]
        if extra.get("mcp"):
            agent["mcp"] = list(agent.get("mcp") or []) + extra["mcp"]

    # ── 6. All agents combined ────────────────────────────────────────────────
    all_agents = merged_builtins + ex_agents

    # ── 7. Connect MCP servers for every agent that needs them ────────────────
    mcp_tools = await load_mcp_tools_for_agents(all_agents)
    combined_tools.update(mcp_tools)

    # ── 7.5 Resolve each agent's tools: COMMON baseline + toolset
    # bundles + explicit tools (see anet.AnetTools.toolsets). Every agent —
    # built-in or user-added — gets the common baseline so none is helpless;
    # co-used tools travel together via bundles. Filtered to what actually
    # loaded so a bundle naming an unavailable tool is harmless.
    from anet.AnetTools.toolsets import expand_tools as _expand_tools
    for agent in all_agents:
        # `no_common: True` opts an agent out of even the COMMON baseline —
        # for a pure-reasoning role (e.g. the checker: verify from the
        # executor's output, never act) whose context must stay tool-free.
        resolved = _expand_tools(agent, include_common=not agent.get("no_common", False))
        agent["tools"] = [t for t in resolved if t in combined_tools]

    # ── Configure the delegation tools with live agents + tools ───────────────
    try:
        from anet.AnetTools.spawn_tool import configure as _cfg_spawn
        _cfg_spawn(combined_tools, all_agents)
    except Exception:
        pass
    try:
        from anet.AnetTools.orchestrate_tool import configure as _cfg_orch
        _cfg_orch(combined_tools, all_agents)
    except Exception:
        pass

    # The manager gets NO direct tools. Memory is handled conversationally:
    # facts the user mentions are captured by background extraction, and recall
    # comes from the profile/memories injected into the planner prompt — so the
    # planner only ever returns a plan or a simple reply, never a (mis)fired
    # tool call. (Giving it memory_tool made it spuriously tool-call non-memory
    # requests and collapse to "Done.".)
    manager_tools: dict = {}
    return all_agents, combined_tools, manager_tools, len(ex_agents)


def make_engine(agents: list[dict], tools: dict, manager_tools: dict, name: str | None = None):
    """Build what handles a turn: `name`, else orchestration.engine in
    anet.config.yaml: 'anet' (default — the main agent loop, which delegates
    on demand via spawn_tool / orchestrate_tool), 'adaptorch' (the
    task-adaptive 5-phase pipeline as the entry gate) or 'qweenbee'.

    The main loop is the default because decomposing EVERY turn up front
    costs a fixed classification tax and fans simple one-command tasks out
    into multi-agent plans. The orchestrating engines are still reachable
    from inside it — orchestrate_tool spins up orchestration.delegate_engine
    on a scoped sub-problem when the agent judges it worthwhile."""
    name = normalize_engine(name) if name else active_engine()
    if name == "qweenbee":
        from anet.QweenBee.coordinator import QweenBeeEngine
        return QweenBeeEngine(agents, tools, manager_tools=manager_tools)
    if name == "anet":
        from anet.core.anet_loop import AnetLoop
        return AnetLoop(agents, tools, manager_tools=manager_tools)
    from anet.core.AdaptOrch.coordinator import AdaptOrchEngine
    return AdaptOrchEngine(agents, tools, manager_tools=manager_tools)
