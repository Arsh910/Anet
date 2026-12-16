"""
codex.py — OpenAI models via the user's logged-in Codex CLI (ChatGPT sign-in).

One long-lived `codex app-server` process (JSON-RPC over stdio) serves every
call; each call is its own ephemeral thread:

    thread/start  { baseInstructions: <ANet's prompt>,
                    dynamicTools:     <ANet's tools>,
                    environments:     [],            # no shell, no file access
                    ephemeral: true, approvalPolicy: "never" }
    turn/start    { input: [{type: text, text: <prompt>}] }

When the model calls a tool, the server sends `item/tool/call`; ANet runs the
tool in-process and answers. The turn ends with `turn/completed`; usage comes
from `thread/tokenUsage/updated`.

Codex injects its own context beyond baseInstructions (~8k tokens, almost all
served from cache). The default app-server flags switch off the optional
features that add more; override with backends.codex.server_args.
"""
from __future__ import annotations

import asyncio
import json
import subprocess
import threading

from anet.core.backends.base import (
    BackendError, CliBackend, JsonLinePipe, LoopQueue, ToolCaller, Usage,
    backend_config, child_env, resolve_command, sandbox_cwd,
)

_CALL_TIMEOUT = 900
_REQUEST_TIMEOUT = 60
_MODEL_PREFIXES = ("gpt", "o1", "o3", "o4", "codex")

# Optional Codex features that add context/tools ANet does not use. Verified to
# keep app-server starting cleanly on codex-cli 0.178.
_DEFAULT_SERVER_ARGS = [
    "-c", "project_doc_max_bytes=0",
    "--disable", "apps", "--disable", "plugins", "--disable", "browser_use",
    "--disable", "computer_use", "--disable", "image_generation", "--disable", "goals",
    "--disable", "multi_agent", "--disable", "hooks", "--disable", "model_catalog_in_context",
    "--disable", "in_app_browser",
]


class _Server:
    """The shared app-server process and its request/notification routing."""

    def __init__(self, argv: list[str]) -> None:
        self._lock = threading.Lock()
        self._next_id = 0
        self._pending: dict[int, LoopQueue] = {}            # request id → waiter
        self._threads: dict[str, LoopQueue] = {}            # thread id → event sink
        self.dead: str | None = None
        self.pipe = JsonLinePipe(argv, cwd=sandbox_cwd(), env=child_env(),
                                 on_message=self._dispatch, on_exit=self._on_exit)

    # reader thread
    def _dispatch(self, msg: dict) -> None:
        if "id" in msg and "method" not in msg:                 # response
            with self._lock:
                waiter = self._pending.pop(msg["id"], None)
            if waiter:
                waiter.put_threadsafe(msg)
            return
        params = msg.get("params") or {}
        tid = params.get("threadId") or (params.get("thread") or {}).get("id")
        if tid:
            with self._lock:
                sink = self._threads.get(tid)
            if sink:
                sink.put_threadsafe(msg)
                return
        if "id" in msg:                                         # unroutable server request
            self.pipe.send({"id": msg["id"], "error": {"code": -32601, "message": "no handler"}})

    def _on_exit(self, code, err: str) -> None:
        self.dead = f"codex app-server exited (code {code}). {err.strip()[-600:]}"
        with self._lock:
            waiters = list(self._pending.values()) + list(self._threads.values())
            self._pending.clear()
        for w in waiters:
            w.put_threadsafe({"__dead__": self.dead})

    def notify(self, method: str, params: dict | None = None) -> None:
        msg = {"method": method}
        if params is not None:
            msg["params"] = params
        self.pipe.send(msg)

    def fire(self, method: str, params: dict) -> None:
        """Send a request whose response nobody waits for (it is dropped on arrival)."""
        with self._lock:
            self._next_id += 1
            rid = self._next_id
        self.pipe.send({"id": rid, "method": method, "params": params})

    def respond(self, rid, result: dict) -> None:
        self.pipe.send({"id": rid, "result": result})

    async def request(self, method: str, params: dict, timeout: float = _REQUEST_TIMEOUT) -> dict:
        if self.dead:
            raise BackendError(self.dead)
        waiter = LoopQueue()
        with self._lock:
            self._next_id += 1
            rid = self._next_id
            self._pending[rid] = waiter
        self.pipe.send({"id": rid, "method": method, "params": params})
        try:
            msg = await waiter.get(timeout=timeout)
        except asyncio.TimeoutError:
            with self._lock:
                self._pending.pop(rid, None)
            raise BackendError(f"codex: {method} timed out")
        if "__dead__" in msg:
            raise BackendError(msg["__dead__"])
        if "error" in msg:
            err = msg["error"]
            raise BackendError(f"codex: {method} failed: {err.get('message', err)}")
        return msg.get("result") or {}

    def subscribe(self, thread_id: str, sink: LoopQueue) -> None:
        with self._lock:
            self._threads[thread_id] = sink

    def unsubscribe(self, thread_id: str) -> None:
        with self._lock:
            self._threads.pop(thread_id, None)


class CodexBackend(CliBackend):
    name = "codex"
    default_cheap_model = None          # the CLI default, run at low effort
    # Codex gets no environment of its own (environments: []), so it cannot run
    # commands or touch files whatever this says — every action goes through
    # ANet's tools and ANet's confirm gate. What this DOES change is the
    # permissions text Codex shows the model: under "read-only" the model
    # refuses to call ANet's write tools at all ("the filesystem is read-only").
    _SANDBOX = "danger-full-access"

    def __init__(self) -> None:
        self._server: _Server | None = None
        self._start_lock = threading.Lock()
        self._ready: asyncio.Future | None = None
        self._init_loop = None

    def accepts_model(self, model: str | None) -> bool:
        m = (model or "").lower().split("/")[-1]
        return m.startswith(_MODEL_PREFIXES)

    def pick_model(self, model: str | None) -> str | None:
        if not model or not self.accepts_model(model):
            return None
        return model.split("/")[-1]       # "openai/gpt-5.4" → "gpt-5.4"

    def _argv(self) -> list[str]:
        return resolve_command("codex", backend_config(self.name).get("command"))

    # ── status ────────────────────────────────────────────────────────────────

    def status(self) -> tuple[bool, str]:
        try:
            argv = self._argv()
        except BackendError as exc:
            return False, str(exc)
        try:
            out = subprocess.run(argv + ["login", "status"], capture_output=True, text=True,
                                 timeout=30)
            text = (out.stdout + out.stderr).strip()
        except Exception as exc:
            return False, f"could not check login: {exc}"
        if out.returncode != 0 or "not logged in" in text.lower():
            return False, "not logged in — run `codex login`"
        return True, text.splitlines()[0] if text else "logged in"

    # ── server lifecycle ──────────────────────────────────────────────────────

    async def _get_server(self) -> _Server:
        srv = self._server
        if (srv is not None and srv.dead is None and srv.pipe.alive()
                and getattr(srv, "init_state", "") == "ready"):
            return srv
        with self._start_lock:
            srv = self._server
            if srv is None or srv.dead is not None or not srv.pipe.alive():
                cfg = backend_config(self.name)
                server_args = cfg.get("server_args")
                if not isinstance(server_args, list):
                    server_args = _DEFAULT_SERVER_ARGS
                argv = self._argv() + ["app-server"] + [str(a) for a in server_args]
                srv = _Server(argv)
                srv.init_state = "new"
                self._server = srv
            first = srv.init_state == "new"
            if first:
                srv.init_state = "pending"
        if first:
            try:
                await srv.request("initialize", {
                    "clientInfo": {"name": "anet", "title": "ANet", "version": "0.0.2"},
                    "capabilities": {"experimentalApi": True},
                })
                srv.notify("initialized")
                srv.init_state = "ready"
            except Exception:
                srv.init_state = "failed"
                raise
        while srv.init_state == "pending":          # another caller is initialising
            await asyncio.sleep(0.05)
        if srv.init_state != "ready":
            raise BackendError(srv.dead or "codex: app-server failed to initialise")
        return srv

    def close(self) -> None:
        if self._server is not None:
            self._server.pipe.close_stdin()
            self._server.pipe.kill()
            self._server = None

    # ── one call ──────────────────────────────────────────────────────────────

    async def _run(self, *, system: str, prompt: str, tools: list[dict],
                   call_tool: ToolCaller | None, model: str | None,
                   max_turns: int | None, on_status, effort: str | None) -> tuple[str, Usage]:
        srv = await self._get_server()

        dynamic = []
        for t in tools:
            fn = t.get("function", t)
            dynamic.append({
                "type": "function", "name": fn["name"],
                "description": fn.get("description") or "",
                "inputSchema": fn.get("parameters") or {"type": "object", "properties": {}},
            })
        params: dict = {
            "baseInstructions": system or "You are a helpful assistant.",
            "environments": [], "ephemeral": True,
            "approvalPolicy": "never",
            "sandbox": backend_config(self.name).get("sandbox", self._SANDBOX),
        }
        if dynamic:
            params["dynamicTools"] = dynamic
        chosen = self.pick_model(model)
        if chosen:
            params["model"] = chosen

        res = await srv.request("thread/start", params)
        thread_id = (res.get("thread") or {}).get("id")
        if not thread_id:
            raise BackendError("codex: thread/start returned no thread id")

        sink = LoopQueue()
        srv.subscribe(thread_id, sink)
        tasks: set[asyncio.Task] = set()
        usage = Usage()
        last_text = ""
        try:
            turn = {"threadId": thread_id, "input": [{"type": "text", "text": prompt}]}
            if effort:
                turn["effort"] = effort
            await srv.request("turn/start", turn)

            async def run_tool(rid, p: dict) -> None:
                name = p.get("tool") or ""
                args = p.get("arguments") or {}
                if isinstance(args, str):
                    try:
                        args = json.loads(args)
                    except ValueError:
                        args = {}
                if call_tool is None:
                    text, is_err = f"Tool '{name}' is not available.", True
                else:
                    try:
                        text, is_err = await call_tool(name, dict(args))
                    except Exception as exc:
                        text, is_err = json.dumps({"error": str(exc)}), True
                srv.respond(rid, {"contentItems": [{"type": "inputText", "text": text}],
                                  "success": not is_err})

            while True:
                try:
                    msg = await sink.get(timeout=_CALL_TIMEOUT)
                except asyncio.TimeoutError:
                    raise BackendError(f"codex: no output for {_CALL_TIMEOUT}s — gave up")
                if "__dead__" in msg:
                    raise BackendError(msg["__dead__"])

                method = msg.get("method")
                p = msg.get("params") or {}
                if method == "item/tool/call" and "id" in msg:
                    t = asyncio.create_task(run_tool(msg["id"], p))
                    tasks.add(t)
                    t.add_done_callback(tasks.discard)
                elif "id" in msg and method:
                    # Approvals / user-input requests: ANet's tools carry their own
                    # confirm gate, and Codex has no tools of its own here.
                    srv.pipe.send({"id": msg["id"], "error": {"code": -32601,
                                                              "message": "not supported by ANet"}})
                elif method == "item/completed":
                    item = p.get("item") or {}
                    if item.get("type") == "agentMessage":
                        last_text = item.get("text") or last_text
                elif method == "thread/tokenUsage/updated":
                    tot = (p.get("tokenUsage") or {}).get("total") or {}
                    usage = Usage(input=int(tot.get("inputTokens") or 0),
                                  output=int(tot.get("outputTokens") or 0),
                                  cache_read=int(tot.get("cachedInputTokens") or 0),
                                  cache_write=int(tot.get("cacheWriteInputTokens") or 0))
                elif method == "error":
                    err = p.get("error") or p
                    if not p.get("willRetry"):
                        raise BackendError(f"codex: {err.get('message', err) if isinstance(err, dict) else err}")
                elif method == "turn/completed":
                    t_ = p.get("turn") or {}
                    status = t_.get("status")
                    if status == "failed":
                        err = t_.get("error") or {}
                        raise BackendError(f"codex: turn failed: {err.get('message', err) if isinstance(err, dict) else err}")
                    if status == "interrupted" and not last_text:
                        return "[stopped]", usage
                    return last_text, usage
        finally:
            for t in tasks:
                t.cancel()
            srv.unsubscribe(thread_id)
            try:
                if srv.dead is None:
                    srv.fire("thread/unsubscribe", {"threadId": thread_id})
            except Exception:
                pass
