"""Unit tests for anet.core.store.ConversationStore — full-message round-tripping
(the `meta` column), the visible-only view, and the migration path for a DB
created before `meta` existed. Real SQLite, temp files, no network."""
import asyncio
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

import aiosqlite

from anet.core.store import ConversationStore


def _tmp_db() -> str:
    return str(Path(tempfile.mkdtemp()) / "conversations.db")


def _run(coro):
    return asyncio.run(coro)


# A realistic one-turn trajectory: task → tool call → result → answer.
TRAJECTORY = [
    {"role": "user", "content": "read main.py"},
    {
        "role": "assistant",
        "content": "",
        "tool_calls": [{
            "id": "call_1",
            "type": "function",
            "function": {"name": "file_tool",
                         "arguments": '{"action": "read_file", "path": "main.py"}',
                         "thought_signature": "sig-abc"},
        }],
    },
    {"role": "tool", "tool_call_id": "call_1", "content": '{"result": "import os\\n"}'},
    {"role": "assistant", "content": "It imports os."},
]


# ── 1. Round-trip ─────────────────────────────────────────────────────────────

def test_append_message_load_round_trips_trajectory_byte_for_byte():
    async def go():
        async with ConversationStore(_tmp_db()) as store:
            for m in TRAJECTORY:
                await store.append_message("t1", m)
            return await store.load("t1")

    assert _run(go()) == TRAJECTORY


def test_load_preserves_order_and_thread_isolation():
    async def go():
        async with ConversationStore(_tmp_db()) as store:
            await store.append_message("a", {"role": "user", "content": "1"})
            await store.append_message("b", {"role": "user", "content": "other"})
            await store.append_message("a", {"role": "assistant", "content": "2"})
            return await store.load("a"), await store.load("b")

    a, b = _run(go())
    assert [m["content"] for m in a] == ["1", "2"]
    assert [m["content"] for m in b] == ["other"]


def test_append_wrapper_still_works():
    async def go():
        async with ConversationStore(_tmp_db()) as store:
            await store.append("t", "user", "hi")
            return await store.load("t")

    assert _run(go()) == [{"role": "user", "content": "hi"}]


# ── 2. Visible-only view ──────────────────────────────────────────────────────

def test_load_visible_drops_tool_traffic():
    async def go():
        async with ConversationStore(_tmp_db()) as store:
            for m in TRAJECTORY:
                await store.append_message("t1", m)
            return await store.load_visible("t1")

    assert _run(go()) == [
        {"role": "user", "content": "read main.py"},
        {"role": "assistant", "content": "It imports os."},
    ]


# ── 3. replace_all keeps meta (/forget, /compress) ────────────────────────────

def test_replace_all_preserves_full_messages():
    async def go():
        async with ConversationStore(_tmp_db()) as store:
            await store.append_message("t", {"role": "user", "content": "old"})
            await store.set_summary("t", "some summary", 1)
            await store.replace_all("t", TRAJECTORY)
            return await store.load("t"), await store.get_summary("t")

    loaded, summary = _run(go())
    assert loaded == TRAJECTORY
    assert summary == ("", 0)   # summary reset — the prefix index no longer lines up


# ── 4. Migration from a pre-`meta` database ───────────────────────────────────

def test_opens_legacy_db_without_meta_column_and_keeps_history():
    path = _tmp_db()

    async def make_legacy():
        db = await aiosqlite.connect(path)
        await db.execute("""
            CREATE TABLE messages (
                id      INTEGER PRIMARY KEY AUTOINCREMENT,
                thread  TEXT    NOT NULL,
                role    TEXT    NOT NULL,
                content TEXT    NOT NULL
            )
        """)
        await db.execute(
            "INSERT INTO messages (thread, role, content) VALUES (?, ?, ?)",
            ("t", "user", "from the old days"),
        )
        await db.commit()
        await db.close()

    async def go():
        await make_legacy()
        async with ConversationStore(path) as store:
            await store.append_message("t", TRAJECTORY[1])
            return await store.load("t")

    loaded = _run(go())
    assert loaded[0] == {"role": "user", "content": "from the old days"}
    assert loaded[1] == TRAJECTORY[1]


if __name__ == "__main__":
    for n, f in list(globals().items()):
        if n.startswith("test_") and callable(f):
            f(); print(f"  ok  {n}")
    print("PASS: store")
