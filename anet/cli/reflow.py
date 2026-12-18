"""
reflow.py — re-lay out the conversation when the terminal width changes.

Rich hard-wraps everything it prints to the width at print time, and pads lines
with spaces to that width. When the window is later made narrower, the
terminal re-wraps those already-printed lines: every padded line spills onto a
second, empty-looking line, and full-width rules and borders break in two.
Nothing printed can be fixed in place.

So the transcript is recorded (the renderables, not their output) and, once the
width has settled after a resize, the screen and scrollback are cleared and the
transcript is printed again at the new width. That is what Claude Code does too.

Only persistent output is recorded: Live refresh frames and console.capture()
renders run inside the console's buffer context and are skipped.
"""
from __future__ import annotations

import asyncio
import contextlib
import sys
from typing import Callable

from rich.control import Control
from rich.text import Text

_CLEAR_ALL = "\x1b[H\x1b[2J\x1b[3J"   # home, clear screen, clear scrollback


class _NotesAbove:
    """Stands in for sys.stderr while a prompt or menu is on screen.

    Background work (saving a skill, the curator) reports on stderr whenever it
    finishes. Written straight to the terminal, that lands on the line being
    typed. Here each finished line is printed above the prompt instead, and the
    prompt repaints below it. Only stderr is replaced: replay() needs stdout."""

    def __init__(self, console, stream, loop) -> None:
        self._console = console
        self._stream = stream
        self._loop = loop
        self._partial = ""
        self._lines: list[str] = []

    def write(self, data: str) -> int:
        *done, self._partial = (self._partial + data).split("\n")
        done = [line for line in done if line.strip()]
        if done:
            self._lines.extend(done)
            # May be called from any thread; the terminal belongs to the loop's.
            with contextlib.suppress(RuntimeError):      # loop already closed
                self._loop.call_soon_threadsafe(self._show)
        return len(data)

    def flush(self) -> None:
        pass                                  # shown a whole line at a time

    def __getattr__(self, name):
        return getattr(self._stream, name)

    def _show(self) -> None:
        if self._lines:
            from prompt_toolkit.application import run_in_terminal
            run_in_terminal(self.drain)

    def drain(self) -> None:
        lines, self._lines = self._lines, []
        for line in lines:
            self._console.print(Text(f"  {line}", style="dim"))

    def close(self) -> None:
        """The prompt is gone: print whatever it didn't get to."""
        if self._partial.strip():
            self._lines.append(self._partial)
        self._partial = ""
        self.drain()


class Reflow:
    def __init__(self, console, max_items: int = 800) -> None:
        self.console = console
        self.items: list[tuple[tuple, dict]] = []
        self.max_items = max_items
        self.width = console.width
        self.pending = False
        self._replaying = False
        self._apps: list = []          # prompt_toolkit apps currently on screen
        self._orig_print = console.print
        console.print = self._print

    # ── recording ────────────────────────────────────────────────────────────
    def _print(self, *objects, **kwargs) -> None:
        self._orig_print(*objects, **kwargs)
        if self._replaying:
            return
        # Inside capture() or a Live refresh: not part of the transcript.
        if getattr(self.console, "_buffer_index", 0):
            return
        if any(isinstance(o, Control) for o in objects):
            return
        self.items.append((objects, kwargs))
        if len(self.items) > self.max_items:
            del self.items[: len(self.items) - self.max_items]

    def reset(self) -> None:
        """Forget the transcript (e.g. after /clear)."""
        self.items.clear()
        self.width = self.console.width

    # ── replay ───────────────────────────────────────────────────────────────
    def changed(self) -> bool:
        return self.pending or self.console.width != self.width

    def replay(self) -> None:
        self._replaying = True
        try:
            f = self.console.file
            f.write(_CLEAR_ALL)
            f.flush()
            for objects, kwargs in self.items:
                self._orig_print(*objects, **kwargs)
        finally:
            self._replaying = False
            self.width = self.console.width
            self.pending = False

    async def replay_if_changed(self) -> None:
        """Call before showing a prompt: catches resizes that happened mid-turn."""
        if self.changed() and self.items:
            self.replay()
        else:
            self.width = self.console.width
            self.pending = False

    # ── prompt / menu tracking ───────────────────────────────────────────────
    @contextlib.contextmanager
    def track(self, app):
        """Mark a prompt_toolkit app (chat prompt, menu) as owning the screen.
        prompt_toolkit's own "current app" is per-task, so the watcher can't
        see it — callers register here instead. Until it closes, stderr notes
        from background work are printed above it (see _NotesAbove)."""
        self._apps.append(app)
        stderr = sys.stderr
        notes = sys.stderr = _NotesAbove(self.console, stderr, asyncio.get_running_loop())
        try:
            yield
        finally:
            sys.stderr = stderr
            notes.close()
            with contextlib.suppress(ValueError):
                self._apps.remove(app)

    def active_app(self):
        for app in reversed(self._apps):
            if getattr(app, "is_running", False):
                return app
        return None

    def redraw_under(self, app) -> None:
        """Clear + replay, then have the app paint itself fresh below. Any
        half-erased frames the terminal left while the window was being dragged
        are wiped by the full clear."""
        self.replay()
        with contextlib.suppress(Exception):
            app.renderer.reset()
            app._request_absolute_cursor_position()
        with contextlib.suppress(Exception):
            app.invalidate()

    async def watch(self, is_idle: Callable[[], bool] | None = None, interval: float = 0.25,
                    settle: float = 0.35) -> None:
        """Poll the width (Windows has no SIGWINCH). When it settles at a new
        value: redraw now if a prompt or menu owns the screen, otherwise mark it
        pending so the next prompt redraws (never fight a running Live region)."""
        while True:
            await asyncio.sleep(interval)
            w = self.console.width
            if w == self.width:
                continue
            while True:                       # wait for the drag to finish
                await asyncio.sleep(settle)
                w2 = self.console.width
                if w2 == w:
                    break
                w = w2
            if w == self.width:
                continue
            app = self.active_app()
            if app is not None:
                self.redraw_under(app)
            elif is_idle is not None and is_idle():
                self.replay()
            else:
                self.pending = True
