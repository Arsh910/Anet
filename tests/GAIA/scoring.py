"""Answer extraction, GAIA-style exact-match scoring, and leak detection.

The rules follow GAIA's public scorer: numbers compare as numbers ($ % , are
ignored), comma/semicolon lists compare element by element, and anything else
compares as lower-case text without whitespace or punctuation.
"""
from __future__ import annotations

import re
import string

_FINAL = re.compile(r"FINAL\s+ANSWER\s*\**\s*:\s*\**\s*(.*)", re.I)


def extract_answer(reply: str) -> tuple[str, bool]:
    """(answer, had_marker). Last 'FINAL ANSWER:' line, else the last line."""
    hits = _FINAL.findall(reply or "")
    if hits:
        text, marked = hits[-1], True
    else:
        lines = [l for l in (reply or "").splitlines() if l.strip()]
        text, marked = (lines[-1] if lines else ""), False
    text = re.sub(r"\[([^\]]*)\]\(https?://[^)]*\)", r"\1", text)     # markdown links
    return text.strip().strip("*`").strip(), marked


def _is_float(x: str) -> bool:
    try:
        float(x)
        return True
    except ValueError:
        return False


def _number(s: str) -> float:
    for ch in "$%,":
        s = s.replace(ch, "")
    try:
        return float(s)
    except ValueError:
        return float("inf")


def _text(s: str, strip_punct: bool = True) -> str:
    s = re.sub(r"\s", "", s).lower()
    return s.translate(str.maketrans("", "", string.punctuation)) if strip_punct else s


def is_correct(answer: str, truth: str) -> bool:
    answer, truth = str(answer), str(truth)
    if _is_float(truth):
        return _number(answer) == float(truth)
    if any(c in truth for c in ",;"):
        a, t = re.split(r"[,;]", answer), re.split(r"[,;]", truth)
        if len(a) != len(t):
            return False
        return all(_number(x) == float(y) if _is_float(y)
                   else _text(x, False) == _text(y, False) for x, y in zip(a, t))
    return _text(answer) == _text(truth)


_LEAK_URL = re.compile(r"gaia-benchmark|gaia[_-](?:validation|dataset|questions)"
                       r"|huggingface\.co/[^\s\"'\\]*gaia", re.I)


def _norm(s: str) -> str:
    # tool logs are often JSON: undo escapes before dropping punctuation
    s = re.sub(r"\\u[0-9a-fA-F]{4}|\\[nrt]", " ", s)
    return re.sub(r"[^a-z0-9]+", "", s.lower())


def leaked(question: str, tool_input: str, tool_result: str) -> str | None:
    """Why this tool result looks like a copy of the benchmark, or None.
    A search tool echoing the query back does not count."""
    m = _LEAK_URL.search(tool_result)
    if m and not _LEAK_URL.search(tool_input):
        return f"benchmark page: {m.group(0)[:80]}"
    q = _norm(question)
    if len(q) < 60:
        return None
    snippet = q[:100]
    if _norm(tool_result).count(snippet) > _norm(tool_input).count(snippet):
        return "a page contained the question text"
    return None
