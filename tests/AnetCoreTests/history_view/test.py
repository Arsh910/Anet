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


def test_activity_follows_its_input():
    msgs = [{"role": "user", "content": MEM + "b"}, {"role": "assistant", "content": "B"},
            {"role": "user", "content": "c"}, {"role": "assistant", "content": "C"}]
    act = [{"steps": ["stopped turn"]}, {"steps": ["x", "y"]}, {}]
    turns = build_turns(msgs, ["a", "b", "c"], act)
    assert turns[0]["activity"] == {"steps": ["x", "y"]} and "activity" not in turns[1]


def test_store_activity_and_old_databases():
    import sqlite3
    async def run():
        db = Path(tempfile.mkdtemp()) / "c.db"
        con = sqlite3.connect(db)                  # a db from before `activity`
        con.execute("CREATE TABLE inputs (id INTEGER PRIMARY KEY AUTOINCREMENT, "
                    "thread TEXT NOT NULL, text TEXT NOT NULL)")
        con.execute("INSERT INTO inputs (thread, text) VALUES ('t', 'old')")
        con.commit(); con.close()
        for _ in range(2):                         # opening twice is safe
            async with ConversationStore(str(db)) as s:
                i = await s.record_input("t", "new")
                await s.record_activity(i, {"steps": ["é"]})
        async with ConversationStore(str(db)) as s:
            assert await s.load_inputs("t") == ["old", "new", "new"]
            assert await s.load_activity("t") == [{}, {"steps": ["é"]}, {"steps": ["é"]}]
            assert await s.load("t") == []         # never reaches the model
    asyncio.run(run())


def test_resumed_session_shows_changes_and_thinking():
    """A whole chat turn with a fake engine, then the history of that session."""
    import io
    from types import SimpleNamespace
    from anet.cli import app
    from anet.core.context import on_output, on_status
    from anet.core.file_changes import FileChange

    class Engine:
        async def run_turn(self, thread, store, text):
            on_status.get()("manager: routed")
            on_status.get()("using tool: edit_tool...")
            on_output.get()(FileChange("a.py", 'x = "one"\n', 'x = "two"\n'))
            await store.append(thread, "user", text)
            await store.append(thread, "assistant", "All done.")
            return SimpleNamespace(reply="All done.", step_results=[])

    async def typed(*a, **k):
        return "change [bold]x[/nope]"

    async def direct(engine, thread, store, text, cancel, live):
        return await engine.run_turn(thread, store, text), False

    async def no_check(*a): pass

    tmp = Path(tempfile.mkdtemp())
    swap = {"_read_input": typed, "_run_turn_with_esc": direct, "_context_check": no_check,
            "_MEMORY_DIR": tmp, "_save_last_session": lambda sid: None}
    old = {k: getattr(app, k) for k in swap}
    old_file = app.console.file

    async def run():
        async with ConversationStore(str(tmp / "c.db")) as s:
            cfg = {"configurable": {"thread_id": "t"}}
            await app._chat_turn(Engine(), s, cfg, [], {})
            live = app.console.file.getvalue()
            app.console.file = io.StringIO()
            await app._print_history(s, "t")
            return live, app.console.file.getvalue()
    try:
        for k, v in swap.items():
            setattr(app, k, v)
        app.console.file = io.StringIO()
        live, hist = asyncio.run(run())
    finally:
        for k, v in old.items():
            setattr(app, k, v)
        app.console.file = old_file
        app._reflow.items.clear()
    order = ["change [bold]x[/nope]", "Updated a.py  +1 -1", '1 - x = "one"', '1 + x = "two"',
             "Thinking", "manager: routed", "using tool: edit_tool", "All done."]
    at = [hist.index(t) for t in order]
    assert at == sorted(at), hist
    for text in order[1:]:
        assert text in live                        # same blocks as when it ran


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
