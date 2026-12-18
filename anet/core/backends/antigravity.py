"""
antigravity.py — Gemini models via the user's logged-in Antigravity CLI (`agy`).

One `agy acp` process per call, driven over the Agent Client Protocol (JSON-RPC
on stdio):

    agy acp --agent anet --include-default-customizations=false
            --app-data-dir anet-agy
    initialize   → session/new { cwd, mcpServers: [ANet's tools over HTTP] }
                 → session/set_model → session/prompt

How the model ends up seeing only ANet:
  * The call runs in a throwaway workspace holding one custom agent,
    `.agents/agents/anet/agent.md`, whose body is ANet's system prompt and
    whose frontmatter sets `excludeDefaultComponents: true`. That drops
    Antigravity's own system prompt and built-in tools: "hi" costs ~0.7k input
    tokens instead of ~8.4k with the default agent.
  * `--include-default-customizations=false` keeps the user's global rules,
    hooks and MCP servers out of ANet's calls.
  * ANet's tools are served by a small MCP server inside THIS process, on
    127.0.0.1 with a random port and bearer token, handed to the session in
    session/new. Each tool is marked `antigravity/alwaysLoad` so the model sees
    it directly (as mcp_anet_<tool>) rather than behind a lazy-loading proxy.
    Calls run in ANet — same confirm gate, same live state.
  * Antigravity asks permission (session/request_permission) before each tool
    call. ANet allows its own tools (their confirm gate runs inside the call)
    and refuses anything else. A few housekeeping tools remain on the agent
    (list_resources, read_resource, manage_task); they are refused the same way.
  * `--app-data-dir anet-agy` keeps ANet's calls out of the user's own
    Antigravity conversation history. Sign-in is shared, so no second login.

GEMINI_API_KEY / GOOGLE_API_KEY are stripped from the child's environment so
the CLI uses the subscription sign-in, never a key that would be billed.
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import json
import secrets
import shutil
import subprocess
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from anet.core.backends.base import (
    BackendError, CliBackend, JsonLinePipe, LoopQueue, ToolCaller, Usage,
    backend_config, child_env, resolve_command,
)
from anet.core.backends.render import mcp_tool

_MCP_NAME = "anet"
_TOOL_PREFIX = f"mcp_{_MCP_NAME}_"
_AGENT_NAME = "anet"
_CALL_TIMEOUT = 900          # seconds of silence before a call is abandoned
_REQUEST_TIMEOUT = 120
_EFFORTS = ("low", "medium", "high", "xhigh")
_DROP_ENV = ("GEMINI_API_KEY", "GOOGLE_API_KEY")
# Argument keys Antigravity adds to every tool call for its own UI.
_INJECTED_ARGS = ("toolSummary",)


def _agent_file(system: str) -> str:
    return (
        "---\n"
        f"name: {_AGENT_NAME}\n"
        "description: ANet front door agent\n"
        "excludeDefaultComponents: true\n"
        "---\n"
        f"{system or 'You are a helpful assistant.'}\n"
    )


def resolve_model(want: str | None, available: list[str]) -> str | None:
    """Map a configured model onto one this account offers, or None for the
    CLI's default. Accepts a full id (gemini-4-hydrogen-low), an effort word
    (low / medium / high / xhigh), or a family prefix (gemini-4-hydrogen → its
    -high variant, matching the CLI default)."""
    if not want or not available:
        return None
    w = want.strip().lower().split("/")[-1]
    if w in available:
        return w
    if w in _EFFORTS:
        return next((m for m in available if m.endswith(f"-{w}")), None)
    family = [m for m in available if m.startswith(w)]
    if family:
        return next((m for m in family if m.endswith("-high")), family[0])
    return None


# ── ANet's tools as an in-process MCP server ──────────────────────────────────

class _McpServer:
    """Streamable-HTTP MCP endpoint on 127.0.0.1 for one call.

    Requests arrive on server threads. tools/call is handed to the asyncio
    loop running the call (via `inbox`), so the tool runs in that task's
    context — the confirm gate and other context variables are there — and the
    server thread waits for its result."""

    def __init__(self, tools: list[dict], inbox: LoopQueue) -> None:
        self.token = secrets.token_urlsafe(24)
        self._tools = tools
        self._inbox = inbox
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_a):
                pass

            def _authorised(self) -> bool:
                if self.headers.get("Authorization") == f"Bearer {outer.token}":
                    return True
                self.send_response(401)
                self.end_headers()
                return False

            def do_GET(self):          # no server-initiated stream
                if self._authorised():
                    self.send_response(405)
                    self.end_headers()

            def do_DELETE(self):
                if self._authorised():
                    self.send_response(200)
                    self.end_headers()

            def do_POST(self):
                if not self._authorised():
                    return
                try:
                    body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
                except ValueError:
                    self.send_response(400)
                    self.end_headers()
                    return
                batch = body if isinstance(body, list) else [body]
                out = [r for r in (outer._handle(m) for m in batch) if r is not None]
                if not out:
                    self.send_response(202)
                    self.end_headers()
                    return
                data = json.dumps(out if isinstance(body, list) else out[0]).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._httpd.daemon_threads = True
        threading.Thread(target=self._httpd.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self._httpd.server_address[1]}/mcp"

    def _handle(self, msg: dict) -> dict | None:
        method, mid = msg.get("method"), msg.get("id")
        if mid is None:
            return None                                       # notification
        if method == "initialize":
            result = {
                "protocolVersion": (msg.get("params") or {}).get("protocolVersion", "2025-03-26"),
                "capabilities": {"tools": {}},
                "serverInfo": {"name": _MCP_NAME, "version": "1"},
            }
        elif method in ("ping", "server/discover"):
            result = {}
        elif method == "tools/list":
            result = {"tools": self._tools}
        elif method == "tools/call":
            params = msg.get("params") or {}
            fut: concurrent.futures.Future = concurrent.futures.Future()
            args = {k: v for k, v in (params.get("arguments") or {}).items()
                    if k not in _INJECTED_ARGS}
            self._inbox.put_threadsafe(("tool", params.get("name") or "", args, fut))
            try:
                text, is_err = fut.result(timeout=_CALL_TIMEOUT)
            except Exception as exc:
                text, is_err = json.dumps({"error": f"tool call failed: {exc}"}), True
            result = {"content": [{"type": "text", "text": text}], "isError": bool(is_err)}
        else:
            return {"jsonrpc": "2.0", "id": mid,
                    "error": {"code": -32601, "message": f"method not found: {method}"}}
        return {"jsonrpc": "2.0", "id": mid, "result": result}

    def spec(self) -> dict:
        return {"type": "http", "name": _MCP_NAME, "url": self.url,
                "headers": [{"name": "Authorization", "value": f"Bearer {self.token}"}]}

    def close(self) -> None:
        try:
            self._httpd.shutdown()
            self._httpd.server_close()
        except Exception:
            pass


# ── Backend ───────────────────────────────────────────────────────────────────

def _usage(u: dict) -> Usage:
    """agy's inputTokens leaves out cached tokens (input + cached + output =
    totalTokens); ANet's Usage.input includes them."""
    cr, cw = int(u.get("cachedReadTokens") or 0), int(u.get("cachedWriteTokens") or 0)
    return Usage(input=int(u.get("inputTokens") or 0) + cr + cw,
                 output=int(u.get("outputTokens") or 0), cache_read=cr, cache_write=cw)


class AntigravityBackend(CliBackend):
    name = "antigravity"
    default_cheap_model = "low"          # → gemini-…-low on this account

    def accepts_model(self, model: str | None) -> bool:
        m = (model or "").strip().lower().split("/")[-1]
        return m in _EFFORTS or m.startswith("gemini") or "hydrogen" in m

    def pick_model(self, model: str | None) -> str | None:
        if not model or not self.accepts_model(model):
            return None
        return model.strip().split("/")[-1]

    def _argv(self) -> list[str]:
        return resolve_command("agy", backend_config(self.name).get("command"))

    # ── status ────────────────────────────────────────────────────────────────

    def status(self) -> tuple[bool, str]:
        try:
            argv = self._argv()
        except BackendError as exc:
            return False, str(exc)
        try:
            out = subprocess.run(argv + ["models"], capture_output=True, text=True,
                                 timeout=60, env=child_env(_DROP_ENV))
            text = (out.stdout + out.stderr).strip()
        except Exception as exc:
            return False, f"could not check login: {exc}"
        models = [ln.split()[0] for ln in text.splitlines()
                  if ln.strip().lower().startswith("gemini")]
        if out.returncode != 0 or not models:
            low = text.lower()
            if "log" in low or "auth" in low or "sign" in low:
                return False, "not logged in — run `agy` and sign in with Google"
            return False, f"could not list models: {text.splitlines()[-1] if text else 'no output'}"
        return True, f"logged in ({len(models)} models)"

    # ── one call ──────────────────────────────────────────────────────────────

    async def _run(self, *, system: str, prompt: str, tools: list[dict],
                   call_tool: ToolCaller | None, model: str | None,
                   max_turns: int | None, on_status, effort: str | None) -> tuple[str, Usage]:
        cfg = backend_config(self.name)
        work = Path(tempfile.mkdtemp(prefix="anet-agy-"))
        agent_dir = work / ".agents" / "agents" / _AGENT_NAME
        agent_dir.mkdir(parents=True)
        (agent_dir / "agent.md").write_text(_agent_file(system), encoding="utf-8")

        argv = self._argv() + [
            "acp", "--agent", _AGENT_NAME,
            "--include-default-customizations=false",
            "--app-data-dir", str(cfg.get("app_data_dir") or "anet-agy"),
        ] + [str(a) for a in cfg.get("extra_args") or []]

        inbox = LoopQueue()
        exit_marker = object()
        mcp: _McpServer | None = None
        if tools:
            mcp_tools = []
            for t in tools:
                d = mcp_tool(t)
                d["_meta"] = {"antigravity/alwaysLoad": True}
                mcp_tools.append(d)
            mcp = _McpServer(mcp_tools, inbox)

        pipe = JsonLinePipe(
            argv, cwd=str(work), env=child_env(_DROP_ENV),
            on_message=inbox.put_threadsafe,
            on_exit=lambda code, err: inbox.put_threadsafe((exit_marker, code, err)),
        )

        next_id = 0
        responses: dict[int, dict] = {}
        tasks: set[asyncio.Task] = set()
        chunks: dict[str, list[str]] = {}       # messageId → text chunks
        order: list[str] = []
        session_id: str | None = None

        async def run_tool(name: str, args: dict, fut: concurrent.futures.Future) -> None:
            if call_tool is None:
                res = (f"Tool '{name}' is not available.", True)
            else:
                try:
                    res = await call_tool(name, dict(args))
                except Exception as exc:
                    res = (json.dumps({"error": str(exc)}), True)
            if not fut.done():
                fut.set_result(res)

        def answer_permission(rid, params: dict) -> None:
            call = params.get("toolCall") or {}
            name = str(call.get("name") or call.get("title") or "")
            name = name.removeprefix("Run ").strip()
            opts = params.get("options") or []
            ok = name.startswith(_TOOL_PREFIX)
            kinds = ("allow_once", "allow_always") if ok else ("reject_once", "reject_always")
            choice = next((o.get("optionId") for k in kinds for o in opts if o.get("kind") == k), None)
            outcome = ({"outcome": "selected", "optionId": choice} if choice
                       else {"outcome": "cancelled"})
            pipe.send({"jsonrpc": "2.0", "id": rid, "result": {"outcome": outcome}})

        def handle(msg) -> None:
            if isinstance(msg, tuple):
                if msg and msg[0] is exit_marker:
                    _, code, err = msg
                    raise BackendError(f"antigravity exited (code {code}) before finishing. "
                                       f"{(err or '').strip()[-600:]}")
                if msg and msg[0] == "tool":
                    _, name, args, fut = msg
                    t = asyncio.create_task(run_tool(name, args, fut))
                    tasks.add(t)
                    t.add_done_callback(tasks.discard)
                return
            method = msg.get("method")
            if "id" in msg and not method:                       # a response
                responses[msg["id"]] = msg
                return
            params = msg.get("params") or {}
            if method == "session/request_permission":
                answer_permission(msg["id"], params)
            elif "id" in msg:                                     # other agent → client request
                pipe.send({"jsonrpc": "2.0", "id": msg["id"],
                           "error": {"code": -32601, "message": "not supported by ANet"}})
            elif method == "session/update":
                up = params.get("update") or {}
                if up.get("sessionUpdate") == "agent_message_chunk":
                    content = up.get("content") or {}
                    if content.get("type") == "text":
                        mid = str(up.get("messageId") or "")
                        if mid not in chunks:
                            chunks[mid] = []
                            order.append(mid)
                        chunks[mid].append(content.get("text") or "")

        async def rpc(method: str, params: dict, timeout: float = _REQUEST_TIMEOUT) -> dict:
            nonlocal next_id
            next_id += 1
            rid = next_id
            pipe.send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
            while rid not in responses:
                try:
                    handle(await inbox.get(timeout=timeout))
                except asyncio.TimeoutError:
                    raise BackendError(f"antigravity: {method} — no answer for {int(timeout)}s")
            msg = responses.pop(rid)
            if "error" in msg:
                err = msg["error"]
                detail = err.get("message", err) if isinstance(err, dict) else err
                if "auth" in str(detail).lower() or "login" in str(detail).lower():
                    raise BackendError("antigravity: not logged in — run `agy` and sign in with Google")
                raise BackendError(f"antigravity: {method} failed: {detail}")
            return msg.get("result") or {}

        try:
            await rpc("initialize", {
                "protocolVersion": 1,
                "clientCapabilities": {"fs": {"readTextFile": False, "writeTextFile": False},
                                       "terminal": False},
                "clientInfo": {"name": "anet", "version": "0.0.3"},
            })
            new = await rpc("session/new", {"cwd": str(work),
                                            "mcpServers": [mcp.spec()] if mcp else []})
            session_id = new.get("sessionId")
            if not session_id:
                raise BackendError("antigravity: session/new returned no session id")
            available = [m.get("modelId") for m in
                         ((new.get("models") or {}).get("availableModels") or []) if m.get("modelId")]
            want = self.pick_model(model)
            if effort and not want:
                want = effort
            chosen = resolve_model(want, available)
            current = (new.get("models") or {}).get("currentModelId")
            if chosen and chosen != current:
                await rpc("session/set_model", {"sessionId": session_id, "modelId": chosen})

            result = await rpc("session/prompt", {
                "sessionId": session_id,
                "prompt": [{"type": "text", "text": prompt}],
            }, timeout=_CALL_TIMEOUT)

            u = result.get("usage") or {}
            usage = _usage(u)
            # The answer is the last message; earlier ones are preambles to tool calls.
            text = "".join(chunks[order[-1]]).strip() if order else ""
            stop = result.get("stopReason")
            if stop == "refusal":
                raise BackendError("antigravity: the model refused this request")
            if stop in ("max_tokens", "max_turn_requests") and not text:
                return f"[stopped: {stop}]", usage
            if stop == "cancelled" and not text:
                return "[stopped]", usage
            return text, usage
        except asyncio.CancelledError:
            if session_id:
                try:
                    pipe.send({"jsonrpc": "2.0", "method": "session/cancel",
                               "params": {"sessionId": session_id}})
                except Exception:
                    pass
            raise
        finally:
            for t in tasks:
                t.cancel()
            if mcp:
                mcp.close()
            pipe.close_stdin()
            pipe.kill()
            shutil.rmtree(work, ignore_errors=True)
