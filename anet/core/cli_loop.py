"""
cli_loop.py — one agent turn on a subscription backend (Claude Code / Codex).

orchestrator.run() hands over here when the agent's provider is a CLI backend.
The CLI drives the model ↔ tool iterations, but every tool call comes back to
this process: same tools, same name resolution, same confirm gate, same
write-time offload and cycle detection as the API loop. What the CLI does NOT
get is any tool of its own — ANet's toolset is the whole toolset.

Returns the same dict shape as orchestrator.run, including an OpenAI-format
`trajectory` (tool calls + results + answer), so AnetLoop persists the turn
exactly as it does for API models and the next turn's history renders the same.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import sys
import uuid
from typing import Callable

from anet.core import file_changes
from anet.core.context import (
    is_cancelled as _is_cancelled,
    on_confirm as _confirm_var,
    on_output as _output_var,
)


def _signature(name: str, args: dict) -> str:
    return f"{name}:{hashlib.md5(json.dumps(args, sort_keys=True, default=str).encode()).hexdigest()[:8]}"


async def run(agent: dict, tool_map: dict, messages: list[dict], user_message: str,
              on_status: Callable[[str], None]) -> dict:
    # Late imports: orchestrator imports this module, and owns the helpers.
    from anet.core import backends, deferred_tools, orchestrator as orch
    from anet.core.backends.render import build_prompt

    backend = backends.get(agent.get("provider"))
    agent_name = agent.get("name", "agent")
    cap = int(agent.get("max_steps") or orch._SAFETY_CAP)

    try:
        from anet.core.config_loader import load as _load_cfg
        _ctx = (_load_cfg() or {}).get("context") or {}
        offload_min = int(_ctx.get("offload_min_chars", orch._OFFLOAD_MIN_CHARS))
    except Exception:
        offload_min = orch._OFFLOAD_MIN_CHARS

    schemas = [tool_map[t]["schema"] for t in agent.get("tools", []) if t in tool_map]
    system, prompt = build_prompt(messages)

    new_msgs: list[dict] = []          # assistant tool_call + tool result pairs, in order
    steps = 0
    cycle_window: list[str] = []
    stuck = False
    total_calls = 0
    had_retry = False
    prev: dict = {"tool": None, "hash": None, "failed": False}
    # Confirm prompts and state-changing tools run one at a time; read-only
    # calls the model issues in parallel are allowed to overlap.
    write_lock = asyncio.Lock()

    async def call_tool(called_name: str, arguments: dict) -> tuple[str, bool]:
        nonlocal steps, stuck, total_calls, had_retry
        if _is_cancelled():
            return json.dumps({"error": "Cancelled by user. Stop and reply."}), True
        if stuck:
            return json.dumps({"error": "Stopped: you were repeating the same action. Give your final answer now."}), True
        steps += 1
        if steps > cap:
            return json.dumps({"error": f"Step limit ({cap}) reached. Do not call more tools — give your final answer now."}), True

        arguments = dict(arguments or {})
        arguments["_agent_name"] = agent_name
        # Recorded as the model made it; dispatched as the tool it names.
        recorded_name = called_name
        recorded_args = {k: v for k, v in arguments.items() if k != "_agent_name"}
        called_name, arguments, answered = deferred_tools.unwrap(called_name, arguments, tool_map)
        if answered is not None:
            on_status(f"loading tool: {(arguments or {}).get('name') or called_name}...")
            return _record(recorded_name, recorded_args, json.dumps(answered, default=str)), False

        total_calls += 1
        h = hashlib.md5(json.dumps(arguments, sort_keys=True, default=str).encode()).hexdigest()[:8]
        if prev["tool"] == called_name and prev["hash"] != h:
            had_retry = True
        if called_name == "shell_tool" and prev["tool"] == "shell_tool" and prev["failed"]:
            had_retry = True
        prev["tool"], prev["hash"] = called_name, h

        read_only = orch._is_read_only(called_name, arguments)
        if not read_only:
            sig = _signature(called_name, arguments)
            cycle_window.append(sig)
            if len(cycle_window) > orch._CYCLE_WINDOW:
                cycle_window.pop(0)
            if cycle_window.count(sig) >= orch._CYCLE_REPEAT:
                on_status(f"[warning] cycle detected — '{called_name}' repeating, stopping")
                stuck = True
                return json.dumps({"error": "Stopped: same action repeated. Give your final answer now."}), True

        action_hint = f"[{arguments['action']}]" if "action" in arguments else ""
        on_status(f"using tool: {called_name} {action_hint}".strip() + "...")


        # ── resolve + confirm ──────────────────────────────────────────────
        tool_name, args = None, arguments
        if called_name in tool_map:
            tool_name = called_name
        elif resolved := orch._resolve_action(called_name, tool_map):
            tool_name, action_name = resolved
            args = {"action": action_name, **arguments}
            on_status(f"  → resolved '{called_name}' to '{tool_name}' action")

        result: object
        declined = False
        change = None
        if tool_name is None:
            on_status(f"[warning] unknown tool '{called_name}' — skipping")
            result = {"error": f"Tool '{called_name}' is not available."}
        else:
            async def execute():
                nonlocal declined, change
                if orch._needs_confirm(tool_name, args):
                    allowed = await _confirm_var.get()(tool_name, args.get("action", "run"), args)
                    if not allowed:
                        on_status(f"  [skipped] user declined {tool_name}")
                        declined = True
                        return {"error": f"User declined action '{args.get('action', tool_name)}'."}
                try:
                    snapshot = file_changes.before(tool_name, args)
                    out = await tool_map[tool_name]["run"](args)
                    change = file_changes.after(snapshot, out)
                    return out
                except Exception as exc:
                    print(f"[cli_loop] tool '{tool_name}' raised: {exc}", file=sys.stderr)
                    return {"error": str(exc)}

            if read_only and not orch._needs_confirm(tool_name, args):
                result = await execute()
            else:
                async with write_lock:
                    result = await execute()

        failed = isinstance(result, dict) and "error" in result
        prev["failed"] = failed and not declined

        if change is not None:
            _output_var.get()(change)

        result_str = json.dumps(result, default=str)
        if (offload_min > 0 and len(result_str) > offload_min and not failed
                and (tool_name or called_name) not in orch._NO_OFFLOAD_TOOLS):
            result_str = orch._offload_result(tool_name or called_name, result_str)

        return _record(recorded_name, recorded_args, result_str), failed

    def _record(name: str, args: dict, result_str: str) -> str:
        call_id = f"call_{uuid.uuid4().hex[:12]}"
        new_msgs.append({"role": "assistant", "content": None, "tool_calls": [{
            "id": call_id, "type": "function",
            "function": {"name": name, "arguments": json.dumps(args, default=str)},
        }]})
        new_msgs.append({"role": "tool", "tool_call_id": call_id, "content": result_str})
        return result_str

    on_status(f"{agent_name}: thinking ({backend.name})...")
    try:
        text = await backend.run_agent(
            system=system, prompt=prompt, tools=schemas, call_tool=call_tool,
            model=agent.get("model"), max_turns=cap + 5, on_status=on_status,
            stage=agent_name,
        )
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        on_status(f"[error] {backend.name} call failed: {exc}")
        text = f"An error occurred while contacting {backend.name}: {exc}"

    text = (text or "").strip()
    if _is_cancelled() and not text:
        text = "[stopped by user]"

    # Skill creation: same pre-filter as the API loop.
    try:
        from anet.core import skill_manager as _sm
        if total_calls >= _sm._creation_threshold():
            history_text = "\n".join(
                f"{m['role'].upper()}: {(m.get('content') or '')[:300]}"
                for m in (messages + new_msgs)
                if m.get("content") and m["role"] in ("user", "assistant", "tool")
            )
            asyncio.create_task(_sm.create_skill_background(
                history_text, agent_name, outcome_failed=prev["failed"], had_retry=had_retry))
    except Exception:
        pass

    trajectory = list(messages[1:]) + new_msgs
    if text:
        trajectory.append({"role": "assistant", "content": text})
    return {"text": text, "task_id": None, "poll_path": "", "result_key": "",
            "trajectory": trajectory}
