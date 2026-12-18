"""history_view.py — rebuild a stored conversation into turns a person can read.

The store keeps messages exactly as they were sent to the model, so a user row
carries text the user never typed (per-turn skill/memory context, the memory
check nudge) and a turn is spread over tool calls, tool results and in-between
assistant steps. This module turns that back into
    [{"user": what was typed, "tools": n, "answer": final reply}, ...]
plus "activity" (thinking steps, file changes) on turns that recorded it,
for showing a resumed session. It is pure (no I/O), so it is easy to test.
"""

from __future__ import annotations

# Markers of text that rides on a user message but was not typed by the user.
_NUDGE_END    = "[END MEMORY CHECK]\n\n"
_MEMORY_HEAD  = "RELEVANT MEMORY (apply where it makes sense"
_SKILLS_HEAD  = "## Relevant Skills from Past Experience"
# User-role messages the agent loop adds mid-turn; never the start of a turn.
_INTERNAL_PREFIXES = (
    "[progress checkpoint",
    "You have reached your step budget",
    "[Summary of earlier conversation]",
)


def _is_internal(content: str) -> bool:
    return content.lstrip().startswith(_INTERNAL_PREFIXES)


def strip_context(content: str) -> str:
    """Best guess at what the user typed, for messages saved before the typed
    text was recorded separately. Removes the memory check nudge and the
    relevant-memory / relevant-skills blocks that precede the user's text."""
    text = content or ""
    if _NUDGE_END in text:                         # nudge always sits last
        return text.split(_NUDGE_END, 1)[1].strip()
    if _MEMORY_HEAD in text:
        # Header line, then "  • …" bullets, then a blank line, then the message.
        tail = text.split(_MEMORY_HEAD, 1)[1]
        lines = tail.split("\n")[1:]
        i = 0
        while i < len(lines) and lines[i].startswith("  • "):
            i += 1
        return "\n".join(lines[i:]).strip()
    if text.lstrip().startswith(_SKILLS_HEAD):
        # Skill text has no reliable end marker; the typed message is the last
        # paragraph. Good enough for old rows — new rows use the recorded input.
        return text.rstrip().rsplit("\n\n", 1)[-1].strip()
    return text.strip()


def build_turns(messages: list[dict], inputs: list[str] | None = None,
                activity: list[dict] | None = None) -> list[dict]:
    """Group stored messages into turns.

    `inputs` are the texts the user actually typed, in order (store.load_inputs).
    Each turn's user message ends with its typed text, since context is only ever
    prepended; that suffix match is how a message is paired with its input. A
    message with no match (older rows, or a turn whose input was not recorded)
    falls back to strip_context. `activity` lines up with `inputs`
    (store.load_activity) and follows the same pairing.
    """
    inputs = [t or "" for t in (inputs or [])]
    activity = activity or []
    p = 0
    turns: list[dict] = []
    for m in messages:
        role    = m.get("role")
        content = m.get("content") or ""
        if not isinstance(content, str):
            content = str(content)
        if role == "user" and not _is_internal(content):
            shown, extra = None, {}
            for j in range(p, len(inputs)):
                if inputs[j].strip() and content.rstrip().endswith(inputs[j].strip()):
                    shown, p = inputs[j].strip(), j + 1
                    if j < len(activity) and activity[j]:
                        extra = {"activity": activity[j]}
                    break
            turns.append({"user": shown if shown is not None else strip_context(content),
                          "tools": 0, "answer": "", **extra})
        elif not turns:
            continue                               # orphan rows before any turn
        elif role == "tool":
            turns[-1]["tools"] += 1
        elif role == "assistant" and content.strip() and not m.get("tool_calls"):
            turns[-1]["answer"] = content          # last text reply wins
    return turns
