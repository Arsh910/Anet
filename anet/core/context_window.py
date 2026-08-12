"""
context_window.py — short-term (working) memory: a token-budgeted, tiered view of
the conversation for the model.

Every turn the engine has the full thread history but must hand the model a bounded
slice. Instead of a fixed message count (the old `messages[-8:]`), this module packs:

    [ rolling summary of older turns ]   ← always carried, grows incrementally
    [ recent turns, verbatim ]           ← as many as the token budget allows

The boundary between the two advances as the conversation grows: once the recent
turns no longer fit the budget, the overflow is folded into the summary (one LLM
call, only when overflow occurs — not every turn). The newest turns are always kept
verbatim so the latest exchange is never lost.

This module is pure logic (no I/O, no LLM calls) so it's easy to test; the engine
owns the store reads/writes and the summarisation call, using the prompt built here.
"""
from __future__ import annotations

import json

# ── Token counting ────────────────────────────────────────────────────────────
# Prefer tiktoken when present (accurate); otherwise a chars/4 heuristic, which is
# close enough for budgeting with the safety margin built into the defaults.

_encoder = None
_encoder_tried = False


def _get_encoder():
    global _encoder, _encoder_tried
    if _encoder_tried:
        return _encoder
    _encoder_tried = True
    try:
        import tiktoken
        _encoder = tiktoken.get_encoding("cl100k_base")
    except Exception:
        _encoder = None
    return _encoder


def count_tokens(text: str) -> int:
    if not text:
        return 0
    enc = _get_encoder()
    if enc is not None:
        try:
            return len(enc.encode(text))
        except Exception:
            pass
    return len(text) // 4 + 1


def msg_tokens(m: dict) -> int:
    # +4 for role/format overhead per message (matches OpenAI's per-message fudge).
    t = count_tokens(m.get("content") or "") + 4
    # An assistant tool-call message usually has empty content but a fat
    # arguments payload — counting only content would make it look free.
    if m.get("tool_calls"):
        try:
            t += count_tokens(json.dumps(m["tool_calls"]))
        except Exception:
            pass
    return t


# ── Windowing ───────────────────────────────────────────────────────────────────

def is_turn_start(m: dict) -> bool:
    """True for a plain user message — the only safe place to cut history.
    A `role:"tool"` message is meaningless without the assistant message that
    requested it, and providers hard-error on such an orphan."""
    return m.get("role") == "user" and not m.get("tool_call_id")


def snap_to_turn_start(messages: list[dict], i: int, floor: int = 0) -> int:
    """Move `i` back to the nearest turn boundary at or after `floor`, so a slice
    starting there never begins mid-turn (orphaned tool result / dangling
    tool_calls). Snapping backward only ever keeps MORE, never less."""
    while i > floor and i < len(messages) and not is_turn_start(messages[i]):
        i -= 1
    return i


def plan_window(
    messages: list[dict],
    recent_tokens: int,
    min_recent: int,
    summarized_count: int,
) -> tuple[int, list[dict]]:
    """Decide the recent-verbatim region and what overflows into the summary.

    Returns (keep_from, overflow) where:
      • messages[keep_from:] are kept verbatim (fit within `recent_tokens`, but the
        last `min_recent` messages are always kept even if that exceeds the budget),
      • overflow = messages[summarized_count:keep_from] — the not-yet-summarised
        turns that should now be folded into the rolling summary.
    """
    n = len(messages)
    summarized_count = max(0, min(summarized_count, n))

    total = 0
    keep_from = n  # walk backward from the end, growing the verbatim region
    for i in range(n - 1, summarized_count - 1, -1):
        t = msg_tokens(messages[i])
        # Stop once we'd blow the budget — but never below `min_recent` messages.
        if total + t > recent_tokens and (n - i) > min_recent:
            break
        total += t
        keep_from = i

    # The budget cut can land inside a turn (between an assistant tool-call
    # message and its results). Snap back to a turn boundary — the overflow
    # slice ends at the same index, so both halves stay whole.
    keep_from = snap_to_turn_start(messages, keep_from, summarized_count)

    overflow = messages[summarized_count:keep_from]
    return keep_from, overflow


# ── Threshold compaction ────────────────────────────────────────────────────────
# The alternative to `plan_window`'s eager rolling summary. Carry the transcript
# verbatim and compact ONCE, when it approaches a fraction of the model's context
# window. Between compactions `keep_from` does not move, so the prompt prefix is
# byte-stable and the provider cache keeps hitting — cached input costs ~0.1×, so
# resending is far cheaper than the summariser call that would avoid it, and no
# detail (paths, numbers, decisions) is destroyed early.

def total_tokens(messages: list[dict], summary: str = "") -> int:
    return count_tokens(summary) + sum(msg_tokens(m) for m in messages)


def plan_compaction(
    messages: list[dict],
    summarized_count: int,
    window_tokens: int,
    compact_ratio: float,
    keep_tail_turns: int,
) -> tuple[bool, int]:
    """Decide whether to compact, and where the new verbatim region starts.

    Returns (should_compact, new_keep_from). When compacting,
    `messages[summarized_count:new_keep_from]` folds into the rolling summary and
    `messages[new_keep_from:]` — the last `keep_tail_turns` user turns — stays
    verbatim. `new_keep_from` is always a turn start, so a tool-call group is
    never split from its results.

    Returns (False, summarized_count) — an explicit no-op — when the transcript is
    under budget, when there aren't enough turns to spare any, or when compaction
    wouldn't actually advance the boundary.
    """
    n = len(messages)
    summarized_count = max(0, min(summarized_count, n))
    keep_tail_turns = max(1, keep_tail_turns)

    if total_tokens(messages[summarized_count:]) <= compact_ratio * window_tokens:
        return False, summarized_count

    # Turn starts still live in the verbatim region. Need one to fold plus
    # `keep_tail_turns` to keep, or there is nothing worth compacting.
    starts = [i for i in range(summarized_count, n) if is_turn_start(messages[i])]
    if len(starts) < keep_tail_turns + 1:
        return False, summarized_count

    new_keep_from = starts[-keep_tail_turns]
    if new_keep_from <= summarized_count:
        return False, summarized_count
    return True, new_keep_from


def assemble(messages: list[dict], summary: str, keep_from: int) -> list[dict]:
    """Build the message list to send the model: the rolling summary (if any) as a
    leading system message, followed by the recent verbatim turns."""
    out: list[dict] = []
    if summary:
        out.append({
            "role": "system",
            "content": "Summary of earlier conversation (for context):\n" + summary,
        })
    out.extend(messages[keep_from:])
    return out


# A string-slot context has no budget of its own — it is pasted into someone
# else's prompt. Under threshold compaction the verbatim region is now tens of
# thousands of tokens, so the flattened form has to be capped here or a decomposer
# prompt would balloon. The tail is what's kept: recent turns matter most.
_RENDER_MAX_TOKENS = 8000


def render_for_prompt(messages: list[dict], summary: str, keep_from: int,
                      *, exclude_last: bool = False,
                      max_tokens: int = _RENDER_MAX_TOKENS) -> str:
    """Same context as `assemble()`, but flattened to a single string — for stages
    whose context slot is a string (e.g. the AdaptOrch decomposer's `memory_ctx`
    and the executors' `global_context`) rather than a chat message list.

    `exclude_last=True` drops the trailing message — use when the caller is going
    to pass that message separately (e.g. the decomposer receives the current
    user_input as its `task` argument, so including it here would duplicate it)."""
    end = len(messages) - 1 if exclude_last else len(messages)
    tail = messages[keep_from:end]
    rendered: list[str] = []
    for m in tail:
        # Text-only view: tool results are JSON blobs, and an assistant message
        # carrying tool_calls holds at most stray planning text. Neither belongs
        # in a string-slot working context (AdaptOrch/QweenBee read this).
        if m.get("role") not in ("user", "assistant") or m.get("tool_calls"):
            continue
        role = (m.get("role") or "").upper()
        content = (m.get("content") or "").strip()
        if content:
            rendered.append(f"{role}: {content}")
    recent = "\n".join(rendered)
    if max_tokens and count_tokens(recent) > max_tokens:
        # Head-truncate the turns only — the summary must survive intact.
        recent = "…[earlier turns truncated]\n" + recent[-(max_tokens * 4):]

    parts: list[str] = []
    if summary:
        parts.append(f"Summary of earlier conversation:\n{summary}")
    if recent:
        parts.append("Recent turns:\n" + recent)
    return "\n\n".join(parts)


# ── Summarisation prompt (the LLM call itself lives in the engine) ───────────────

_SUMMARY_SYSTEM = (
    "You maintain a running summary of a conversation between a user and an AI "
    "assistant. Given the summary so far and the new messages that are about to "
    "scroll out of the live window, return an updated summary that PRESERVES every "
    "durable fact: decisions made, file paths, names, numbers, the user's goals and "
    "constraints, and unresolved threads. Drop pleasantries and superseded details. "
    "Keep it tight and factual — bullet points or short sentences. Return ONLY the "
    "updated summary text."
)


# Tool results scrolling out still matter to the summary (what was read, what a
# command returned) — but only their gist. Uncapped, one file dump could be 30k
# tokens of the summariser's input.
_TOOL_SNIPPET = 1000


def render_line(m: dict) -> str:
    """One message flattened for a text prompt, tool output capped."""
    content = (m.get("content") or "").strip()
    if m.get("role") == "tool" and len(content) > _TOOL_SNIPPET:
        content = content[:_TOOL_SNIPPET].rstrip() + " …[truncated]"
    return content


def build_summary_messages(old_summary: str, overflow: list[dict]) -> list[dict]:
    """Messages for the summariser model: prior summary + the overflow turns."""
    convo = "\n".join(
        f"{m.get('role', '?').upper()}: {render_line(m)}"
        for m in overflow
        if render_line(m)
    )
    user = (
        (f"Summary so far:\n{old_summary}\n\n" if old_summary else "")
        + f"New messages scrolling out of the window:\n{convo}\n\n"
        "Return the updated running summary."
    )
    return [
        {"role": "system", "content": _SUMMARY_SYSTEM},
        {"role": "user", "content": user},
    ]


# ── Compaction prompt (threshold mode) ──────────────────────────────────────────
# Compaction runs rarely and replaces a large verbatim region, so it can afford to
# be thorough where the rolling summary had to be terse. What it drops is what the
# agent can cheaply re-derive; what it keeps is what would otherwise cost tool
# calls at full price to rediscover.

_COMPACT_SYSTEM = (
    "You compact a long conversation between a user and an AI assistant with tool "
    "access. The messages below are about to be replaced by your output, which is "
    "all the assistant will remember of them — anything you drop is gone, and "
    "re-deriving it costs real tool calls.\n\n"
    "Preserve, in this order of priority:\n"
    "1. The user's goals, constraints, and standing instructions.\n"
    "2. Decisions made and WHY; anything the user explicitly rejected.\n"
    "3. Concrete state: file paths created/edited/read, commands run and their "
    "outcomes, URLs, names, numbers, error messages and what fixed them.\n"
    "4. Current todo/plan state and unresolved threads.\n\n"
    "Drop: pleasantries, superseded intermediate attempts, and raw file dumps "
    "(keep the path plus a one-line gist instead).\n\n"
    "When a prior summary is given, fold the new messages into it — do not repeat "
    "or restate it separately. Return ONLY the updated summary as tight markdown "
    "bullets. No preamble, no prose padding."
)

# One summariser call handles this many chars of transcript. Past it, fold in
# sequential chunks (chunk 1's summary becomes chunk 2's prior summary). Rare:
# a compaction region is normally well under this.
_COMPACT_CHUNK_CHARS = 150_000


def chunk_overflow(overflow: list[dict],
                   max_chars: int = _COMPACT_CHUNK_CHARS) -> list[list[dict]]:
    """Split a compaction region into pieces each small enough for one call.
    Always returns at least one chunk (possibly empty)."""
    chunks: list[list[dict]] = [[]]
    size = 0
    for m in overflow:
        n = len(render_line(m))
        if size + n > max_chars and chunks[-1]:
            chunks.append([])
            size = 0
        chunks[-1].append(m)
        size += n
    return chunks


def build_compaction_messages(old_summary: str, overflow: list[dict]) -> list[dict]:
    """Messages for the compaction call: prior summary + the region being folded."""
    convo = "\n".join(
        f"{m.get('role', '?').upper()}: {render_line(m)}"
        for m in overflow
        if render_line(m)
    )
    user = (
        (f"Summary so far:\n{old_summary}\n\n" if old_summary else "")
        + f"Conversation to compact:\n{convo}\n\n"
        "Return the updated summary."
    )
    return [
        {"role": "system", "content": _COMPACT_SYSTEM},
        {"role": "user", "content": user},
    ]
