"""Offline tests for the subscription backends (anet/core/backends, cli_loop).

A fake CliBackend stands in for Claude Code / Codex: it "calls" ANet's tools
through the same callback the real backends use, so everything ANet owns —
routing from orchestrator.run, the confirm gate, unknown-tool handling, the
step cap, trajectory shape, stage routing, the paid-API guard — is exercised
without spawning a CLI or spending tokens.
"""
import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from anet.core import backends, config_loader
from anet.core.backends.base import CliBackend, Usage


class FakeBackend(CliBackend):
    """Runs a scripted list of tool calls, then answers with what it saw."""
    name = "codex"

    def __init__(self, script=None, answer="done"):
        self.script = script or []
        self.answer = answer
        self.seen = []          # (system, prompt, tool names)
        self.results = []

    def accepts_model(self, model):
        return bool(model) and model.startswith("gpt")

    async def _run(self, *, system, prompt, tools, call_tool, model, max_turns,
                   on_status, effort):
        self.seen.append((system, prompt, [t["function"]["name"] for t in tools], effort))
        for name, args in self.script:
            self.results.append(await call_tool(name, args))
        return self.answer, Usage(input=10, output=2)


def _install(fake):
    backends._instances["codex"] = fake


def _set_config(cfg):
    config_loader._cache = cfg if hasattr(config_loader, "_cache") else None
    config_loader.load = lambda: cfg


def _tools(log):
    async def echo(args):
        log.append(("echo", args.get("text")))
        return {"result": f"echo:{args.get('text')}"}

    async def shell(args):
        log.append(("shell", args.get("command")))
        return {"result": "ran"}

    def schema(name):
        return {"type": "function", "function": {"name": name, "description": name,
                "parameters": {"type": "object", "properties": {}}}}
    return {"echo_tool": {"run": echo, "schema": schema("echo_tool")},
            "shell_tool": {"run": shell, "schema": schema("shell_tool")}}


def _agent(**kw):
    a = {"name": "tester", "provider": "codex", "model": "gpt-test",
         "system_prompt": "SYS", "tools": ["echo_tool", "shell_tool"], "max_steps": 5}
    a.update(kw)
    return a


def test_orchestrator_routes_cli_agent_and_runs_tools():
    _set_config({})
    log = []
    fake = FakeBackend(script=[("echo_tool", {"text": "hi"})], answer="final")
    _install(fake)
    from anet.core import orchestrator
    res = asyncio.run(orchestrator.run(_agent(), _tools(log), "do it", [], lambda s: None))
    assert res["text"] == "final"
    assert log == [("echo", "hi")]
    system, prompt, tool_names, _ = fake.seen[0]
    assert "SYS" in system and prompt.endswith("do it")
    assert tool_names == ["echo_tool", "shell_tool"]
    traj = res["trajectory"]
    assert traj[0]["role"] == "user"
    assert traj[1]["tool_calls"][0]["function"]["name"] == "echo_tool"
    assert "_agent_name" not in traj[1]["tool_calls"][0]["function"]["arguments"]
    assert traj[2]["role"] == "tool" and "echo:hi" in traj[2]["content"]
    assert traj[-1] == {"role": "assistant", "content": "final"}


def test_confirm_gate_applies_to_cli_tool_calls():
    _set_config({})
    from anet.core.context import on_confirm
    async def deny(tool, action, args):
        return False
    tok = on_confirm.set(deny)
    try:
        log = []
        fake = FakeBackend(script=[("shell_tool", {"command": "rm -rf /"})])
        _install(fake)
        from anet.core import orchestrator
        asyncio.run(orchestrator.run(_agent(), _tools(log), "x", [], lambda s: None))
        assert log == [], "declined shell command must not run"
        text, is_err = fake.results[0]
        assert is_err and "declined" in text
    finally:
        on_confirm.reset(tok)


def test_unknown_tool_and_step_cap():
    _set_config({})
    log = []
    script = [("nope_tool", {})] + [("echo_tool", {"text": str(i)}) for i in range(6)]
    fake = FakeBackend(script=script)
    _install(fake)
    from anet.core import orchestrator
    asyncio.run(orchestrator.run(_agent(max_steps=3), _tools(log), "x", [], lambda s: None))
    assert fake.results[0][1] and "not available" in fake.results[0][0]
    assert len(log) == 2                      # steps 2-3 ran, the rest hit the cap
    assert all("Step limit" in r[0] for r in fake.results[3:])


def test_history_rendered_into_prompt():
    _set_config({})
    fake = FakeBackend()
    _install(fake)
    from anet.core import orchestrator
    hist = [{"role": "user", "content": "earlier"}, {"role": "assistant", "content": "reply"}]
    asyncio.run(orchestrator.run(_agent(tools=[]), {}, "now", hist, lambda s: None))
    prompt = fake.seen[0][1]
    assert "<conversation_so_far>" in prompt and "earlier" in prompt and prompt.endswith("now")


def test_stage_call_uses_subscription_cheap_tier():
    _set_config({"manager": {"provider": "codex", "model": "gpt-big"}})
    fake = FakeBackend(answer='{"ok": true}')
    _install(fake)
    from anet.core.AdaptOrch import stage_models
    model, provider = stage_models.stage_model("decomposer")
    assert provider == "codex"
    out = asyncio.run(stage_models.stage_call("decomposer", [{"role": "user", "content": "q"}]))
    assert out == '{"ok": true}'
    assert fake.seen[-1][3] == "low"          # cheap stage → low effort on codex
    # synthesizer is not a cheap stage → manager model, no effort override
    assert stage_models.stage_model("synthesizer") == ("gpt-big", "codex")


def test_shim_client_for_text_calls():
    _set_config({})
    fake = FakeBackend(answer="summary")
    _install(fake)
    from anet.core.agent_runner import _build_openai_client
    client = _build_openai_client("codex")
    resp = asyncio.run(client.chat.completions.create(model="gpt-x", messages=[
        {"role": "system", "content": "s"}, {"role": "user", "content": "u"}]))
    assert resp.choices[0].message.content == "summary"

    from anet.core.backends.shim import CliChatClient
    sync = CliChatClient("codex", sync=True)
    assert sync.chat.completions.create(model=None, messages=[{"role": "user", "content": "u"}]).choices[0].message.content == "summary"


def test_paid_api_guard():
    _set_config({"allow_paid_api_fallback": False})
    from anet.core import agent_runner
    try:
        agent_runner._build_openai_client("openrouter")
    except RuntimeError as exc:
        assert "allow_paid_api_fallback" in str(exc)
    else:
        raise AssertionError("paid provider should be blocked")
    # subscription backends are never blocked
    agent_runner._build_openai_client("codex")
    _set_config({})
    agent_runner._build_openai_client("openrouter")     # allowed by default


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print(f"ok  {name}")
    print("\nall cli-backend tests passed")
