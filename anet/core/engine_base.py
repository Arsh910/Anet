"""
engine_base.py — shared engine infrastructure.

Defines the BaseEngine class that every orchestration engine (AdaptOrchEngine
today, future paper-based engines later) inherits from. Owns per-thread state
(turn counters, rolling summaries), the rolling-summary maintenance, and the
persistence helper. Engine-specific pipelines (e.g. AdaptOrch's 5-phase
decompose → DAG → route → execute → synthesize) live in their respective
subclasses; this file is engine-agnostic.

Per-engine entry point: subclasses must implement `run_turn`.
"""
from __future__ import annotations

import os
import sys
from dataclasses import dataclass, field

from openai import AsyncOpenAI

from anet.core.context import on_status as _status_var


# ── Manager model config (shared across engines — summary call, etc.) ─────────

def _manager_cfg() -> tuple[str, str]:
    try:
        from anet.core.config_loader import manager_config
        cfg = manager_config()
        return (cfg.get("model") or "gemini-2.5-pro"), (cfg.get("provider") or "google")
    except Exception:
        return "gemini-2.5-pro", "google"


def _manager_client() -> tuple[AsyncOpenAI, str]:
    """Client for the manager-model calls (rolling summary, etc.).

    Reads agent_runner's provider registry rather than keeping its own copy —
    otherwise a custom `providers:` entry would work for agents but fail here,
    silently falling back to google for every summary call.
    """
    model, provider = _manager_cfg()
    if provider in ("vertex_google", "vertex_anthropic", "vertex_claude"):
        from anet.core.agent_runner import build_vertex_client
        return build_vertex_client(), model

    from anet.core.agent_runner import _PROVIDERS, _DEFAULT_PROVIDER, is_cli_provider, _guard_paid
    if is_cli_provider(provider):
        from anet.core.backends.shim import CliChatClient
        return CliChatClient(provider), model  # type: ignore[return-value]
    cfg = _PROVIDERS.get(provider) or _PROVIDERS[_DEFAULT_PROVIDER]
    _guard_paid(provider if provider in _PROVIDERS else _DEFAULT_PROVIDER, "manager")
    env_key = cfg.get("env_key") or ""
    api_key = os.getenv(env_key) if env_key else None
    if env_key and not api_key:
        raise RuntimeError(f"{env_key} not set (needed for manager provider='{provider}')")
    return AsyncOpenAI(api_key=api_key or "missing", base_url=cfg["base_url"], timeout=120), model


@dataclass(frozen=True)
class ContextSettings:
    """The `context:` block of anet.config.yaml, with code defaults.

    `mode` picks the short-term memory strategy:
      • "full"   — carry the transcript verbatim, compact once at a threshold.
                   Byte-stable prefix between compactions, so provider caching
                   pays for the resends. The default.
      • "window" — the legacy small window + rolling summary. Still the right
                   choice for local/uncached models, where a resent token costs
                   full price and there is no cache to hit.
    """
    mode:            str   = "full"
    window_tokens:   int   = 120_000   # assumed model context size for budgeting
    compact_ratio:   float = 0.75      # compact past ratio * window_tokens
    keep_tail_turns: int   = 3         # user turns left verbatim after compaction
    recent_tokens:   int   = 3000      # window mode only
    min_recent:      int   = 4         # window mode only


def _context_settings() -> ContextSettings:
    try:
        from anet.core.config_loader import load
        cfg = load().get("context", {}) or {}
    except Exception:
        return ContextSettings()
    d = ContextSettings()
    try:
        mode = str(cfg.get("mode", d.mode)).lower()
        return ContextSettings(
            mode            = mode if mode in ("full", "window") else d.mode,
            window_tokens   = int(cfg.get("window_tokens",   d.window_tokens)),
            compact_ratio   = float(cfg.get("compact_ratio", d.compact_ratio)),
            keep_tail_turns = int(cfg.get("keep_tail_turns", d.keep_tail_turns)),
            recent_tokens   = int(cfg.get("recent_tokens",   d.recent_tokens)),
            min_recent      = int(cfg.get("min_recent",      d.min_recent)),
        )
    except Exception:
        return d


# ── EngineResult ──────────────────────────────────────────────────────────────

@dataclass
class EngineResult:
    reply: str
    step_results: list[dict] = field(default_factory=list)


# ── BaseEngine ────────────────────────────────────────────────────────────────

class BaseEngine:
    """Shared base for every orchestration engine.

    Holds per-thread state (turn counters, rolling summaries) and provides
    rolling-summary maintenance + the persistence helper. Subclasses implement
    `run_turn` with their own orchestration pipeline.

    API surface used by main.py:
      result = await engine.run_turn(thread_id, store, user_input)
    """

    def __init__(
        self,
        agents:        list[dict],
        tools:         dict,
        manager_tools: dict | None = None,
    ) -> None:
        self._agents       = agents
        self._agent_map    = {a["name"]: a for a in agents}
        self._tools        = tools
        self._manager_tools = manager_tools or {}
        # Incremental memory: turn counters per thread
        self._turn_counts: dict[str, int] = {}
        # Short-term memory: latest rolling summary per thread (for the agent path)
        self._summaries: dict[str, str] = {}

    # ── Internal helpers ──────────────────────────────────────────────────────

    def _notify(self, msg: str) -> None:
        _status_var.get()(msg)

    # ── Entry point — subclasses implement ────────────────────────────────────

    async def run_turn(self, thread_id: str, store, user_input: str) -> EngineResult:
        raise NotImplementedError("BaseEngine subclasses must implement run_turn")

    # ── Short-term memory (rolling summary + token-budgeted window) ───────────

    async def _maintain_summary(self, store, thread_id: str,
                                messages: list[dict]) -> tuple[str, int]:
        """Return (summary, keep_from): `messages[keep_from:]` go to the model
        verbatim, everything before is covered by `summary`.

        Dispatches on `context.mode` — threshold compaction by default, the
        legacy rolling window when a pack asks for it."""
        cfg = _context_settings()
        if cfg.mode == "window":
            return await self._maintain_summary_window(store, thread_id, messages, cfg)
        return await self._maintain_summary_full(store, thread_id, messages, cfg)

    async def _maintain_summary_full(self, store, thread_id: str,
                                     messages: list[dict],
                                     cfg: ContextSettings) -> tuple[str, int]:
        """Threshold compaction. Between compactions this is a pure read: the
        SAME (summary, keep_from) comes back turn after turn, which is what keeps
        the prompt prefix byte-stable and the provider cache hitting. Exactly one
        LLM call happens, on the turn the threshold is crossed.
        """
        from anet.core import context_window as cw

        try:
            summary, count = await store.get_summary(thread_id)
        except Exception:
            summary, count = "", 0
        count = max(0, min(count, len(messages)))

        should, new_keep = cw.plan_compaction(
            messages, count, cfg.window_tokens, cfg.compact_ratio, cfg.keep_tail_turns,
        )
        if not should:
            self._summaries[thread_id] = summary
            return summary, count

        self._notify("compacting conversation...")
        folded = summary
        try:
            from anet.core.AdaptOrch.stage_models import stage_call
            # Normally one call; a very large region folds in sequential chunks,
            # each taking the previous chunk's output as its prior summary.
            for chunk in cw.chunk_overflow(messages[count:new_keep]):
                out = await stage_call(
                    "compress", cw.build_compaction_messages(folded, chunk),
                    max_tokens=1500,
                )
                if out:
                    folded = out
        except Exception as exc:
            # Never advance past unsummarised turns — better an over-budget
            # prompt than a silently dropped stretch of conversation.
            print(f"[engine] compaction skipped: {exc}", file=sys.stderr)
            self._summaries[thread_id] = summary
            return summary, count

        if folded == summary:
            self._summaries[thread_id] = summary
            return summary, count   # summariser produced nothing usable

        await store.set_summary(thread_id, folded, new_keep)
        self._summaries[thread_id] = folded
        return folded, new_keep

    async def _maintain_summary_window(self, store, thread_id: str,
                                       messages: list[dict],
                                       cfg: ContextSettings) -> tuple[str, int]:
        """Legacy mode: a small verbatim window with a rolling summary that
        absorbs whatever overflows it, recomputed every turn.
        """
        from anet.core import context_window as cw

        recent_tokens, min_recent = cfg.recent_tokens, cfg.min_recent
        try:
            summary, count = await store.get_summary(thread_id)
        except Exception:
            summary, count = "", 0
        count = max(0, min(count, len(messages)))

        keep_from, overflow = cw.plan_window(messages, recent_tokens, min_recent, count)

        if overflow:
            try:
                client, model = _manager_client()
                msgs = cw.build_summary_messages(summary, overflow)
                # Cache the fixed summariser system prompt for repeated overflows.
                from anet.core.agent_runner import _supports_anthropic_cache, _cache_system_message
                _, provider = _manager_cfg()
                if _supports_anthropic_cache(provider, model):
                    msgs = _cache_system_message(msgs)
                resp = await client.chat.completions.create(
                    model=model, temperature=0, max_tokens=700, messages=msgs,
                )
                from anet.core import tokens as _tok
                _tok.record(resp, stage="compress")
                new_summary = (resp.choices[0].message.content or "").strip()
                if new_summary:
                    summary = new_summary
                    await store.set_summary(thread_id, summary, keep_from)
                else:
                    keep_from = count  # empty summary → keep overflow verbatim
            except Exception as exc:
                # Summariser unavailable → don't advance past what's summarised, so
                # no turn is dropped from view without coverage (may exceed budget).
                print(f"[engine] summary update skipped: {exc}", file=sys.stderr)
                keep_from = count

        self._summaries[thread_id] = summary
        return summary, keep_from

    # ── Persistence helper ────────────────────────────────────────────────────

    @staticmethod
    async def _persist(store, thread_id: str, user_input: str, reply: str,
                       is_async_resume: bool) -> None:
        if not is_async_resume:
            await store.append(thread_id, "user", user_input)
        await store.append(thread_id, "assistant", reply)
