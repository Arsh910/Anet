"""
deferred_tools.py — keep rarely-used tool schemas out of every request.

Every tool schema is resent on every model call, and the front door carries ~19
tools: measured ~10k input tokens to answer "hi" on Claude Code, ~60% of it tool
schemas. Most turns use a handful of those tools, so the rest are DEFERRED: they
are listed by name + one line inside a single `use_tool` schema, and the model
fetches a full schema only when it actually wants that tool.

  use_tool(name="lsp_tool")                      -> returns lsp_tool's parameters
  use_tool(name="lsp_tool", arguments={...})     -> runs lsp_tool

Both agent loops (orchestrator for API models, cli_loop for Claude Code / Codex)
call `unwrap()` before name resolution, so a deferred call goes through the same
confirm gate, cycle detection and offload as a direct one — the proxy is only a
different way of naming the tool, never a way around the checks.

The tool list stays fixed for the whole session (no mid-session schema changes),
so the cached prompt prefix keeps hitting.
"""
from __future__ import annotations

PROXY = "use_tool"

# Tools most turns reach for. Everything else the agent has is deferred.
# Override per pack: orchestration.anet.core_tools: [...]; disable deferral
# entirely with orchestration.anet.defer_tools: false.
DEFAULT_CORE = [
    "file_tool", "edit_tool", "shell_tool", "grep_tool", "glob_tool",
    "web_search", "web_fetch", "spawn_tool", "ask_user",
]

_SUMMARY_MAX = 110


def _summary(schema: dict) -> str:
    desc = ((schema or {}).get("function") or {}).get("description") or ""
    desc = " ".join(desc.split())
    # First sentence is enough to decide whether to fetch the full schema.
    for sep in (". ", "\n"):
        if sep in desc:
            desc = desc.split(sep, 1)[0]
            break
    desc = desc.rstrip(".")
    return desc if len(desc) <= _SUMMARY_MAX else desc[:_SUMMARY_MAX].rstrip() + "…"


def split(tools: list[str], core: list[str] | None = None) -> tuple[list[str], list[str]]:
    """(core, deferred), preserving the agent's tool order. Only worth it when at
    least two tools would be deferred — one deferred tool costs more as a proxy
    plus a schema round trip than it saves."""
    core_set = set(DEFAULT_CORE if core is None else core)
    keep = [t for t in tools if t in core_set]
    rest = [t for t in tools if t not in core_set]
    if len(rest) < 2:
        return list(tools), []
    return keep, rest


def proxy_schema(deferred: list[str], tool_map: dict) -> dict:
    lines = "\n".join(f"- {t}: {_summary(tool_map[t]['schema'])}" for t in deferred)
    return {
        "type": "function",
        "function": {
            "name": PROXY,
            "description": (
                "Run one of these additional tools. First call with only `name` to "
                "get its parameters, then call again with `name` and `arguments`.\n"
                + lines
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "enum": list(deferred)},
                    "arguments": {"type": "object",
                                  "description": "The tool's arguments. Omit to get its parameters."},
                },
                "required": ["name"],
            },
        },
    }


def with_proxy(tool_map: dict, deferred: list[str]) -> dict:
    """A copy of tool_map with the proxy registered. Its own `run` only ever
    answers schema requests — real calls are unwrapped before dispatch."""
    async def _run(args: dict):
        name = (args or {}).get("name")
        return describe(name, tool_map, deferred)

    out = dict(tool_map)
    out[PROXY] = {"run": _run, "schema": proxy_schema(deferred, tool_map),
                  "deferred": list(deferred)}
    return out


def describe(name, tool_map: dict, deferred: list[str]) -> dict:
    if name not in deferred or name not in tool_map:
        return {"error": f"Unknown tool '{name}'. Available: {', '.join(deferred)}"}
    fn = tool_map[name]["schema"].get("function") or {}
    return {"tool": name, "description": fn.get("description", ""),
            "parameters": fn.get("parameters", {}),
            "next": f"Call use_tool with name='{name}' and arguments={{...}}."}


def unwrap(called_name: str, arguments: dict, tool_map: dict):
    """Translate a proxy call into the real call.

    Returns (name, args, None) to dispatch normally, or (name, args, result)
    when the call is already answered (a schema request or a bad name).
    Non-proxy calls pass through untouched.
    """
    if called_name != PROXY or PROXY not in tool_map:
        return called_name, arguments, None
    deferred = tool_map[PROXY].get("deferred") or []
    name = (arguments or {}).get("name")
    if "arguments" not in (arguments or {}) or name not in deferred:
        return called_name, arguments, describe(name, tool_map, deferred)
    inner = arguments.get("arguments")
    if not isinstance(inner, dict):
        inner = {}
    # Keep loop-injected keys (e.g. _agent_name) on the inner call.
    for k, v in arguments.items():
        if k.startswith("_"):
            inner.setdefault(k, v)
    return name, inner, None
