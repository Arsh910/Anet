"""Unit tests for Phase 3: write-time offload of big tool results, the
cache-awareness predicate, and the gate it puts on prune/diet.

The property that matters: on a caching provider, no message is EVER modified
after it has been appended — that is what keeps the prompt prefix byte-identical
and every later step billed at cache price. Offline; ~/.anet is redirected to a
temp dir and the model layer is faked."""
import asyncio
import copy
import json
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

import anet.core.config_loader as cl
import anet.core.paths as paths
from anet.core import agent_runner, orchestrator
from anet.core.orchestrator import _offload_result, sweep_offload_dir


def _tmp_home():
    return Path(tempfile.mkdtemp())


class _redirect_home:
    """Point paths.home() at a throwaway dir for the duration of a test."""
    def __init__(self):
        self.home = _tmp_home()

    def __enter__(self):
        self._saved = paths.home
        paths.home = lambda: self.home
        return self.home

    def __exit__(self, *exc):
        paths.home = self._saved


# ── 1. _offload_result ────────────────────────────────────────────────────────

def test_offload_writes_the_file_and_returns_a_pointer():
    big = json.dumps({"result": "y" * 50_000})
    with _redirect_home() as home:
        out = _offload_result("shell_tool", big)
        payload = json.loads(out)

        assert payload["offloaded"] is True
        assert payload["chars_total"] == len(big)
        assert payload["head"] == big[:orchestrator._OFFLOAD_HEAD_CHARS]
        f = Path(payload["full_output_file"])
        assert f.exists() and f.read_text(encoding="utf-8") == big
        assert f.parent.parent == home / "tool_offload"
        assert len(out) < 2000            # the message itself stays small


def test_offload_returns_the_original_when_the_write_fails():
    big = "z" * 20_000
    saved = paths.home
    paths.home = lambda: (_ for _ in ()).throw(RuntimeError("no home"))
    try:
        assert _offload_result("shell_tool", big) == big   # inline beats lost
    finally:
        paths.home = saved


def test_sweep_deletes_only_stale_date_dirs():
    with _redirect_home() as home:
        root = home / "tool_offload"
        old = root / (datetime.now() - timedelta(days=30)).strftime("%Y-%m-%d")
        new = root / datetime.now().strftime("%Y-%m-%d")
        for d in (old, new):
            d.mkdir(parents=True)
            (d / "shell_tool-abc.txt").write_text("data", encoding="utf-8")

        sweep_offload_dir(keep_days=14)
        assert not old.exists() and new.exists()


def test_sweep_is_silent_when_nothing_was_ever_offloaded():
    with _redirect_home():
        sweep_offload_dir()   # must not raise


# ── 2. caching_likely ─────────────────────────────────────────────────────────

def _likely(provider, model, cfg=None):
    saved = cl.load
    cl.load = lambda: (cfg or {})
    try:
        return agent_runner.caching_likely({"provider": provider, "model": model})
    finally:
        cl.load = saved


def test_caching_likely_table():
    assert _likely("anthropic", "claude-sonnet-4.6") is True
    assert _likely("openai", "gpt-5") is True
    assert _likely("google", "gemini-2.5-flash") is True
    assert _likely("openrouter", "anthropic/claude-sonnet-4.6") is True
    assert _likely("openrouter", "google/gemini-2.5-flash") is True
    assert _likely("openrouter", "meta-llama/llama-3.3-70b") is False


def test_custom_provider_is_never_assumed_to_cache():
    cfg = {"providers": {"ollama": {"base_url": "http://localhost:11434/v1"}}}
    assert _likely("ollama", "qwen2.5-coder") is False
    assert _likely("ollama", "qwen2.5-coder", cfg) is False
    # A config entry that shadows a built-in name wins — it's a local endpoint.
    assert _likely("openai", "gpt-5",
                   {"providers": {"openai": {"base_url": "http://localhost:8000/v1"}}}) is False


def test_learned_cache_rejection_wins():
    key = "openrouter:anthropic/claude-sonnet-4.6"
    agent_runner._CACHE_UNSUPPORTED.add(key)
    try:
        assert _likely("openrouter", "anthropic/claude-sonnet-4.6") is False
    finally:
        agent_runner._CACHE_UNSUPPORTED.discard(key)


# ── 3. End-to-end through run() ───────────────────────────────────────────────

class _Fn:
    def __init__(self, name, arguments):
        self.name, self.arguments, self.model_extra = name, arguments, None


class _Call:
    def __init__(self, cid, name, arguments=None):
        # Distinct read-only args per call: identical write args would trip the
        # cycle detector and end the loop early, which is not what's under test.
        arguments = arguments or json.dumps(
            {"action": "read_file", "path": f"{cid}.txt"})
        self.id, self.type, self.function = cid, "function", _Fn(name, arguments)
        self.model_extra = None


class _Msg:
    def __init__(self, content, tool_calls=None):
        self.content, self.tool_calls, self.model_extra = content, tool_calls, None


def _big_tool(payload_chars=50_000):
    async def run(args):
        return {"result": "D" * payload_chars}
    return {"file_tool": {"run": run, "schema": {}}}


def _drive(agent_over, responses, tool_map, cfg=None, snapshots=None):
    """Run orchestrator.run with a scripted model, snapshotting `messages`
    after every model call so mid-loop mutation is detectable."""
    agent = {"name": "t", "system_prompt": "SYS", "max_steps": 10, **agent_over}
    queue = list(responses)

    async def fake_run(_a, _t, messages):
        if snapshots is not None:
            snapshots.append(copy.deepcopy(messages))
        return queue.pop(0)

    saved_run, saved_load = agent_runner.run, cl.load
    agent_runner.run = fake_run
    cl.load = lambda: (cfg or {})
    try:
        return asyncio.run(orchestrator.run(agent, tool_map, "go", [], lambda _s: None))
    finally:
        agent_runner.run, cl.load = saved_run, saved_load


def test_big_result_is_offloaded_and_nothing_is_rewritten_on_a_caching_provider():
    # Six tool steps: more than _PRUNE_PROTECT_TAIL, so the old prune WOULD have
    # fired here. On anthropic it must not.
    steps = 6
    responses = [_Msg("", [_Call(f"c{i}", "file_tool")]) for i in range(steps)]
    responses.append(_Msg("done"))
    snapshots: list[list[dict]] = []

    with _redirect_home():
        result = _drive({"provider": "anthropic", "model": "claude-sonnet-4.6"},
                        responses, _big_tool(), snapshots=snapshots)

    tool_msgs = [m for m in result["trajectory"] if m.get("role") == "tool"]
    assert len(tool_msgs) == steps
    for m in tool_msgs:
        assert len(m["content"]) < 2048
        payload = json.loads(m["content"])
        assert payload["offloaded"] is True
        assert Path(payload["full_output_file"]).read_text(encoding="utf-8").count("D") == 50_000

    # Append-only: every snapshot is a strict prefix-preserving extension of the
    # one before it. A single changed byte anywhere earlier fails here.
    for before, after in zip(snapshots, snapshots[1:]):
        assert after[:len(before)] == before, "a already-sent message was rewritten"


def test_uncached_provider_still_prunes():
    steps = 8
    responses = [_Msg("", [_Call(f"c{i}", "file_tool")]) for i in range(steps)]
    responses.append(_Msg("done"))
    cfg = {"providers": {"ollama": {"base_url": "http://localhost:11434/v1"}},
           "context": {"offload_min_chars": 0}}   # offload off → prune has work

    with _redirect_home():
        result = _drive({"provider": "ollama", "model": "qwen2.5-coder"},
                        responses, _big_tool(5000), cfg=cfg)

    contents = [m["content"] for m in result["trajectory"] if m.get("role") == "tool"]
    assert orchestrator._PRUNE_PLACEHOLDER in contents      # legacy path preserved
    assert contents[-1] != orchestrator._PRUNE_PLACEHOLDER  # tail still intact


def test_reduce_never_disables_prune_even_without_caching():
    steps = 8
    responses = [_Msg("", [_Call(f"c{i}", "file_tool")]) for i in range(steps)]
    responses.append(_Msg("done"))
    cfg = {"providers": {"ollama": {"base_url": "http://localhost:11434/v1"}},
           "context": {"offload_min_chars": 0, "reduce": "never"}}

    with _redirect_home():
        result = _drive({"provider": "ollama", "model": "qwen2.5-coder"},
                        responses, _big_tool(5000), cfg=cfg)

    contents = [m["content"] for m in result["trajectory"] if m.get("role") == "tool"]
    assert orchestrator._PRUNE_PLACEHOLDER not in contents


def test_errors_are_never_offloaded():
    async def failing(args):
        return {"error": "E" * 50_000}

    with _redirect_home():
        result = _drive({"provider": "anthropic", "model": "claude-sonnet-4.6"},
                        [_Msg("", [_Call("c1", "file_tool")]), _Msg("done")],
                        {"file_tool": {"run": failing, "schema": {}}})

    tool_msg = next(m for m in result["trajectory"] if m.get("role") == "tool")
    assert json.loads(tool_msg["content"])["error"].count("E") == 50_000


def test_excluded_tools_stay_inline():
    async def chatty(args):
        return {"result": "Q" * 50_000}

    with _redirect_home():
        result = _drive({"provider": "anthropic", "model": "claude-sonnet-4.6"},
                        [_Msg("", [_Call("c1", "ask_user")]), _Msg("done")],
                        {"ask_user": {"run": chatty, "schema": {}}})

    tool_msg = next(m for m in result["trajectory"] if m.get("role") == "tool")
    assert "offloaded" not in tool_msg["content"]


def test_offload_min_chars_zero_disables_offloading():
    with _redirect_home():
        result = _drive({"provider": "anthropic", "model": "claude-sonnet-4.6"},
                        [_Msg("", [_Call("c1", "file_tool")]), _Msg("done")],
                        _big_tool(), cfg={"context": {"offload_min_chars": 0}})

    tool_msg = next(m for m in result["trajectory"] if m.get("role") == "tool")
    assert json.loads(tool_msg["content"])["result"].count("D") == 50_000


def test_small_results_are_left_alone():
    async def small(args):
        return {"result": "tiny"}

    with _redirect_home():
        result = _drive({"provider": "anthropic", "model": "claude-sonnet-4.6"},
                        [_Msg("", [_Call("c1", "file_tool")]), _Msg("done")],
                        {"file_tool": {"run": small, "schema": {}}})

    tool_msg = next(m for m in result["trajectory"] if m.get("role") == "tool")
    assert json.loads(tool_msg["content"]) == {"result": "tiny"}


if __name__ == "__main__":
    for n, f in list(globals().items()):
        if n.startswith("test_") and callable(f):
            f(); print(f"  ok  {n}")
    print("PASS: offload")
