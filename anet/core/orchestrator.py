"""
orchestrator.py — the agentic loop.

Drives an agent through model ↔ tool-call iterations until the model
returns a plain-text reply (natural termination), a cycle is detected
(same tool+args repeated _CYCLE_REPEAT times), or the safety cap fires.

Rules:
  - Never references a specific agent name or tool name.
  - All status updates go through the on_status callback; nothing is printed directly.
  - The messages list is the complete shared state; every assistant turn and
    every tool result is appended before the next model call.
"""

import asyncio
import hashlib
import json
import sys
from datetime import datetime, timedelta
from typing import Callable
from uuid import uuid4

from anet.core import agent_runner
from anet.core import deferred_tools as _deferred
from anet.core.context import on_confirm as _confirm_var, on_output as _output_var, is_cancelled as _is_cancelled

# Safety valve — only fires if the model never stops calling tools.
# Normal tasks end naturally when the model returns a plain-text reply.
# Per-agent cap: agent["max_steps"] overrides this when set.
_SAFETY_CAP = 80

# Cycle detection — if the same (tool, args) signature appears this many
# times in the last _CYCLE_WINDOW calls, the model is stuck in a loop.
# Only WRITE operations are tracked — reads are legitimate verification steps.
_CYCLE_REPEAT = 3
_CYCLE_WINDOW = 10

# Read-only operations excluded from cycle detection (reading the same file
# multiple times to verify a change is normal, not a loop).
_READ_ONLY_OPS: set[str] = {
    "glob_tool", "grep_tool", "web_search", "web_fetch", "todo_tool",
}
_READ_ONLY_ACTIONS: set[str] = {
    "read_file", "read_lines", "list_directory", "search_files",
    "get_file_info", "parse_csv", "parse_json",
    "show", "find", "deps", "summary",
    "read", "check_window", "check_process", "check_path",
    "list_windows", "read_window_text", "take_screenshot",
    "list",                                          # conflict_tool
    "diagnostics", "hover", "definition",            # lsp_tool read-only actions
    "references", "symbols", "status",               # lsp_tool read-only actions
}


def _is_read_only(tool_name: str, arguments: dict) -> bool:
    if tool_name in _READ_ONLY_OPS:
        return True
    action = arguments.get("action", "")
    return action in _READ_ONLY_ACTIONS

# ── Confirmation policy ───────────────────────────────────────────────────────
# Maps tool name → set of actions that require user approval.
# None means ALL actions for that tool require approval.

_CONFIRM_TOOLS: dict[str, set[str] | None] = {
    "shell_tool": None,   # every command needs approval
    "code_execution": None,   # runs arbitrary Python — every run needs approval
    "download_file": None,    # writes a file to disk — approve before downloading
    "file_tool": {        # only write/destructive actions
        "write_file", "create_folder", "delete_file",
        "copy_file", "move_file", "rename_file",
        "zip_files", "unzip_file",
    },
    "edit_tool": None,    # every edit needs approval (modifies files)
    "open_app": {         # only actions that change desktop state
        "launch_and_type", "type_text", "click_element", "keyboard_shortcut",
    },
    "memory_tool": {      # destructive memory ops — never wipe/forget silently
        "clear", "delete",
    },
}


def _needs_confirm(tool_name: str, arguments: dict) -> bool:
    if tool_name not in _CONFIRM_TOOLS:
        return False
    allowed = _CONFIRM_TOOLS[tool_name]
    if allowed is None:
        return True
    return arguments.get("action", "") in allowed


# ── Action-enum fallback resolver ─────────────────────────────────────────────

def _resolve_action(called_name: str, tool_map: dict) -> tuple[str, str] | None:
    """
    When the model calls a name that isn't a registered tool, check whether
    that name is an action enum value inside any tool's SCHEMA.

    Returns (tool_name, action_name) if a match is found, else None.

    This lets tools expose multiple capabilities under one entry (action-enum
    pattern) while remaining robust to models that call action names directly.

    Generic: works for any current or future tool that uses an action enum.
    """
    for tool_name, info in tool_map.items():
        action_enum: list[str] = (
            info.get("schema", {})
            .get("function", {})
            .get("parameters", {})
            .get("properties", {})
            .get("action", {})
            .get("enum", [])
        )
        if called_name in action_enum:
            return tool_name, called_name
    return None


# ── Tool execution ─────────────────────────────────────────────────────────────

async def _run_planned(plan: dict, tool_map: dict) -> None:
    """Execute one planned call, recording the result (or the error) in place."""
    name = plan["resolved"]
    try:
        plan["result"] = await tool_map[name]["run"](plan["args"])
    except Exception as exc:
        print(f"[orchestrator] tool '{name}' raised: {exc}", file=sys.stderr)
        plan["result"] = {"error": str(exc)}


async def _execute_planned(planned: list[dict], tool_map: dict) -> None:
    """Run a planned batch: read-only calls concurrently, the rest in order.

    Models routinely emit several independent lookups in one turn (three
    searches, a handful of file reads). Executing those one after another made
    a turn cost the SUM of their latencies for no reason — they cannot observe
    each other, so there is nothing to serialise.

    Only reads are batched. Anything that mutates state runs strictly
    sequentially, in the model's original call order: two writes to the same
    file, or a write and a read of it, have an order the model intended, and
    concurrency would silently scramble it. `plan["read_only"]` is the same
    verdict the cycle detector uses, so there is one definition of "this call
    changes nothing", not two that can drift apart.
    """
    pending  = [p for p in planned if p["result"] is None and p["resolved"]]
    parallel = [p for p in pending if p["read_only"]]

    # One read is not worth the gather machinery; it also keeps the common
    # single-call path byte-for-byte the same as sequential execution.
    if len(parallel) > 1:
        await asyncio.gather(*(_run_planned(p, tool_map) for p in parallel))
        pending = [p for p in pending if p["result"] is None]

    for p in pending:
        if _is_cancelled():
            p["result"] = {"error": "Cancelled by user."}
            continue
        await _run_planned(p, tool_map)


# ── Message helpers ────────────────────────────────────────────────────────────

def _message_to_dict(message) -> dict:
    """Convert a ChatCompletionMessage object to a plain dict for the messages list.

    Preserves provider-specific extra fields (e.g. Gemini's thought_signature)
    so that thinking models don't reject the looped-back message.
    """
    # `content` is normalised to "" rather than left as None: this message is
    # persisted and replayed verbatim next turn, and the store round-trips a
    # missing content as "". Sending None once and "" forever after would break
    # the byte-stable prefix the provider cache keys on.
    d: dict = {"role": "assistant", "content": message.content or ""}

    # Preserve extra fields on the top-level message (e.g. Gemini reasoning content)
    if hasattr(message, "model_extra") and message.model_extra:
        d.update(message.model_extra)

    if message.tool_calls:
        tool_calls = []
        for tc in message.tool_calls:
            fn: dict = {
                "name":      tc.function.name,
                "arguments": tc.function.arguments,
            }
            # Preserve extra function-level fields (e.g. Gemini thought_signature)
            if hasattr(tc.function, "model_extra") and tc.function.model_extra:
                fn.update(tc.function.model_extra)

            call: dict = {"id": tc.id, "type": "function", "function": fn}
            # Preserve extra tool-call-level fields if any
            if hasattr(tc, "model_extra") and tc.model_extra:
                call.update(tc.model_extra)

            tool_calls.append(call)
        d["tool_calls"] = tool_calls

    return d


# ── Memory injection (Phase A retrieval + Phase B preferences) ────────────────

def _memory_block(agent: dict, task: str) -> str:
    """Build a 'relevant memory' block for an agent's prompt: task-relevant facts
    (keyword + optional semantic) plus standing preferences scoped to this agent.

    Returns '' when nothing is relevant, so memory-free tasks stay clean and small
    models aren't handed noise. This is how memory reaches EVERY agent without
    giving them the memory_tool or dumping the whole store.
    """
    try:
        from anet.AnetTools.memory_tool import search_memories, preference_memories
    except Exception:
        return ""

    agent_name = (agent.get("name") or "").lower()

    # Standing memories (always_inject categories like preferences/identity), already
    # scoped to this agent by the LLM-assigned `applies_to` — no tag parsing here.
    try:
        prefs = preference_memories(agent_name)
    except Exception:
        prefs = []

    # Task-relevant facts. min_score drops weak single-generic-word matches so a
    # task like "write a function" doesn't pull in every memory mentioning code.
    try:
        facts = search_memories(task, max_results=4, min_score=0.34)
    except Exception:
        facts = []

    seen: set[str] = set()
    picked: list[dict] = []
    for m in prefs + facts:          # preferences first
        if m["id"] in seen:
            continue
        seen.add(m["id"])
        picked.append(m)
    if not picked:
        return ""

    def _snip(text: str, limit: int = 240) -> str:
        # Collapse whitespace and cap length — a single huge memory must never
        # dump hundreds of lines into an agent's prompt.
        text = " ".join((text or "").split())
        return text if len(text) <= limit else text[:limit].rstrip() + "…"

    lines = []
    for m in picked:
        tag  = f" ({m['category']})" if m.get("always_inject") and m.get("category") else ""
        proj = f"  [project: {m['project_path']}]" if m.get("project_path") else ""
        lines.append(f"  • {_snip(m['content'])}{tag}{proj}")
    return (
        "RELEVANT MEMORY (apply where it makes sense; ignore if not relevant):\n"
        + "\n".join(lines)
    )


# ── Graceful budget exhaustion ──────────────────────────────────────────────────
# When an agent hits its step cap or gets stuck, don't dump raw trajectory JSON as
# the result. Make ONE tools-disabled call so the model turns what it has into a
# coherent best-effort answer — structured for partial work, honest about gaps.

_FINAL_ANSWER_INSTRUCTION = (
    "You have reached your step budget and can no longer call tools. Do NOT attempt any "
    "tool call. Using ONLY the work already done above, give your best final answer now.\n\n"
    "If the task is essentially complete, state the answer/result directly.\n"
    "If it is partial, structure your reply:\n"
    "- Done: what was actually accomplished (concrete — files, commands, results).\n"
    "- Result: the answer or deliverable produced so far.\n"
    "- Incomplete: what still remains, and the single most useful next step.\n\n"
    "Report ONLY what the work above actually supports. Never invent results, success, "
    "commands, or output that is not present above."
)


def _seal_dangling_tool_calls(msgs: list[dict]) -> list[dict]:
    """Stub any tool_calls in the trailing assistant message that never got a
    result (the stuck case breaks mid-loop), so appending a user message doesn't
    violate provider role-alternation."""
    out = list(msgs)
    last_asst = next(
        (i for i in range(len(out) - 1, -1, -1)
         if out[i].get("role") == "assistant" and out[i].get("tool_calls")),
        None,
    )
    if last_asst is None:
        return out
    answered = {m.get("tool_call_id") for m in out[last_asst + 1:] if m.get("role") == "tool"}
    for tc in out[last_asst]["tool_calls"]:
        tcid = tc.get("id")
        if tcid and tcid not in answered:
            out.append({"role": "tool", "tool_call_id": tcid,
                        "content": json.dumps({"error": "skipped — step limit reached"})})
    return out


def _trajectory(messages: list[dict], text: str) -> list[dict]:
    """The turn's messages, ready to be persisted and replayed verbatim next turn.

    Drops the system prompt (rebuilt every turn — see the `date_ctx` comment), seals
    any tool_calls a mid-loop break left unanswered (an orphan is a hard provider
    error on replay), and records the answer actually returned, which the loop
    itself never appends.
    """
    msgs = _seal_dangling_tool_calls(messages)
    if text:
        msgs.append({"role": "assistant", "content": text})
    return msgs[1:]


async def _final_answer(agent: dict, messages: list[dict], on_status: Callable) -> str:
    """One tools-disabled model call to salvage a coherent answer from an exhausted
    or stuck loop. Empty tool_map → no schemas offered → the model must reply in text."""
    on_status(f"{agent.get('name', 'agent')}: wrapping up...")
    msgs = _seal_dangling_tool_calls(messages) + [
        {"role": "user", "content": _FINAL_ANSWER_INSTRUCTION}
    ]
    try:
        resp = await agent_runner.run(agent, {}, msgs)
        return (resp.content or "").strip()
    except Exception as exc:
        print(f"[orchestrator] final-answer call failed: {exc}", file=sys.stderr)
        return ""


# ── Write-time offload: the file system as the overflow context ────────────────
# A bulky tool result is resent on every later step of the loop. The fix that
# keeps the prompt cache intact is to make the message small AT BIRTH: write the
# full output to a scratch file, and put a head preview plus the path in the
# message. Nothing rewrites the message afterwards, so the prefix stays
# byte-identical and every later step reads it back at cache price (~0.1x).
#
# This is strictly better than pruning after the fact: the data isn't lost, and
# recovering it costs one file read instead of re-running the tool (more tokens,
# and side effects for anything that isn't read-only).

_OFFLOAD_MIN_CHARS  = 2500   # results bigger than this go to a file
_OFFLOAD_HEAD_CHARS = 1200   # inline preview kept in the message

# Tools whose results must stay inline whatever their size: their output IS the
# interaction (a user's answer, the todo list, a memory record) rather than bulk
# data the model can go read later.
_NO_OFFLOAD_TOOLS: set[str] = {"ask_user", "todo_tool", "memory_tool", "use_tool"}

_OFFLOAD_KEEP_DAYS = 14      # scratch files older than this are swept at startup


def _offload_result(tool_name: str, result_str: str) -> str:
    """Write an oversized tool result to a scratch file; return the message
    content that replaces it (head preview + pointer).

    Never raises — on any failure the original string comes back unchanged.
    Inline beats lost.
    """
    try:
        from anet.core import paths
        day = paths.home() / "tool_offload" / datetime.now().strftime("%Y-%m-%d")
        day.mkdir(parents=True, exist_ok=True)
        path = day / f"{tool_name}-{uuid4().hex[:8]}.txt"
        path.write_text(result_str, encoding="utf-8")
    except Exception as exc:
        print(f"[orchestrator] offload failed for '{tool_name}': {exc}", file=sys.stderr)
        return result_str

    return json.dumps({
        "offloaded": True,
        "head": result_str[:_OFFLOAD_HEAD_CHARS],
        "chars_total": len(result_str),
        "full_output_file": str(path),
        "note": "Full output saved to this file. Read it with file_tool "
                "read_file/read_lines if the head is not enough.",
    })


def sweep_offload_dir(keep_days: int = _OFFLOAD_KEEP_DAYS) -> None:
    """Delete offload date-directories older than `keep_days`. Called once at
    startup; best-effort, silent. No background job, no config — the files are
    scratch, and a session only needs the ones it wrote."""
    try:
        from anet.core import paths
        root = paths.home() / "tool_offload"
        if not root.is_dir():
            return
        cutoff = (datetime.now() - timedelta(days=keep_days)).strftime("%Y-%m-%d")
        for day in root.iterdir():
            if day.is_dir() and day.name < cutoff:
                for f in day.iterdir():
                    f.unlink(missing_ok=True)
                day.rmdir()
    except Exception:
        pass


# ── Cheap trajectory prune (no LLM) ──────────────────────────────────────────────
# Predates write-time offload and is now a fallback for one case: providers that
# do NOT serve prompt-cached input. Rewriting message k in place invalidates the
# cached prefix for everything after it, so on a caching provider this "saves"
# the pruned chars and re-bills the whole suffix at full price — net-negative.
# Gated on `_reduce_on` in run(); see `context.reduce`.
#
# It replaces old, large tool-result content with a short placeholder — no model
# call (unlike diet.py's reflect, which is why this can be always-on when it runs
# at all). Self-limiting: a no-op until a task accumulates more than the
# protected tail of tool messages.
# ponytail: heuristic tail-protect; if it ever prunes something still needed, the
# placeholder tells the model to re-run the tool, and it can be config-gated later.
_PRUNE_MIN_CHARS = 800      # only bulky results are worth pruning
_PRUNE_PROTECT_TAIL = 6     # keep this many most-recent tool results intact
_PRUNE_PLACEHOLDER = json.dumps(
    {"pruned": "old tool output cleared to save context — re-run the tool if you still need it"}
)


def prune_old_tool_results(messages: list[dict], base_len: int) -> int:
    """Replace bulky OLD tool-result content (past the base, before the protected
    tail) with a placeholder. Returns chars saved. Never touches the base
    (system + history + task) or the most-recent tool results still in use."""
    tool_idxs = [i for i in range(base_len, len(messages))
                 if messages[i].get("role") == "tool"]
    if len(tool_idxs) <= _PRUNE_PROTECT_TAIL:
        return 0
    saved = 0
    for i in tool_idxs[:-_PRUNE_PROTECT_TAIL]:
        content = messages[i].get("content") or ""
        if len(content) <= _PRUNE_MIN_CHARS or content == _PRUNE_PLACEHOLDER:
            continue
        saved += len(content) - len(_PRUNE_PLACEHOLDER)
        messages[i]["content"] = _PRUNE_PLACEHOLDER
    return saved


# ── Plan recitation (goal-drift guard) ─────────────────────────────────────────
# On a long loop the model drifts from a goal stated forty messages ago — the
# objective falls out of recent attention and the agent wanders, then spends
# thousands of tokens recovering. Re-APPENDING the plan near the tail every few
# steps pulls it back into the recent window for a few hundred tokens.
#
# Append-only by construction: this adds a message, it never edits one, so the
# cached prefix survives (unlike the prune/diet passes above). Self-limiting: an
# agent with no todo list never triggers it, so short tasks pay nothing.

_RECITE_EVERY = 10   # steps between checkpoints


def _render_todos() -> str:
    """Compact checklist of the current todo state, or '' if there is none."""
    try:
        from anet.core import todo_state
        items = todo_state.get_todos()
    except Exception:
        return ""
    return "\n".join(
        f"[{'x' if i.get('status') == 'completed' else ' '}] "
        f"{(i.get('content') or '').strip()}"
        for i in items if (i.get("content") or "").strip()
    )


def _recite(messages: list[dict], user_message: str) -> None:
    """Append a progress checkpoint restating the task and the todo state."""
    todos = _render_todos()
    if not todos:
        return
    messages.append({"role": "user", "content": (
        "[progress checkpoint — not a new instruction]\n"
        f"Original task: {user_message[:600]}\n"
        f"Todo state:\n{todos}\n"
        "Continue with the next incomplete item. If everything is done, stop "
        "and give your final answer."
    )})


# ── Main loop ──────────────────────────────────────────────────────────────────

async def run(
    agent: dict,
    tool_map: dict,
    user_message: str,
    history: list[dict],
    on_status: Callable[[str], None],
) -> dict:
    """
    Execute the agentic loop and return a result dict:
      {"text": str, "task_id": str | None, "poll_path": str, "result_key": str}

    Parameters
    ----------
    agent       : agent config dict (name, model, system_prompt, tools, …)
    tool_map    : { tool_name: { "run": async_fn, "schema": dict, … } }
    user_message: the current user turn
    history     : flat conversation history (role/content dicts)
    on_status   : callback for status strings (printed by the caller)
    """
    # Date only — no clock time. This string opens the system prompt, which is
    # the head of the cached prefix, so anything that changes here invalidates
    # the whole cached block (system prompt + tool schemas) for that request.
    # With HH:MM in it the prefix changed every 60 seconds, so in a real
    # multi-turn session most turns started from a cold cache. Day granularity
    # keeps the prefix stable for a whole session while still telling the model
    # what today is; an agent that needs the actual time can call a tool.
    date_ctx = f"Current date: {datetime.now().strftime('%A, %B %d, %Y')} (local)."

    # Inject relevant skills into the system prompt (fast file-based search, no model call)
    try:
        from anet.core import skill_manager as _sm
        _skill_block = _sm.find_relevant_skills(user_message)
    except Exception:
        _skill_block = ""

    # Cached-vs-ephemeral split (Hermes lesson): keep the system prompt BYTE-STABLE
    # across a session so the provider-side cache_control'd system block keeps
    # hitting. Per-turn relevance (skills, memory) depends on the current message,
    # so it rides on the USER message instead of mutating the cached system prompt
    # every turn. (date_ctx is day-granular, so the system prompt is stable per day.)
    _sys_content = f"{date_ctx}\n\n{agent['system_prompt']}"

    # Relevant memory (facts + preferences) reaches agents that don't carry the
    # memory_tool; scoped to relevance so memory-free tasks stay clean.
    _mem_block = _memory_block(agent, user_message)

    _turn_ctx = ""
    if _skill_block:
        _turn_ctx += f"{_skill_block}\n\n"
    if _mem_block:
        _turn_ctx += f"{_mem_block}\n\n"

    messages: list[dict] = [{"role": "system", "content": _sys_content}]
    messages.extend(history)
    messages.append({"role": "user", "content": _turn_ctx + user_message})

    # Subscription backends (Claude Code / Codex) drive their own model ↔ tool
    # iterations; every tool call still comes back here to run. Trajectory
    # reduction below doesn't apply — the CLI owns its in-turn context.
    if agent_runner.is_cli_provider(agent.get("provider")):
        from anet.core import cli_loop
        return await cli_loop.run(agent, tool_map, messages, user_message, on_status)

    # Trajectory reduction (AgentDiet). Everything up to here — system prompt,
    # history, the task itself — is the fixed base and is never reduced; only
    # the tool results the loop appends below are eligible. Off unless a
    # `diet:` block enables it in anet.config.yaml.
    from anet.core import diet as _diet
    _diet_cfg = _diet.config()
    _diet_base_len = len(messages)

    # ── Reduction policy ──────────────────────────────────────────────────────
    # In-place trajectory reduction (prune, diet) trades resent tokens for a
    # broken cache prefix. That trade only pays on a provider with no prompt
    # cache. "auto" decides per agent; "always"/"never" override.
    _ctx_cfg = {}
    try:
        from anet.core.config_loader import load as _load_cfg
        _ctx_cfg = (_load_cfg() or {}).get("context") or {}
    except Exception:
        pass
    _reduce_on = {"always": True, "never": False}.get(
        str(_ctx_cfg.get("reduce", "auto")).lower(),
        not agent_runner.caching_likely(agent),
    )
    try:
        _offload_min = int(_ctx_cfg.get("offload_min_chars", _OFFLOAD_MIN_CHARS))
    except Exception:
        _offload_min = _OFFLOAD_MIN_CHARS   # 0 disables offloading entirely

    last_text: str = ""
    last_tool_result: str = ""
    offloaded: dict | None = None
    _cycle_window: list[str] = []   # sliding window of recent call signatures
    _stuck = False
    _cancelled = False
    _last_recite_len = 0            # message count at the last plan recitation

    # ── Skill creation tracking ───────────────────────────────────────────────
    _total_tool_calls = 0
    _had_retry        = False
    _prev_tool: str | None      = None
    _prev_args_hash: str | None = None
    _prev_failed                = False

    agent_name = agent.get("name", "agent")
    cap = int(agent.get("max_steps") or _SAFETY_CAP)

    for iteration in range(1, cap + 1):
        if _is_cancelled():
            _cancelled = True
            break
        step_label = f"step {iteration}" if iteration > 1 else "thinking"
        on_status(f"{agent_name}: {step_label}...")
        try:
            response_message = await agent_runner.run(agent, tool_map, messages)
        except Exception as exc:
            on_status(f"[error] model call failed: {exc}")
            text = last_text or f"An error occurred while contacting the model: {exc}"
            return {"text": text, "task_id": None, "poll_path": "", "result_key": "",
                    "trajectory": _trajectory(messages, text)}

        # ── Plain-text response → done (natural termination) ──────────────────
        if not response_message.tool_calls:
            last_text = response_message.content or last_tool_result or ""
            break

        # ── Tool-call response → execute each tool, then loop ─────────────────
        last_text = response_message.content or ""

        messages.append(_message_to_dict(response_message))

        # ── Pass 1: PLAN every call (sequential, no tool execution) ───────────
        # Resolve names, run the confirm gates, trip cycle detection. All the
        # order-sensitive bookkeeping happens here, in the model's original call
        # order, exactly as it did when execution was inline — so that splitting
        # execution out below cannot reorder any of it.
        planned: list[dict] = []
        for tool_call in response_message.tool_calls:
            if _is_cancelled():
                _cancelled = True
                break
            called_name = tool_call.function.name

            try:
                arguments = json.loads(tool_call.function.arguments)
            except json.JSONDecodeError:
                arguments = {}

            # Inject agent name for tools that need to know who is calling (e.g. for storage paths)
            arguments["_agent_name"] = agent_name

            # Deferred tools: use_tool(name, arguments) becomes the real call
            # here, before any gate, so it is checked exactly like a direct one.
            called_name, arguments, _answered = _deferred.unwrap(called_name, arguments, tool_map)
            if _answered is not None:
                planned.append({"id": tool_call.id, "called": called_name, "resolved": None,
                                "args": arguments, "result": _answered, "declined": False,
                                "read_only": True})
                continue

            # ── Skill creation: track total calls and retries ─────────────────
            _total_tool_calls += 1
            _curr_hash = hashlib.md5(json.dumps(arguments, sort_keys=True).encode()).hexdigest()[:8]
            # Same tool with different args → self-correction
            if _prev_tool == called_name and _prev_args_hash != _curr_hash:
                _had_retry = True
            # shell_tool after a failed shell_tool → correction
            if called_name == "shell_tool" and _prev_tool == "shell_tool" and _prev_failed:
                _had_retry = True
            _prev_tool      = called_name
            _prev_args_hash = _curr_hash

            # ── Cycle detection (writes only) ─────────────────────────────────
            # Only track mutating operations — reads are legitimate verification.
            _read_only = _is_read_only(called_name, arguments)
            if not _read_only:
                sig = f"{called_name}:{hashlib.md5(json.dumps(arguments, sort_keys=True).encode()).hexdigest()[:8]}"
                _cycle_window.append(sig)
                if len(_cycle_window) > _CYCLE_WINDOW:
                    _cycle_window.pop(0)
                if _cycle_window.count(sig) >= _CYCLE_REPEAT:
                    on_status(f"[warning] cycle detected — '{called_name}' write repeating with same args, stopping")
                    _stuck = True
                    break

            # Show tool name + action (if present) so multi-action tools are debuggable
            action_hint = f"[{arguments['action']}]" if "action" in arguments else ""
            on_status(f"using tool: {called_name} {action_hint}".strip() + "...")

            # A plan entry: what to run, or a result already decided (declined /
            # unknown tool). `result is None` means "still to execute".
            plan = {"id": tool_call.id, "called": called_name, "resolved": None,
                    "args": arguments, "result": None, "declined": False,
                    "read_only": _read_only}
            planned.append(plan)

            # ── Primary: exact tool name match ────────────────────────────────
            if called_name in tool_map:
                plan["resolved"] = called_name

                # Ask user before destructive actions
                if _needs_confirm(called_name, arguments):
                    confirm_fn = _confirm_var.get()
                    allowed = await confirm_fn(called_name, arguments.get("action", "run"), arguments)
                    if not allowed:
                        on_status(f"  [skipped] user declined {called_name}")
                        plan["result"] = {"error": f"User declined action '{arguments.get('action', called_name)}'."}
                        plan["declined"] = True

            # ── Fallback: model called an action name instead of tool name ─────
            # e.g. model calls type_text(...) instead of open_app({action:"type_text",...})
            elif resolved := _resolve_action(called_name, tool_map):
                tool_name, action_name = resolved
                on_status(f"  → resolved '{called_name}' to '{tool_name}' action")
                merged_args = {"action": action_name, **arguments}
                plan["resolved"] = tool_name
                plan["args"] = merged_args

                if _needs_confirm(tool_name, merged_args):
                    confirm_fn = _confirm_var.get()
                    allowed = await confirm_fn(tool_name, action_name, merged_args)
                    if not allowed:
                        on_status(f"  [skipped] user declined {tool_name}:{action_name}")
                        plan["result"] = {"error": f"User declined action '{action_name}'."}
                        plan["declined"] = True

            # ── Unknown — surface cleanly so model can recover ────────────────
            else:
                on_status(f"[warning] unknown tool '{called_name}' — skipping")
                plan["result"] = {"error": f"Tool '{called_name}' is not available."}

        # ── Pass 2: EXECUTE ───────────────────────────────────────────────────
        # Read-only calls in the same batch cannot affect each other, so they run
        # concurrently — the model asking for three searches or five file reads
        # at once now costs one round-trip instead of five. Anything that could
        # mutate state (or was already decided above) still runs strictly in
        # order, one at a time, exactly as before.
        await _execute_planned(planned, tool_map)

        # ── Pass 3: post-process, in the model's original call order ──────────
        for plan in planned:
            result = plan["result"]
            resolved_tool_name = plan["resolved"]

            if plan["declined"]:
                # Declined calls only get their result recorded — no async
                # detection, no diff emit, and they don't count as a tool failure.
                messages.append({"role": "tool", "tool_call_id": plan["id"],
                                 "content": json.dumps(result)})
                continue

            # ── Async tool detection ──────────────────────────────────────────
            if (
                resolved_tool_name
                and tool_map.get(resolved_tool_name, {}).get("is_async")
                and isinstance(result, dict)
                and result.get("task_id")
            ):
                offloaded = {
                    "task_id":    result["task_id"],
                    "poll_path":  tool_map[resolved_tool_name].get("poll_path", ""),
                    "result_key": tool_map[resolved_tool_name].get("result_key", ""),
                }

            # Emit file diffs to the terminal so the user can see what changed.
            # Only fires for edit_tool when the result contains a unified diff.
            effective = resolved_tool_name or plan["called"]
            if effective == "edit_tool" and isinstance(result, dict):
                res_text = result.get("result", "")
                if res_text and ("---" in res_text and "+++" in res_text):
                    _output_var.get()(res_text)

            _prev_failed = isinstance(result, dict) and "error" in result
            result_str = json.dumps(result)

            # Offload bulk BEFORE appending, so the message is final from birth.
            # Errors are never offloaded: a failure the model can't fully read is
            # a failure it can't fix, and they're small anyway.
            if (
                _offload_min > 0
                and len(result_str) > _offload_min
                and not _prev_failed
                and effective not in _NO_OFFLOAD_TOOLS
            ):
                result_str = _offload_result(effective, result_str)

            last_tool_result = result_str
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": plan["id"],
                    "content": result_str,
                }
            )

        if _stuck or _cancelled:
            break

        # ── Trajectory reduction ──────────────────────────────────────────
        # Both passes REWRITE already-sent messages, which costs the cached
        # prefix from that point on — so they only run when this agent's
        # provider gives us no cache to lose. Write-time offload above already
        # keeps the bulk out; this is the uncached-provider path.
        if _reduce_on:
            # Cheap no-LLM pass first: clear stale bulky tool outputs so they
            # stop being resent every step. Self-limiting, protects the tail.
            prune_old_tool_results(messages, _diet_base_len)
        # Then the LLM reflect (diet) rewrites one EARLIER step for a smarter
        # takeaway. Best-effort: no-op if disabled or if anything goes wrong.
        if _reduce_on and _diet_cfg["enabled"]:
            await _diet.maybe_reduce(
                messages, _diet_base_len, user_message, on_status, _diet_cfg
            )

        # ── Plan recitation ───────────────────────────────────────────────
        # Last thing in the step, so the checkpoint sits at the very tail of the
        # context the next model call sees. The length guard makes two in a row
        # impossible if a step somehow appends nothing.
        if iteration % _RECITE_EVERY == 0 and len(messages) > _last_recite_len:
            _recite(messages, user_message)
            _last_recite_len = len(messages)
    else:
        # Safety cap hit — model never stopped calling tools. Salvage a coherent
        # answer instead of dumping raw trajectory.
        on_status(f"[warning] safety cap reached ({cap} steps) — wrapping up")
        final = await _final_answer(agent, messages, on_status)
        text = final or (
            f"[INCOMPLETE — safety cap of {cap} steps reached]\n\n"
            + (last_tool_result or last_text or "")
        )
        return {
            "text":       text,
            "task_id":    offloaded.get("task_id") if offloaded else None,
            "poll_path":  offloaded.get("poll_path", "") if offloaded else "",
            "result_key": offloaded.get("result_key", "") if offloaded else "",
            "trajectory": _trajectory(messages, text),
        }

    if _stuck:
        final = await _final_answer(agent, messages, on_status)
        text = final or (
            f"[INCOMPLETE — stuck in loop, same tool called {_CYCLE_REPEAT}× with identical args]\n\n"
            + (last_tool_result or last_text or "")
        )
        return {
            "text":       text,
            "task_id":    offloaded.get("task_id") if offloaded else None,
            "poll_path":  offloaded.get("poll_path", "") if offloaded else "",
            "result_key": offloaded.get("result_key", "") if offloaded else "",
            "trajectory": _trajectory(messages, text),
        }

    if _cancelled:
        text = last_text or last_tool_result or "[stopped by user]"
        return {
            "text":       text,
            "task_id":    offloaded.get("task_id") if offloaded else None,
            "poll_path":  offloaded.get("poll_path", "") if offloaded else "",
            "result_key": offloaded.get("result_key", "") if offloaded else "",
            "trajectory": _trajectory(messages, text),
        }

    # ── Skill creation trigger (background, non-blocking) ────────────────────
    # The counter is only a cheap PRE-FILTER to avoid reviewing trivial tasks.
    # The real decision — did the task succeed, and is there a durable lesson —
    # is made by the model inside create_skill_background, which can decline.
    # _prev_failed (the last tool result) is passed as the outcome signal so a
    # task that ended in failure never produces a skill.
    try:
        from anet.core import skill_manager as _sm
        _threshold = _sm._creation_threshold()
        if _total_tool_calls >= _threshold:
            _history_text = "\n".join(
                f"{m['role'].upper()}: {(m.get('content') or '')[:300]}"
                for m in messages
                if m.get("content") and m["role"] in ("user", "assistant", "tool")
            )
            asyncio.create_task(
                _sm.create_skill_background(
                    _history_text,
                    agent_name,
                    outcome_failed=_prev_failed,
                    had_retry=_had_retry,
                )
            )
    except Exception:
        pass

    text = last_text or last_tool_result or ""
    return {
        "text":       text,
        "task_id":    offloaded.get("task_id") if offloaded else None,
        "poll_path":  offloaded.get("poll_path", "") if offloaded else "",
        "result_key": offloaded.get("result_key", "") if offloaded else "",
        "trajectory": _trajectory(messages, text),
    }
