from __future__ import annotations

import sqlite3
from collections import defaultdict
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, NamedTuple

Role = Literal["user", "assistant"]


@contextmanager
def _connection(db_path: Path) -> Iterator[sqlite3.Connection]:
    connection = sqlite3.connect(db_path, timeout=10)
    try:
        yield connection
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


class ConversationKey(NamedTuple):
    guild_id: int
    channel_id: int
    user_id: int


@dataclass(frozen=True)
class MemoryMessage:
    role: Role
    content: str

    def as_openai_message(self) -> dict[str, str]:
        return {"role": self.role, "content": self.content}


class ConversationMemory:
    def __init__(self, max_messages: int = 16, db_path: Path | None = None):
        self.max_messages = max(2, max_messages)
        self._items: defaultdict[ConversationKey, list[MemoryMessage]] = defaultdict(list)
        self.db_path = db_path
        if self.db_path is not None:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            with _connection(self.db_path) as connection:
                connection.execute(
                    """CREATE TABLE IF NOT EXISTS conversation_messages (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        guild_id INTEGER NOT NULL,
                        channel_id INTEGER NOT NULL,
                        user_id INTEGER NOT NULL,
                        role TEXT NOT NULL CHECK(role IN ('user', 'assistant')),
                        content TEXT NOT NULL
                    )"""
                )
                connection.execute(
                    "CREATE INDEX IF NOT EXISTS conversation_scope_idx "
                    "ON conversation_messages(guild_id, channel_id, user_id, id)"
                )
                connection.execute(
                    """CREATE TABLE IF NOT EXISTS agent_checkpoint_threads (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        guild_id INTEGER NOT NULL,
                        channel_id INTEGER NOT NULL,
                        user_id INTEGER NOT NULL,
                        thread_id TEXT NOT NULL UNIQUE
                    )"""
                )

    def add(self, key: ConversationKey, role: Role, content: str) -> None:
        if not content.strip():
            return
        items = self._items[key]
        items.append(MemoryMessage(role=role, content=content.strip()))
        if len(items) > self.max_messages:
            self._items[key] = items[-self.max_messages :]
        if self.db_path is not None:
            with _connection(self.db_path) as connection:
                connection.execute(
                    "INSERT INTO conversation_messages "
                    "(guild_id, channel_id, user_id, role, content) VALUES (?, ?, ?, ?, ?)",
                    (*key, role, content.strip()),
                )
                connection.execute(
                    """DELETE FROM conversation_messages
                    WHERE guild_id = ? AND channel_id = ? AND user_id = ?
                    AND id NOT IN (
                        SELECT id FROM conversation_messages
                        WHERE guild_id = ? AND channel_id = ? AND user_id = ?
                        ORDER BY id DESC LIMIT ?
                    )""",
                    (*key, *key, self.max_messages),
                )

    def add_user(self, key: ConversationKey, content: str) -> None:
        self.add(key, "user", content)

    def add_assistant(self, key: ConversationKey, content: str) -> None:
        self.add(key, "assistant", content)

    def snapshot(self, key: ConversationKey) -> list[dict[str, str]]:
        if self.db_path is not None:
            with _connection(self.db_path) as connection:
                rows = connection.execute(
                    """SELECT role, content FROM conversation_messages
                    WHERE guild_id = ? AND channel_id = ? AND user_id = ?
                    ORDER BY id DESC LIMIT ?""",
                    (*key, self.max_messages),
                ).fetchall()
            self._items[key] = [
                MemoryMessage(role=role, content=content)
                for role, content in reversed(rows)
            ]
        return [item.as_openai_message() for item in self._items.get(key, [])]

    def transcript(self, key: ConversationKey, max_chars: int = 3000) -> str:
        if self.db_path is not None:
            self.snapshot(key)
        chunks = []
        total = 0
        for item in self._items.get(key, []):
            line = f"{item.role}: {item.content}"
            total += len(line)
            if total > max_chars:
                break
            chunks.append(line)
        return "\n".join(chunks)

    def clear(self, key: ConversationKey) -> None:
        self._items.pop(key, None)
        if self.db_path is not None:
            with _connection(self.db_path) as connection:
                connection.execute(
                    "DELETE FROM conversation_messages "
                    "WHERE guild_id = ? AND channel_id = ? AND user_id = ?",
                    key,
                )

    def register_checkpoint(self, key: ConversationKey, thread_id: str) -> None:
        if self.db_path is None:
            return
        with _connection(self.db_path) as connection:
            connection.execute(
                "INSERT OR IGNORE INTO agent_checkpoint_threads "
                "(guild_id, channel_id, user_id, thread_id) VALUES (?, ?, ?, ?)",
                (*key, thread_id),
            )

    def checkpoint_threads(self, key: ConversationKey) -> list[str]:
        if self.db_path is None:
            return []
        with _connection(self.db_path) as connection:
            rows = connection.execute(
                "SELECT thread_id FROM agent_checkpoint_threads "
                "WHERE guild_id = ? AND channel_id = ? AND user_id = ? ORDER BY id",
                key,
            ).fetchall()
        return [row[0] for row in rows]

    def unregister_checkpoint(self, key: ConversationKey, thread_id: str) -> None:
        if self.db_path is None:
            return
        with _connection(self.db_path) as connection:
            connection.execute(
                "DELETE FROM agent_checkpoint_threads WHERE guild_id = ? "
                "AND channel_id = ? AND user_id = ? AND thread_id = ?",
                (*key, thread_id),
            )

    def extend(self, key: ConversationKey, messages: Iterable[MemoryMessage]) -> None:
        for message in messages:
            self.add(key, message.role, message.content)
