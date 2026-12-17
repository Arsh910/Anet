"""Session-end memory pass: only new messages, small talk skipped, mark advanced
only after memory accepted them. Memory is faked — no model calls."""
import asyncio
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from anet.cli import profile_flush as pf
from anet.core import memory_store
from anet.core.store import ConversationStore


def test_small_talk():
    for t in ("hi", "Hi!", "hi there", "ok thanks", "thank you so much", "good night",
              "Thanks a lot!!", "ok", "", "bye"):
        assert pf._is_small_talk(t), t
    for t in ("hi, my name is Arsh", "I prefer tabs", "use pnpm in this repo",
              "what's the weather in Delhi", "fix the login bug"):
        assert not pf._is_small_talk(t), t


def test_pending_and_worth():
    msgs = [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "Hello!"},
            {"role": "user", "content": "I prefer short answers"}]
    assert pf.pending(msgs, 2) == msgs[2:]
    assert pf.pending(msgs, 99) == msgs          # history rewritten → start over
    assert not pf.worth_saving(msgs[:2])
    assert pf.worth_saving(msgs)
    assert not pf.worth_saving([])


def test_flush_sends_only_new_and_advances_mark():
    sent = []
    fail = {"on": False}

    def fake_add(messages, run_id=None):
        if fail["on"]:
            return {"skipped": "extraction failed: boom"}
        sent.append([m["content"] for m in messages])
        return {"results": [1]}

    orig = memory_store.add_conversation, memory_store.is_available
    memory_store.add_conversation = fake_add
    memory_store.is_available = lambda: True
    try:
        async def run():
            db = str(Path(tempfile.mkdtemp()) / "c.db")
            async with ConversationStore(db) as s:
                await s.append("t", "user", "hi")
                await s.append("t", "assistant", "Hello!")
            await pf.flush(db, "t", log=lambda m: None)          # small talk only
            assert sent == []
            async with ConversationStore(db) as s:
                assert await s.get_memory_mark("t") == 2
                await s.append("t", "user", "I work on ANet in Python")
                await s.append("t", "assistant", "Noted.")
            fail["on"] = True                                     # memory refuses
            await pf.flush(db, "t", log=lambda m: None)
            async with ConversationStore(db) as s:
                assert await s.get_memory_mark("t") == 2          # not advanced
            fail["on"] = False
            await pf.flush(db, "t", log=lambda m: None)
            assert sent == [["I work on ANet in Python", "Noted."]]
            await pf.flush(db, "t", log=lambda m: None)           # nothing new
            assert len(sent) == 1
            async with ConversationStore(db) as s:
                await s.replace_all("t", [{"role": "user", "content": "summary"}])
                assert await s.get_memory_mark("t") == 0          # reset on rewrite
        asyncio.run(run())
    finally:
        memory_store.add_conversation, memory_store.is_available = orig


if __name__ == "__main__":
    for n, f in list(globals().items()):
        if n.startswith("test_"):
            f()
            print("ok", n)
