"""
shim.py — an OpenAI-client lookalike over a CLI backend.

ANet's text-only model calls (decomposer, planner, synthesizer, compression,
skills, diet, RecMem consolidation) all go through
`client.chat.completions.create(...)`. Handing them this object instead of an
AsyncOpenAI client routes them to the subscription with no change at the call
sites. Only text completion is supported — tool-using agent loops take the
dedicated path in anet/core/cli_loop.py.
"""
from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace

from openai.types.chat import ChatCompletionMessage


def _response(text: str) -> SimpleNamespace:
    """Shaped like a ChatCompletion. Usage is recorded by the backend itself, so
    it is deliberately absent here — callers that also call tokens.record()
    would otherwise count the call twice."""
    msg = ChatCompletionMessage(role="assistant", content=text)
    return SimpleNamespace(
        choices=[SimpleNamespace(message=msg, finish_reason="stop", index=0)],
        usage=None, model="cli",
    )


class _Chunk(SimpleNamespace):
    pass


async def _one_chunk_stream(text: str):
    """stream=True callers iterate deltas; the CLI result arrives whole, so it
    is delivered as a single delta (the live preview fills in one step)."""
    yield _Chunk(choices=[SimpleNamespace(delta=SimpleNamespace(content=text), index=0)], usage=None)


class _Completions:
    def __init__(self, provider: str, sync: bool) -> None:
        self._provider = provider
        self._sync = sync

    async def _acreate(self, *, model=None, messages=None, max_tokens=None,
                       stream: bool = False, **_ignored):
        from anet.core import backends
        backend = backends.get(self._provider)
        text = await backend.complete(messages or [], model=model, max_tokens=max_tokens)
        if stream:
            return _one_chunk_stream(text)
        return _response(text)

    def create(self, **kwargs):
        if not self._sync:
            return self._acreate(**kwargs)
        # Synchronous caller (RecMem consolidation). Run on a private loop; the
        # backends' thread-based transport works from any loop. If this thread
        # already runs a loop, do it on a helper thread to avoid nesting.
        try:
            asyncio.get_running_loop()
            in_loop = True
        except RuntimeError:
            in_loop = False
        if not in_loop:
            return asyncio.run(self._acreate(**kwargs))
        box: dict = {}

        def worker():
            try:
                box["v"] = asyncio.run(self._acreate(**kwargs))
            except BaseException as exc:      # re-raised in the caller's thread
                box["e"] = exc
        t = threading.Thread(target=worker, daemon=True)
        t.start()
        t.join()
        if "e" in box:
            raise box["e"]
        return box["v"]


class CliChatClient:
    """Drop-in for AsyncOpenAI (sync=False) or OpenAI (sync=True), text only."""

    def __init__(self, provider: str, *, sync: bool = False) -> None:
        self.provider = provider
        self.chat = SimpleNamespace(completions=_Completions(provider, sync))
