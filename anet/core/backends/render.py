"""
render.py — turn an OpenAI-style message list into (system, prompt) for a CLI.

The CLIs take one system prompt and user text; they have no API for injecting
prior assistant/tool turns. Earlier turns are therefore rendered into a
transcript block ahead of the current request.

Byte stability matters: the providers cache by prefix, so the same history must
render to the same bytes every turn. Rendering is a pure function of the
messages — no timestamps, no counters.
"""
from __future__ import annotations

import json

_TOOL_ARGS_MAX = 2000     # chars of tool-call arguments kept in the transcript
_TOOL_RESULT_MAX = 4000   # chars of a tool result kept in the transcript


def content_text(content) -> str:
    """Flatten message content (plain string, or a list of content blocks as the
    prompt-cache helpers produce) into text."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict):
                if block.get("type") == "text":
                    parts.append(block.get("text") or "")
            elif isinstance(block, str):
                parts.append(block)
        return "\n".join(parts)
    return str(content)


def _clip(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n[... {len(text) - limit} more chars omitted ...]"


def render_message(m: dict) -> str:
    role = m.get("role")
    if role == "user":
        return f"USER:\n{content_text(m.get('content'))}"
    if role == "assistant":
        out = []
        text = content_text(m.get("content")).strip()
        if text:
            out.append(f"ASSISTANT:\n{text}")
        for tc in m.get("tool_calls") or []:
            fn = tc.get("function") or {}
            args = fn.get("arguments") or ""
            if not isinstance(args, str):
                args = json.dumps(args, ensure_ascii=False)
            out.append(f"ASSISTANT called tool {fn.get('name')}({_clip(args, _TOOL_ARGS_MAX)})")
        return "\n".join(out)
    if role == "tool":
        return f"TOOL RESULT:\n{_clip(content_text(m.get('content')), _TOOL_RESULT_MAX)}"
    if role == "system":
        return f"SYSTEM NOTE:\n{content_text(m.get('content'))}"
    return ""


def build_prompt(messages: list[dict]) -> tuple[str, str]:
    """(system prompt, user prompt) for a CLI call.

    Leading system messages become the system prompt. If what remains is one
    user message, it is the prompt as-is; otherwise everything before the final
    user message is rendered as a transcript and the final one is the request.
    """
    msgs = list(messages)
    system_parts = []
    while msgs and msgs[0].get("role") == "system":
        system_parts.append(content_text(msgs.pop(0).get("content")))
    system = "\n\n".join(p for p in system_parts if p)

    if not msgs:
        return system, ""
    if len(msgs) == 1 and msgs[0].get("role") == "user":
        return system, content_text(msgs[0].get("content"))

    if msgs[-1].get("role") == "user":
        history, current = msgs[:-1], content_text(msgs[-1].get("content"))
    else:
        history, current = msgs, "Continue from where the conversation left off."

    lines = [r for r in (render_message(m) for m in history) if r]
    transcript = "\n\n".join(lines)
    prompt = (
        "<conversation_so_far>\n"
        f"{transcript}\n"
        "</conversation_so_far>\n\n"
        f"{current}"
    )
    return system, prompt


def mcp_tool(schema: dict) -> dict:
    """ANet/OpenAI function schema → MCP tool descriptor."""
    fn = schema.get("function", schema)
    params = fn.get("parameters") or {"type": "object", "properties": {}}
    return {"name": fn["name"], "description": fn.get("description") or "", "inputSchema": params}
