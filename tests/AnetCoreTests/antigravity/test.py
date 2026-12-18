"""Antigravity backend: model mapping, the in-process MCP endpoint, registration.
No agy process is started — live checks are done with the bench."""
import asyncio
import json
import sys
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from anet.core import backends
from anet.core.backends.antigravity import (
    AntigravityBackend, _McpServer, _agent_file, resolve_model,
)
from anet.core.backends.base import LoopQueue

AVAIL = ["gemini-4-hydrogen-high", "gemini-4-hydrogen-xhigh",
         "gemini-4-hydrogen-medium", "gemini-4-hydrogen-low"]


def test_resolve_model():
    assert resolve_model("gemini-4-hydrogen-low", AVAIL) == "gemini-4-hydrogen-low"
    assert resolve_model("low", AVAIL) == "gemini-4-hydrogen-low"
    assert resolve_model("XHigh", AVAIL) == "gemini-4-hydrogen-xhigh"
    assert resolve_model("gemini-4-hydrogen", AVAIL) == "gemini-4-hydrogen-high"
    assert resolve_model("google/gemini-4-hydrogen-medium", AVAIL) == "gemini-4-hydrogen-medium"
    # an API-provider default this account can't serve → the CLI's own default
    assert resolve_model("gemini-2.5-pro", AVAIL) is None
    assert resolve_model(None, AVAIL) is None


def test_registered_and_accepts():
    assert backends.canonical("antigravity") == "antigravity"
    assert backends.canonical("agy") == "antigravity"
    assert "antigravity" in backends.names()
    b = AntigravityBackend()
    assert b.accepts_model("low") and b.accepts_model("gemini-4-hydrogen-high")
    assert not b.accepts_model("sonnet") and not b.accepts_model("gpt-5.4")
    assert b.pick_model("sonnet") is None


def test_agent_file_excludes_defaults():
    text = _agent_file("You are ANet.\n---\nmore")
    head, body = text.split("---\n", 2)[1], text.split("---\n", 2)[2]
    assert "excludeDefaultComponents: true" in head and "name: anet" in head
    assert body.startswith("You are ANet.")


def _post(url, token, body):
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json",
                                          **({"Authorization": f"Bearer {token}"} if token else {})})
    with urllib.request.urlopen(req, timeout=10) as r:
        raw = r.read()
        return r.status, (json.loads(raw) if raw else None)


def test_mcp_endpoint_routes_calls_to_the_loop():
    async def run():
        inbox = LoopQueue()
        tools = [{"name": "add", "description": "", "inputSchema": {"type": "object"}}]
        srv = _McpServer(tools, inbox)
        try:
            # wrong token is refused
            try:
                _post(srv.url, "nope", {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
                assert False, "expected 401"
            except urllib.error.HTTPError as e:
                assert e.code == 401
            st, res = await asyncio.to_thread(_post, srv.url, srv.token,
                                              {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
            assert res["result"]["tools"][0]["name"] == "add"
            st, _ = await asyncio.to_thread(_post, srv.url, srv.token,
                                            {"jsonrpc": "2.0", "method": "notifications/initialized"})
            assert st == 202
            # tools/call is handed to the loop; injected toolSummary is dropped
            call = asyncio.create_task(asyncio.to_thread(_post, srv.url, srv.token, {
                "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                "params": {"name": "add", "arguments": {"a": 1, "toolSummary": "x"}}}))
            kind, name, args, fut = await inbox.get(timeout=10)
            assert (kind, name, args) == ("tool", "add", {"a": 1})
            fut.set_result(("ok", False))
            _, res = await call
            assert res["result"] == {"content": [{"type": "text", "text": "ok"}], "isError": False}
            assert srv.spec()["headers"][0]["value"] == f"Bearer {srv.token}"
        finally:
            srv.close()
    asyncio.run(run())


def test_input_includes_cached_tokens():
    from anet.core.backends.antigravity import _usage
    raw = {"inputTokens": 11146, "outputTokens": 283, "cachedReadTokens": 2951,
           "cachedWriteTokens": 0, "thoughtTokens": 159, "totalTokens": 14380}
    u = _usage(raw)
    assert u.input + u.output == raw["totalTokens"] and u.cache_read == 2951
    assert _usage({}).input == 0


if __name__ == "__main__":
    for n, f in list(globals().items()):
        if n.startswith("test_"):
            f()
            print("ok", n)
