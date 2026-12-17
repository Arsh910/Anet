"""
base.py — shared pieces for CLI model backends.

Transport is thread-based on purpose: a reader thread per process pushes parsed
JSON lines to whichever asyncio loop is waiting for them. Async subprocess
streams are bound to the loop that created them, and ANet calls models from
more than one loop (the main CLI loop, plus RecMem's synchronous consolidation
which runs its own). A thread-backed pipe works from all of them.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Awaitable, Callable


class BackendError(RuntimeError):
    """A CLI backend failed (not installed, not logged in, or the turn errored)."""


@dataclass
class Usage:
    """Token usage in OpenAI semantics: `input` INCLUDES cached tokens."""
    input: int = 0
    output: int = 0
    cache_read: int = 0
    cache_write: int = 0

    def add(self, other: "Usage") -> None:
        self.input += other.input
        self.output += other.output
        self.cache_read += other.cache_read
        self.cache_write += other.cache_write


# call_tool(name, arguments) -> (result_text, is_error)
ToolCaller = Callable[[str, dict], Awaitable[tuple[str, bool]]]


def record_usage(usage: Usage, stage: str | None) -> None:
    """Feed a backend call's usage into ANet's per-turn token accounting."""
    try:
        from types import SimpleNamespace
        from anet.core import tokens as _tok
        _tok.record(SimpleNamespace(usage=SimpleNamespace(
            prompt_tokens=usage.input,
            completion_tokens=usage.output,
            cache_read_input_tokens=usage.cache_read,
            cache_creation_input_tokens=usage.cache_write,
        )), stage=stage)
    except Exception:
        pass


# ── Config ────────────────────────────────────────────────────────────────────

def backend_config(name: str) -> dict:
    """`backends.<name>` from anet.config.yaml (all keys optional)."""
    try:
        from anet.core.config_loader import load
        cfg = ((load() or {}).get("backends") or {}).get(name) or {}
        return cfg if isinstance(cfg, dict) else {}
    except Exception:
        return {}


# ── Executable resolution ─────────────────────────────────────────────────────

_INSTALL_HINTS = {
    "claude": "install with `npm install -g @anthropic-ai/claude-code`, then run `claude` and /login",
    "codex":  "install with `npm install -g @openai/codex`, then run `codex login`",
    "agy":    "install the Antigravity CLI (https://antigravity.google/docs/cli), then run `agy` and sign in with Google",
}


def resolve_command(name: str, override: str | None = None) -> list[str]:
    """argv prefix that runs a CLI, avoiding Windows .cmd shims where possible.

    npm installs `claude`/`codex` as .cmd shims; running a .cmd mangles argument
    quoting (empty strings, JSON) through cmd.exe. The shim names the real
    target, so run that directly: a native .exe, or `node <script>.js`.
    """
    path = override or shutil.which(name)
    if not path:
        hint = _INSTALL_HINTS.get(name, f"install it, then run `{name}` and log in")
        raise BackendError(
            f"'{name}' is not installed or not on PATH — {hint}. "
            f"(Or point backends.<name>.command at it.)"
        )
    if sys.platform == "win32" and path.lower().endswith((".cmd", ".bat")):
        try:
            text = Path(path).read_text(encoding="utf-8", errors="ignore")
            base = Path(path).parent
            exe = re.search(r'"%dp0%\\([^"]+?\.exe)"', text, re.IGNORECASE)
            if exe and (base / exe.group(1)).exists():
                return [str(base / exe.group(1))]
            js = re.search(r'"%dp0%\\([^"]+?\.(?:c|m)?js)"', text, re.IGNORECASE)
            node = shutil.which("node")
            if js and node and (base / js.group(1)).exists():
                return [node, str(base / js.group(1))]
        except Exception:
            pass
    return [path]


def sandbox_cwd() -> str:
    """An empty working directory for CLI processes, so no project file
    (CLAUDE.md, AGENTS.md) gets pulled into the model's context."""
    d = Path(tempfile.gettempdir()) / "anet-cli-sandbox"
    d.mkdir(parents=True, exist_ok=True)
    return str(d)


# ── Process pipe ──────────────────────────────────────────────────────────────

class JsonLinePipe:
    """A subprocess speaking newline-delimited JSON, read on a background thread.

    `on_message` runs on the reader thread for every parsed line; `on_exit` once
    when stdout closes. Writes are serialised by a lock and safe from any thread.
    """

    def __init__(self, argv: list[str], *, cwd: str | None = None,
                 env: dict | None = None,
                 on_message: Callable[[dict], None],
                 on_exit: Callable[[int | None, str], None] | None = None) -> None:
        self._on_message = on_message
        self._on_exit = on_exit
        self._write_lock = threading.Lock()
        self._stderr_tail: list[str] = []
        creationflags = 0
        if sys.platform == "win32":
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            self.proc = subprocess.Popen(
                argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                cwd=cwd, env=env, text=True, encoding="utf-8", errors="replace", bufsize=1,
                creationflags=creationflags,
            )
        except OSError as exc:
            raise BackendError(f"could not start {argv[0]}: {exc}") from exc
        threading.Thread(target=self._read_stdout, daemon=True).start()
        threading.Thread(target=self._read_stderr, daemon=True).start()

    def _read_stdout(self) -> None:
        assert self.proc.stdout is not None
        for line in self.proc.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            try:
                self._on_message(msg)
            except Exception as exc:   # a handler bug must not kill the reader
                print(f"[backends] handler error: {exc}", file=sys.stderr)
        code = self.proc.wait()
        if self._on_exit:
            self._on_exit(code, "".join(self._stderr_tail)[-2000:])

    def _read_stderr(self) -> None:
        assert self.proc.stderr is not None
        for line in self.proc.stderr:
            self._stderr_tail.append(line)
            if len(self._stderr_tail) > 50:
                self._stderr_tail.pop(0)

    def send(self, obj: dict) -> None:
        data = json.dumps(obj, ensure_ascii=False) + "\n"
        with self._write_lock:
            if self.proc.stdin is None or self.proc.stdin.closed:
                raise BackendError("backend process stdin is closed")
            self.proc.stdin.write(data)
            self.proc.stdin.flush()

    def close_stdin(self) -> None:
        with self._write_lock:
            try:
                if self.proc.stdin and not self.proc.stdin.closed:
                    self.proc.stdin.close()
            except Exception:
                pass

    def alive(self) -> bool:
        return self.proc.poll() is None

    def kill(self) -> None:
        try:
            if self.proc.poll() is None:
                self.proc.kill()
        except Exception:
            pass


class LoopQueue:
    """An asyncio.Queue fed from another thread, bound to the creating loop."""

    def __init__(self) -> None:
        self.loop = asyncio.get_running_loop()
        self.q: asyncio.Queue = asyncio.Queue()

    def put_threadsafe(self, item) -> None:
        try:
            self.loop.call_soon_threadsafe(self.q.put_nowait, item)
        except RuntimeError:
            pass   # loop already closed

    async def get(self, timeout: float | None = None):
        if timeout is None:
            return await self.q.get()
        return await asyncio.wait_for(self.q.get(), timeout)


# ── Backend interface ─────────────────────────────────────────────────────────

class CliBackend:
    """A model backend borrowed from an installed, logged-in CLI."""

    name: str = "cli"
    default_cheap_model: str | None = None

    # ── model naming ──
    def accepts_model(self, model: str | None) -> bool:
        return False

    def pick_model(self, model: str | None) -> str | None:
        """The model to request, or None for the CLI's own default. ANet fills
        missing models with an API-provider default (gemini-...), which these
        CLIs cannot serve — drop anything that isn't theirs."""
        if model and self.accepts_model(model):
            return model
        return None

    def cheap_model(self) -> str | None:
        cfg = backend_config(self.name)
        return cfg.get("cheap_model", self.default_cheap_model)

    # ── calls ──
    async def complete(self, messages: list[dict], *, model: str | None = None,
                       max_tokens: int | None = None, stage: str | None = None,
                       effort: str | None = None) -> str:
        from anet.core.backends.render import build_prompt
        system, prompt = build_prompt(messages)
        text, usage = await self._run(system=system, prompt=prompt, tools=[],
                                      call_tool=None, model=model, max_turns=None,
                                      on_status=None, effort=effort)
        record_usage(usage, stage)
        return text

    async def run_agent(self, *, system: str, prompt: str, tools: list[dict],
                        call_tool: ToolCaller, model: str | None,
                        max_turns: int | None, on_status: Callable[[str], None] | None,
                        stage: str | None) -> str:
        text, usage = await self._run(system=system, prompt=prompt, tools=tools,
                                      call_tool=call_tool, model=model, max_turns=max_turns,
                                      on_status=on_status, effort=None)
        record_usage(usage, stage)
        return text

    async def _run(self, *, system: str, prompt: str, tools: list[dict],
                   call_tool: ToolCaller | None, model: str | None,
                   max_turns: int | None, on_status,
                   effort: str | None) -> tuple[str, Usage]:
        raise NotImplementedError

    def status(self) -> tuple[bool, str]:
        """(ready, detail) — installed and logged in. Spawns the CLI briefly."""
        raise NotImplementedError

    def close(self) -> None:
        pass


def child_env(drop: tuple[str, ...] = ()) -> dict:
    env = dict(os.environ)
    for k in drop:
        env.pop(k, None)
    return env
