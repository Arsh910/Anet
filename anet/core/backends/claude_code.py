"""
claude_code.py — Claude models via the user's logged-in Claude Code CLI.

One `claude -p` process per call, driven over stream-json on stdin/stdout:

    claude -p --input-format stream-json --output-format stream-json --verbose
           --system-prompt-file <ANet's prompt> --tools ""
           --mcp-config {"mcpServers":{"anet":{"type":"sdk","name":"anet"}}}
           --strict-mcp-config --setting-sources "" --disable-slash-commands
           --no-session-persistence --permission-prompt-tool stdio

`--tools ""` removes every built-in tool and `--system-prompt-file` replaces
Claude Code's own prompt, so the model sees ANet's prompt and ANet's tools only.
The "sdk" MCP server is served by THIS process over the control protocol: the
CLI sends `control_request{subtype: mcp_message}` with a JSON-RPC message, ANet
answers with `control_response`. Tools therefore run inside ANet — same confirm
gate, same live state — with no port, no extra process.

ANTHROPIC_API_KEY is stripped from the child's environment: if it were set the
CLI would bill the API key instead of the subscription the user meant to use.
"""
from __future__ import annotations

import asyncio
import json
import subprocess
import tempfile
import uuid
from pathlib import Path

from anet.core.backends.base import (
    BackendError, CliBackend, JsonLinePipe, LoopQueue, ToolCaller, Usage,
    backend_config, child_env, resolve_command, sandbox_cwd,
)
from anet.core.backends.render import mcp_tool

_MCP_NAME = "anet"
_TOOL_PREFIX = f"mcp__{_MCP_NAME}__"
_CALL_TIMEOUT = 900       # seconds of silence before a call is abandoned
_MODEL_WORDS = ("claude", "sonnet", "opus", "haiku", "fable")


class ClaudeCodeBackend(CliBackend):
    name = "claude_code"
    default_cheap_model = "haiku"

    def accepts_model(self, model: str | None) -> bool:
        m = (model or "").lower()
        return any(w in m for w in _MODEL_WORDS)

    def pick_model(self, model: str | None) -> str | None:
        if not model or not self.accepts_model(model):
            return None
        # "anthropic/claude-sonnet-4.6" (OpenRouter style) → "claude-sonnet-4.6"
        return model.split("/", 1)[1] if "/" in model else model

    def _argv(self) -> list[str]:
        return resolve_command("claude", backend_config(self.name).get("command"))

    # ── status ────────────────────────────────────────────────────────────────

    def status(self) -> tuple[bool, str]:
        try:
            argv = self._argv()
        except BackendError as exc:
            return False, str(exc)
        try:
            out = subprocess.run(argv + ["auth", "status"], capture_output=True, text=True,
                                 timeout=30, env=child_env(("ANTHROPIC_API_KEY",)))
            data = json.loads(out.stdout or "{}")
        except Exception as exc:
            return False, f"could not check login: {exc}"
        if not data.get("loggedIn"):
            return False, "not logged in — run `claude` and use /login"
        return True, f"logged in ({data.get('authMethod', 'unknown')})"

    # ── one call ──────────────────────────────────────────────────────────────

    async def _run(self, *, system: str, prompt: str, tools: list[dict],
                   call_tool: ToolCaller | None, model: str | None,
                   max_turns: int | None, on_status, effort: str | None) -> tuple[str, Usage]:
        tmpdir = Path(tempfile.mkdtemp(prefix="anet-cc-"))
        sys_file = tmpdir / "system.txt"
        sys_file.write_text(system or "You are a helpful assistant.", encoding="utf-8")

        argv = self._argv() + [
            "-p", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
            "--system-prompt-file", str(sys_file),
            "--tools", "",
            "--strict-mcp-config", "--setting-sources", "",
            "--disable-slash-commands", "--no-session-persistence",
            "--permission-prompt-tool", "stdio",
        ]
        mcp_tools = [mcp_tool(t) for t in tools]
        if mcp_tools:
            mcp_file = tmpdir / "mcp.json"
            mcp_file.write_text(json.dumps(
                {"mcpServers": {_MCP_NAME: {"type": "sdk", "name": _MCP_NAME}}}), encoding="utf-8")
            argv += ["--mcp-config", str(mcp_file)]
        chosen = self.pick_model(model)
        if chosen:
            argv += ["--model", chosen]
        if max_turns:
            argv += ["--max-turns", str(int(max_turns))]
        argv += [str(a) for a in backend_config(self.name).get("extra_args") or []]

        inbox = LoopQueue()
        exit_marker = object()
        pipe = JsonLinePipe(
            argv, cwd=sandbox_cwd(), env=child_env(("ANTHROPIC_API_KEY",)),
            on_message=inbox.put_threadsafe,
            on_exit=lambda code, err: inbox.put_threadsafe((exit_marker, code, err)),
        )

        def reply(request_id: str, response: dict) -> None:
            pipe.send({"type": "control_response",
                       "response": {"subtype": "success", "request_id": request_id,
                                    "response": response}})

        async def handle_mcp(request_id: str, msg: dict) -> None:
            method, mid = msg.get("method"), msg.get("id")
            if method == "initialize":
                res = {"jsonrpc": "2.0", "id": mid, "result": {
                    "protocolVersion": (msg.get("params") or {}).get("protocolVersion", "2024-11-05"),
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": _MCP_NAME, "version": "1"}}}
            elif method == "tools/list":
                res = {"jsonrpc": "2.0", "id": mid, "result": {"tools": mcp_tools}}
            elif method == "tools/call":
                params = msg.get("params") or {}
                name = params.get("name") or ""
                args = params.get("arguments") or {}
                if call_tool is None:
                    text, is_err = f"Tool '{name}' is not available.", True
                else:
                    try:
                        text, is_err = await call_tool(name, dict(args))
                    except Exception as exc:
                        text, is_err = json.dumps({"error": str(exc)}), True
                res = {"jsonrpc": "2.0", "id": mid, "result": {
                    "content": [{"type": "text", "text": text}], "isError": bool(is_err)}}
            elif mid is None:
                res = {"jsonrpc": "2.0", "result": {}}          # notification ack
            else:
                res = {"jsonrpc": "2.0", "id": mid,
                       "error": {"code": -32601, "message": f"method not found: {method}"}}
            reply(request_id, {"mcp_response": res})

        def handle_permission(request_id: str, req: dict) -> None:
            tool = req.get("tool_name") or ""
            if tool.startswith(_TOOL_PREFIX):
                # ANet's own confirm gate runs inside the tool call itself.
                reply(request_id, {"behavior": "allow", "updatedInput": req.get("input") or {}})
            else:
                reply(request_id, {"behavior": "deny",
                                   "message": "Only ANet tools are available in this session."})

        tasks: set[asyncio.Task] = set()
        usage = Usage()
        try:
            pipe.send({"type": "control_request", "request_id": f"init_{uuid.uuid4().hex[:8]}",
                       "request": {"subtype": "initialize", "hooks": None}})
            sent_prompt = False
            while True:
                try:
                    msg = await inbox.get(timeout=_CALL_TIMEOUT)
                except asyncio.TimeoutError:
                    raise BackendError(f"claude_code: no output for {_CALL_TIMEOUT}s — gave up")

                if isinstance(msg, tuple) and msg and msg[0] is exit_marker:
                    _, code, err = msg
                    raise BackendError(f"claude_code exited (code {code}) before finishing. {err.strip()[-600:]}")

                kind = msg.get("type")
                if kind == "control_response":
                    if not sent_prompt:
                        pipe.send({"type": "user",
                                   "message": {"role": "user", "content": prompt}})
                        sent_prompt = True
                elif kind == "control_request":
                    req = msg.get("request") or {}
                    sub = req.get("subtype")
                    rid = msg.get("request_id")
                    if sub == "mcp_message":
                        # A task per call: tool calls can be slow (or wait on the
                        # user's y/n), and the reader must keep draining meanwhile.
                        t = asyncio.create_task(handle_mcp(rid, req.get("message") or {}))
                        tasks.add(t)
                        t.add_done_callback(tasks.discard)
                    elif sub == "can_use_tool":
                        handle_permission(rid, req)
                    else:
                        reply(rid, {})
                # Tool-call progress is reported by the caller when the call
                # actually runs (cli_loop); echoing it here doubled every line.
                elif kind == "result":
                    u = msg.get("usage") or {}
                    cr = int(u.get("cache_read_input_tokens") or 0)
                    cw = int(u.get("cache_creation_input_tokens") or 0)
                    usage = Usage(input=int(u.get("input_tokens") or 0) + cr + cw,
                                  output=int(u.get("output_tokens") or 0),
                                  cache_read=cr, cache_write=cw)
                    text = msg.get("result") or ""
                    if msg.get("is_error") or str(msg.get("subtype", "")).startswith("error"):
                        detail = text or msg.get("subtype") or "unknown error"
                        if msg.get("subtype") == "error_max_turns":
                            return (text or "[stopped: turn limit reached]"), usage
                        raise BackendError(f"claude_code: {detail}")
                    return text, usage
        finally:
            for t in tasks:
                t.cancel()
            pipe.close_stdin()
            try:
                await asyncio.to_thread(pipe.proc.wait, 10)
            except Exception:
                pipe.kill()
            pipe.kill()
            try:
                for f in tmpdir.iterdir():
                    f.unlink()
                tmpdir.rmdir()
            except Exception:
                pass
