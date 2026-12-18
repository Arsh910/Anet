"""store.py — Lightweight SQLite conversation store (replaces LangGraph AsyncSqliteSaver).

Stores FULL messages, not just role/content: the `meta` column carries every
other field of a message (tool_calls, tool_call_id, provider extras like
Gemini's thought_signature). That is what lets the main loop persist a turn's
whole trajectory and replay it byte-identically next turn — the agent keeps
what it already read/ran instead of re-deriving it, and the replayed prefix is
a provider cache hit rather than fresh input tokens.
"""

import json

import aiosqlite


class ConversationStore:
    """Per-session message store backed by SQLite. Only persists message history —
    plan/step state lives as local variables inside Engine.run_turn()."""

    def __init__(self, db_path: str) -> None:
        self._db_path = db_path
        self._db: aiosqlite.Connection | None = None

    async def __aenter__(self) -> "ConversationStore":
        self._db = await aiosqlite.connect(self._db_path)
        await self._db.execute("""
            CREATE TABLE IF NOT EXISTS messages (
                id      INTEGER PRIMARY KEY AUTOINCREMENT,
                thread  TEXT    NOT NULL,
                role    TEXT    NOT NULL,
                content TEXT    NOT NULL,
                meta    TEXT    NOT NULL DEFAULT ''
            )
        """)
        # Migration for DBs created before `meta` existed — ALTER is the only way
        # to add it to an existing table, and it throws once the column is there.
        try:
            await self._db.execute(
                "ALTER TABLE messages ADD COLUMN meta TEXT NOT NULL DEFAULT ''"
            )
        except Exception:
            pass
        # Rolling short-term summary per thread: `summary` folds in the oldest
        # `summarized_count` messages (a stable prefix count — the messages table is
        # append-only, so this index stays valid across turns and resumes).
        await self._db.execute("""
            CREATE TABLE IF NOT EXISTS summaries (
                thread            TEXT PRIMARY KEY,
                summary           TEXT    NOT NULL DEFAULT '',
                summarized_count  INTEGER NOT NULL DEFAULT 0
            )
        """)
        # What the user actually typed, one row per turn. Kept apart from
        # `messages` because those are replayed to the model byte-identically
        # (with per-turn context prepended); this is only for showing history.
        await self._db.execute("""
            CREATE TABLE IF NOT EXISTS inputs (
                id      INTEGER PRIMARY KEY AUTOINCREMENT,
                thread  TEXT    NOT NULL,
                text    TEXT    NOT NULL,
                activity TEXT   NOT NULL DEFAULT ''
            )
        """)
        # `activity` (JSON) is what the turn showed while it ran: the thinking
        # steps and the file changes. Display only. Added after the table was.
        try:
            await self._db.execute(
                "ALTER TABLE inputs ADD COLUMN activity TEXT NOT NULL DEFAULT ''"
            )
        except Exception:
            pass
        # How many visible messages of each thread long-term memory has already
        # been given, so the session-end pass only sends what is new.
        await self._db.execute("""
            CREATE TABLE IF NOT EXISTS memory_marks (
                thread  TEXT PRIMARY KEY,
                upto    INTEGER NOT NULL DEFAULT 0
            )
        """)
        await self._db.commit()
        return self

    async def __aexit__(self, *_exc) -> None:
        if self._db:
            await self._db.close()
            self._db = None

    # ── Read ──────────────────────────────────────────────────────────────────

    async def load(self, thread_id: str) -> list[dict]:
        """Return all messages for a thread as full provider-shaped dicts —
        role/content plus whatever `meta` carried (tool_calls, tool_call_id, …)."""
        async with self._db.execute(
            "SELECT role, content, meta FROM messages WHERE thread = ? ORDER BY id",
            (thread_id,),
        ) as cur:
            rows = await cur.fetchall()
        out: list[dict] = []
        for role, content, meta in rows:
            m = {"role": role, "content": content}
            if meta:
                try:
                    m.update(json.loads(meta))
                except Exception:
                    pass   # corrupt meta → still return the readable part
            out.append(m)
        return out

    async def load_visible(self, thread_id: str) -> list[dict]:
        """Only the messages a human should see: plain user/assistant text.
        Drops tool results and the empty assistant messages that carry tool_calls,
        so history shown in the UI (or handed to long-term memory) never turns
        into a wall of raw tool JSON."""
        return [
            m for m in await self.load(thread_id)
            if m.get("role") in ("user", "assistant")
            and (m.get("content") or "").strip()
            and not m.get("tool_calls")
        ]

    async def load_inputs(self, thread_id: str) -> list[str]:
        """The texts the user typed in this thread, oldest first."""
        async with self._db.execute(
            "SELECT text FROM inputs WHERE thread = ? ORDER BY id", (thread_id,)
        ) as cur:
            rows = await cur.fetchall()
        return [r[0] for r in rows]

    async def load_activity(self, thread_id: str) -> list[dict]:
        """What each turn showed while it ran, lined up with load_inputs
        ({} for turns saved before this was recorded)."""
        async with self._db.execute(
            "SELECT activity FROM inputs WHERE thread = ? ORDER BY id", (thread_id,)
        ) as cur:
            rows = await cur.fetchall()
        out: list[dict] = []
        for (raw,) in rows:
            try:
                data = json.loads(raw) if raw else {}
            except ValueError:
                data = {}
            out.append(data if isinstance(data, dict) else {})
        return out

    async def get_memory_mark(self, thread_id: str) -> int:
        """Visible messages of this thread already handed to long-term memory."""
        async with self._db.execute(
            "SELECT upto FROM memory_marks WHERE thread = ?", (thread_id,)
        ) as cur:
            row = await cur.fetchone()
        return int(row[0]) if row else 0

    async def set_memory_mark(self, thread_id: str, upto: int) -> None:
        await self._db.execute(
            """INSERT INTO memory_marks (thread, upto) VALUES (?, ?)
               ON CONFLICT(thread) DO UPDATE SET upto = excluded.upto""",
            (thread_id, int(upto)),
        )
        await self._db.commit()

    async def message_count(self, thread_id: str) -> int:
        async with self._db.execute(
            "SELECT COUNT(*) FROM messages WHERE thread = ?", (thread_id,)
        ) as cur:
            row = await cur.fetchone()
        return row[0] if row else 0

    async def get_summary(self, thread_id: str) -> tuple[str, int]:
        """Return (rolling_summary, summarized_count) for a thread, or ('', 0)."""
        async with self._db.execute(
            "SELECT summary, summarized_count FROM summaries WHERE thread = ?",
            (thread_id,),
        ) as cur:
            row = await cur.fetchone()
        return (row[0], row[1]) if row else ("", 0)

    # ── Write ─────────────────────────────────────────────────────────────────

    @staticmethod
    def _split(message: dict) -> tuple[str, str, str]:
        """(role, content, meta_json) — everything that isn't role/content is
        JSON-encoded into meta so the message round-trips unchanged."""
        role = message.get("role", "")
        content = message.get("content") or ""
        extra = {k: v for k, v in message.items() if k not in ("role", "content")}
        # default=str: a provider extra that isn't JSON-native must not raise
        # here — a half-written turn would leave an orphaned tool message in the
        # history, which every provider rejects on the next replay.
        return role, content, (json.dumps(extra, default=str) if extra else "")

    async def append_message(self, thread_id: str, message: dict) -> None:
        """Append one full message (any role, any extra fields)."""
        await self._db.execute(
            "INSERT INTO messages (thread, role, content, meta) VALUES (?, ?, ?, ?)",
            (thread_id, *self._split(message)),
        )
        await self._db.commit()

    async def record_input(self, thread_id: str, text: str) -> int:
        """Remember what the user typed this turn (display only, never sent).
        Returns the row id, for record_activity."""
        cur = await self._db.execute(
            "INSERT INTO inputs (thread, text) VALUES (?, ?)", (thread_id, text)
        )
        await self._db.commit()
        return cur.lastrowid

    async def record_activity(self, input_id: int, activity: dict) -> None:
        """Remember what the turn showed while it ran (display only, never sent)."""
        await self._db.execute(
            "UPDATE inputs SET activity = ? WHERE id = ?",
            (json.dumps(activity, ensure_ascii=False), input_id),
        )
        await self._db.commit()

    async def append(self, thread_id: str, role: str, content: str) -> None:
        await self.append_message(thread_id, {"role": role, "content": content})

    async def set_summary(self, thread_id: str, summary: str, summarized_count: int) -> None:
        await self._db.execute(
            """INSERT INTO summaries (thread, summary, summarized_count)
               VALUES (?, ?, ?)
               ON CONFLICT(thread) DO UPDATE SET
                   summary = excluded.summary,
                   summarized_count = excluded.summarized_count""",
            (thread_id, summary, summarized_count),
        )
        await self._db.commit()

    async def replace_all(self, thread_id: str, messages: list[dict]) -> None:
        """Replace entire thread history — used by /forget and /compress.
        Resets the rolling summary too: deleting messages shifts the prefix, so a
        stored `summarized_count` would no longer line up."""
        await self._db.execute("DELETE FROM messages WHERE thread = ?", (thread_id,))
        for m in messages:
            await self._db.execute(
                "INSERT INTO messages (thread, role, content, meta) VALUES (?, ?, ?, ?)",
                (thread_id, *self._split(m)),
            )
        await self._db.execute("DELETE FROM summaries WHERE thread = ?", (thread_id,))
        # The visible list was rewritten, so the old position no longer lines up.
        await self._db.execute("DELETE FROM memory_marks WHERE thread = ?", (thread_id,))
        await self._db.commit()
