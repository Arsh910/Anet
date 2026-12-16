"""Deferred tools: rarely-used schemas sit behind one `use_tool` proxy.

Checks the split, the schema round trip, and — the part that matters for
safety — that a call made through the proxy still goes through the confirm
gate on BOTH agent loops (Claude Code/Codex via cli_loop, API models via the
orchestrator's own loop).
"""
import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from anet.core import deferred_tools as d
from anet.core.context import on_confirm

import importlib.util as _ilu
_spec = _ilu.spec_from_file_location(
    "cli_backends_helpers", Path(__file__).resolve().parents[1] / "cli_backends" / "test.py")
cb = _ilu.module_from_spec(_spec)
_spec.loader.exec_module(cb)


def _schema(name, desc=None):
    return {"type": "function", "function": {
        "name": name, "description": desc or f"{name} does things. More detail here.",
        "parameters": {"type": "object", "properties": {"x": {"type": "string"}}}}}


def _tools(log):
    def mk(name):
        async def run(args):
            log.append((name, {k: v for k, v in args.items() if k != "_agent_name"}))
            return {"result": f"{name} ok"}
        return {"run": run, "schema": _schema(name)}
    return {n: mk(n) for n in ("file_tool", "shell_tool", "lsp_tool", "todo_tool", "checker")}


def test_split_keeps_core_and_defers_rest():
    core, rest = d.split(["file_tool", "lsp_tool", "shell_tool", "checker"])
    assert core == ["file_tool", "shell_tool"] and rest == ["lsp_tool", "checker"]
    # A single deferrable tool is not worth a proxy.
    assert d.split(["file_tool", "lsp_tool"]) == (["file_tool", "lsp_tool"], [])
    assert d.split(["a", "b", "c"], core=["a"]) == (["a"], ["b", "c"])


def test_proxy_lists_one_line_per_tool_and_describes_on_request():
    tm = d.with_proxy(_tools([]), ["lsp_tool", "checker"])
    desc = tm[d.PROXY]["schema"]["function"]["description"]
    assert "- lsp_tool: lsp_tool does things" in desc and "More detail" not in desc
    name, args, answered = d.unwrap(d.PROXY, {"name": "lsp_tool"}, tm)
    assert answered["parameters"]["properties"] == {"x": {"type": "string"}}
    name, args, answered = d.unwrap(d.PROXY, {"name": "lsp_tool", "arguments": {"x": "1"},
                                              "_agent_name": "a"}, tm)
    assert (name, answered) == ("lsp_tool", None) and args == {"x": "1", "_agent_name": "a"}
    # Core tools can't be reached through the proxy (they're already loaded).
    assert "error" in d.unwrap(d.PROXY, {"name": "file_tool", "arguments": {}}, tm)[2]
    # Non-proxy calls pass through.
    assert d.unwrap("file_tool", {"a": 1}, tm) == ("file_tool", {"a": 1}, None)


def test_cli_loop_runs_deferred_tool_and_gates_it():
    FakeBackend, _install, _set_config = cb.FakeBackend, cb._install, cb._set_config
    from anet.core import orchestrator
    _set_config({})
    orchestrator._CONFIRM_TOOLS["lsp_tool"] = None      # confirm every lsp call
    seen = []

    async def deny(tool, action, args):
        seen.append(tool)
        return False
    tok = on_confirm.set(deny)
    try:
        log = []
        tm = d.with_proxy(_tools(log), ["lsp_tool", "checker"])
        fake = FakeBackend(script=[(d.PROXY, {"name": "checker"}),
                                   (d.PROXY, {"name": "checker", "arguments": {"x": "1"}}),
                                   (d.PROXY, {"name": "lsp_tool", "arguments": {"x": "2"}})])
        _install(fake)
        agent = {"name": "anet", "provider": "codex", "model": "gpt-t", "system_prompt": "S",
                 "tools": ["file_tool", d.PROXY], "max_steps": 9}
        res = asyncio.run(orchestrator.run(agent, tm, "go", [], lambda s: None))
        assert fake.seen[0][2] == ["file_tool", d.PROXY]
        assert '"parameters"' in fake.results[0][0]
        assert log == [("checker", {"x": "1"})], "lsp_tool was declined, must not run"
        assert seen == ["lsp_tool"] and "declined" in fake.results[2][0]
        names = [m["tool_calls"][0]["function"]["name"] for m in res["trajectory"] if m.get("tool_calls")]
        assert names == [d.PROXY] * 3
    finally:
        on_confirm.reset(tok)
        orchestrator._CONFIRM_TOOLS.pop("lsp_tool", None)


def test_api_loop_unwraps_proxy_before_gate():
    from anet.core import agent_runner, orchestrator
    _set_config = cb._set_config
    _set_config({})
    orchestrator._CONFIRM_TOOLS["lsp_tool"] = None
    seen = []

    async def deny(tool, action, args):
        seen.append(tool)
        return False
    calls = [
        [(d.PROXY, {"name": "checker", "arguments": {"x": "1"}}),
         (d.PROXY, {"name": "lsp_tool", "arguments": {}}),
         (d.PROXY, {"name": "todo_tool"})],
        [],
    ]

    async def fake_run(agent, tool_map, messages):
        batch = calls.pop(0)
        tcs = [SimpleNamespace(id=f"c{i}", type="function",
                               function=SimpleNamespace(name=n, arguments=json.dumps(a)))
               for i, (n, a) in enumerate(batch)]
        return SimpleNamespace(content=None if tcs else "fin", tool_calls=tcs or None,
                               role="assistant",
                               model_dump=lambda **k: {"role": "assistant", "content": None,
                                   "tool_calls": [{"id": t.id, "type": "function",
                                       "function": {"name": t.function.name,
                                                    "arguments": t.function.arguments}} for t in tcs]})
    real = agent_runner.run
    agent_runner.run = fake_run
    tok = on_confirm.set(deny)
    try:
        log = []
        tm = d.with_proxy(_tools(log), ["lsp_tool", "checker", "todo_tool"])
        agent = {"name": "anet", "provider": "openai", "model": "m", "system_prompt": "S",
                 "tools": ["file_tool", d.PROXY], "max_steps": 5}
        res = asyncio.run(orchestrator.run(agent, tm, "go", [], lambda s: None))
        assert res["text"] == "fin"
        assert log == [("checker", {"x": "1"})]
        assert seen == ["lsp_tool"]
        tool_msgs = [m["content"] for m in res["trajectory"] if m.get("role") == "tool"]
        assert "checker ok" in tool_msgs[0] and "declined" in tool_msgs[1]
        assert '"parameters"' in tool_msgs[2]
    finally:
        agent_runner.run = real
        on_confirm.reset(tok)
        orchestrator._CONFIRM_TOOLS.pop("lsp_tool", None)


def test_front_door_defers_by_default_and_can_opt_out():
    from anet.core import anet_loop
    tools = _tools([])
    orig = anet_loop._loop_settings
    try:
        anet_loop._loop_settings = lambda: {"toolsets": [], "tools": list(tools)}
        a = anet_loop._build_agent(tools)
        assert sorted(a["tools"]) == sorted(["file_tool", "shell_tool", d.PROXY])
        assert a["tools"][-1] == d.PROXY
        assert sorted(a["deferred_tools"]) == ["checker", "lsp_tool", "todo_tool"]
        anet_loop._loop_settings = lambda: {"toolsets": [], "tools": list(tools), "defer_tools": False}
        a = anet_loop._build_agent(tools)
        assert sorted(a["tools"]) == sorted(tools) and a["deferred_tools"] == []
    finally:
        anet_loop._loop_settings = orig


if __name__ == "__main__":
    for k, v in list(globals().items()):
        if k.startswith("test_"):
            v(); print("ok", k)
