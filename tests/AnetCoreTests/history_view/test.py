"""Resumed-session history: stored messages are rebuilt into readable turns."""
import asyncio
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from anet.cli.history_view import build_turns, strip_context
from anet.core.store import ConversationStore

MEM = ("RELEVANT MEMORY (apply where it makes sense; ignore if not relevant):\n"
       "  • user likes short answers\n  • project is ANet\n\n")
NUDGE = ("[MEMORY CHECK — system instruction, not from user]\nreview turns\n"
         "[END MEMORY CHECK]\n\n")


def test_turn_grouping_with_tools():
    msgs = [
        {"role": "user", "content": MEM + "list the files"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "1"}]},
        {"role": "tool", "tool_call_id": "1", "content": "a.py b.py"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "2"}]},
        {"role": "tool", "tool_call_id": "2", "content": "ok"},
        {"role": "user", "content": "[progress checkpoint — not a new instruction]\n..."},
        {"role": "assistant", "content": "There are two files."},
        {"role": "user", "content": "thanks"},
        {"role": "assistant", "content": "You're welcome."},
    ]
    turns = build_turns(msgs, ["list the files", "thanks"])
    assert turns == [
        {"user": "list the files", "tools": 2, "answer": "There are two files."},
        {"user": "thanks", "tools": 0, "answer": "You're welcome."},
    ]


def test_recorded_input_wins_over_heuristic():
    # A multi-paragraph message after a skills block: only the recorded input
    # recovers it exactly.
    typed = "first paragraph\n\nsecond paragraph"
    content = "## Relevant Skills from Past Experience\n\nskill text\n\n" + typed
    assert build_turns([{"role": "user", "content": content}], [typed])[0]["user"] == typed


def test_legacy_rows_are_stripped():
    assert strip_context(MEM + "hi") == "hi"
    assert strip_context(MEM + NUDGE + "do it") == "do it"
    assert strip_context("plain") == "plain"
    assert strip_context("## Relevant Skills from Past Experience\n\nx\n\nhello") == "hello"


def test_unmatched_inputs_are_skipped():
    # An input whose turn was never saved (stopped early) must not shift the rest.
    msgs = [{"role": "user", "content": "b"}, {"role": "assistant", "content": "B"}]
    assert build_turns(msgs, ["a", "b"])[0]["user"] == "b"


def test_stopped_turn_has_no_answer():
    turns = build_turns([{"role": "user", "content": "go"}], ["go"])
    assert turns == [{"user": "go", "tools": 0, "answer": ""}]


def test_store_records_inputs():
    async def run():
        db = Path(tempfile.mkdtemp()) / "c.db"
        async with ConversationStore(str(db)) as s:
            await s.record_input("t", "hello")
            await s.record_input("u", "other thread")
            await s.append("t", "user", MEM + "hello")
            assert await s.load_inputs("t") == ["hello"]
            # display text never leaks into what is replayed to the model
            assert await s.load("t") == [{"role": "user", "content": MEM + "hello"}]
    asyncio.run(run())


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
