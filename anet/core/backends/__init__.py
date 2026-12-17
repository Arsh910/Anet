"""
backends — run ANet's model calls on the user's Claude Code / Codex / Antigravity subscriptions.

ANet stays the front door and owns everything: engines, prompts, memory, tools,
the confirm gate. These backends only supply the MODEL, borrowed from a CLI the
user has already installed and logged into:

    claude_code  →  `claude -p` stream-json, ANet's tools served in-process over
                    the CLI's stdio control protocol (an "sdk" MCP server)
    codex        →  `codex app-server` JSON-RPC, ANet's tools registered as
                    dynamicTools and executed in-process on item/tool/call
    antigravity  →  `agy acp` (Agent Client Protocol), a custom agent carrying
                    ANet's prompt, ANet's tools served over a local MCP endpoint

Both are configured like any other provider:

    manager:
      provider: codex            # or claude_code
      model: gpt-6.3-astra       # optional — omit to use the CLI's default
    agents:
      code_agent: { provider: claude_code, model: sonnet }

The built-in tools of each CLI are switched off (Claude: --tools ""; Codex:
environments: []), and their own system prompts replaced with ANet's, so the
model sees only what ANet sends. Measured overhead for "hi": Claude Code ~0.7k
input tokens (vs ~52k with its defaults), Codex ~8.3k (≈99% served from cache).

Two entry points, matching the two shapes of model call ANet makes:
    complete(messages, ...)        text in, text out — decomposer, synthesizer,
                                   compression, memory, skills, diet
    run_agent(system, prompt, ...) a full tool-using turn — orchestrator.run
"""
from __future__ import annotations

from anet.core.backends.base import CliBackend, BackendError, Usage

# provider name (as written in config) → canonical backend name
_ALIASES: dict[str, str] = {
    "claude_code": "claude_code",
    "claude-code": "claude_code",
    "claudecode":  "claude_code",
    "codex":       "codex",
    "codex_cli":   "codex",
    "antigravity": "antigravity",
    "agy":         "antigravity",
    "google_antigravity": "antigravity",
}

_instances: dict[str, CliBackend] = {}


def canonical(provider: str | None) -> str | None:
    """Canonical backend name for a provider string, or None if it is not a CLI backend."""
    if not provider:
        return None
    return _ALIASES.get(str(provider).strip().lower())


def is_cli(provider: str | None) -> bool:
    return canonical(provider) is not None


def names() -> list[str]:
    return sorted(set(_ALIASES.values()))


def get(provider: str) -> CliBackend:
    """The (process-wide) backend instance for a CLI provider."""
    name = canonical(provider)
    if name is None:
        raise ValueError(f"'{provider}' is not a CLI backend (known: {', '.join(names())})")
    inst = _instances.get(name)
    if inst is None:
        if name == "claude_code":
            from anet.core.backends.claude_code import ClaudeCodeBackend
            inst = ClaudeCodeBackend()
        elif name == "antigravity":
            from anet.core.backends.antigravity import AntigravityBackend
            inst = AntigravityBackend()
        else:
            from anet.core.backends.codex import CodexBackend
            inst = CodexBackend()
        _instances[name] = inst
    return inst


def shutdown() -> None:
    """Stop long-lived backend processes (Codex app-server). Safe to call twice."""
    for inst in list(_instances.values()):
        try:
            inst.close()
        except Exception:
            pass


__all__ = ["CliBackend", "BackendError", "Usage", "canonical", "is_cli", "get", "names", "shutdown"]


# ── Stage calls ───────────────────────────────────────────────────────────────

# Auxiliary stages that should run on the backend's cheap tier when the user
# hasn't configured a model for them (mirrors stage_models._CHEAP_STAGE_DEFAULTS).
CHEAP_STAGES = frozenset({"compress", "skills", "memory", "diet", "decomposer"})

_effort_rejected: set[str] = set()


async def stage_complete(stage: str, provider: str, model: str | None,
                         messages: list[dict], *, max_tokens: int | None = None) -> str:
    """A text-only orchestration-stage call on a CLI backend, attributed to
    `stage` in the token footer. Cheap stages run at the backend's low effort
    where it has one (Codex); if the model rejects that effort it is retried
    once without, and not tried again this session."""
    from anet.core.backends.base import backend_config
    backend = get(provider)
    effort = None
    if stage in CHEAP_STAGES and backend.name not in _effort_rejected:
        effort = backend_config(backend.name).get("cheap_effort",
                                                  "low" if backend.name == "codex" else None)
    try:
        return await backend.complete(messages, model=model, max_tokens=max_tokens,
                                      stage=stage, effort=effort)
    except BackendError as exc:
        if effort and "effort" in str(exc).lower():
            _effort_rejected.add(backend.name)
            return await backend.complete(messages, model=model, max_tokens=max_tokens,
                                          stage=stage, effort=None)
        raise
