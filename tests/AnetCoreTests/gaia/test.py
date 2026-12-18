"""GAIA runner: scoring, leak detection, sampling, CLI log parsing. No model calls."""
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(_ROOT))
sys.path.insert(0, str(_ROOT / "tests" / "GAIA"))

import run_gaia as g
from scoring import extract_answer, is_correct, leaked

Q = "In the 1987 annual report of the fictional Harbor Trust, how many lighthouses were listed as repaired?"


def test_extract():
    assert extract_answer("x\nFINAL ANSWER: 42") == ("42", True)
    assert extract_answer("**FINAL ANSWER:** Paris\n") == ("Paris", True)
    assert extract_answer("FINAL ANSWER: 1\nwait\nFINAL ANSWER: 2") == ("2", True)
    assert extract_answer("FINAL ANSWER: [Rome](https://a.b/c)") == ("Rome", True)
    assert extract_answer("blah\nOslo") == ("Oslo", False)
    assert extract_answer("") == ("", False)


def test_scoring():
    for a, t in (("$1,000", "1000"), ("17.0", "17"), ("St. Petersburg", "st petersburg"),
                 ("a, b; 3", "a,b,3"), ("sea gull", "Seagull")):
        assert is_correct(a, t), (a, t)
    for a, t in (("about 17", "17"), ("", "17"), ("a, b", "a, b, c"), ("b, a", "a, b"), ("Paris", "Rome")):
        assert not is_correct(a, t), (a, t)


def test_leaks():
    assert leaked(Q, "", "see https://huggingface.co/datasets/x/gaia-mirror")
    assert leaked(Q, "harbor trust", f'{{"text": "Q1: {Q} A: 4"}}')
    assert not leaked(Q, f'{{"query": "{Q}"}}', f'results for "{Q}": none')     # echo only
    assert not leaked(Q, "", "The Gaia spacecraft maps stars. https://esa.int/gaia")


def test_pick():
    rows = [{"task_id": str(i), "level": 1 if i < 53 else 2 if i < 139 else 3} for i in range(165)]
    a = g.pick(rows, {1, 2}, 20, 1)
    assert a == g.pick(rows[::-1], {1, 2}, 20, 1) and len(a) == 20
    assert [sum(r["level"] == l for r in a) for l in (1, 2, 3)] == [8, 12, 0]


def test_media():
    assert g.is_media({"remote_file": "2023/validation/a.MP3"}) and g.is_media({"file": "x.mov"})
    assert not g.is_media({"remote_file": "a.xlsx"}) and not g.is_media({"file": None})


def test_parse():
    c = g.ClaudeSetup("m")
    out = c.parse([
        {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t", "name": "WebSearch", "input": {}}]}},
        {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t", "content": Q}]}},
        {"type": "result", "result": "FINAL ANSWER: 4", "num_turns": 2, "modelUsage": {
            "a": {"inputTokens": 1, "outputTokens": 2, "cacheReadInputTokens": 3, "cacheCreationInputTokens": 4},
            "b": {"inputTokens": 10, "outputTokens": 1}}}], Q)
    assert c.leak and out["tools"] == {"WebSearch": 1}
    assert c.usage["claude_code"] == {"input": 18, "output": 3, "cache_read": 3, "calls": 2}
    x = g.CodexSetup("m")
    out = x.parse([{"type": "item.completed", "item": {"type": "agent_message", "text": "FINAL ANSWER: 4"}},
                   {"type": "turn.completed", "usage": {"input_tokens": 9, "cached_input_tokens": 5, "output_tokens": 1}}], Q)
    assert out["reply"].endswith("4") and x.usage["codex"]["input"] == 9 and not x.leak
    try:
        x.parse([{"type": "turn.failed", "error": {"message": "limit"}}], Q)
        assert False
    except RuntimeError as e:
        assert "limit" in str(e)


if __name__ == "__main__":
    for n, f in list(globals().items()):
        if n.startswith("test_"):
            f()
            print("ok", n)
