"""SQLite database for storing chat messages."""

from __future__ import annotations

import logging
import re
import secrets
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .config import get_db_path

log = logging.getLogger(__name__)

_OLD_MESSAGE_COLUMNS = (
    "id",
    "platform",
    "chat_id",
    "chat_name",
    "msg_id",
    "sender_id",
    "sender_name",
    "content",
    "timestamp",
    "raw_json",
)
_MESSAGE_COLUMNS = (
    "id",
    "chat_id",
    "chat_name",
    "msg_id",
    "sender_id",
    "sender_name",
    "content",
    "timestamp",
)
_OLD_CURSOR_COLUMNS = ("platform", "chat_id", "before_msg_id")
_OLD_CLAIM_COLUMNS = ("platform", "chat_id", "token", "lease_until")
_REPAIR_STATE_COLUMNS = ("chat_id", "before_msg_id", "claim_token", "lease_until")

_CREATE_TABLE = """CREATE TABLE messages (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id     INTEGER NOT NULL,
    chat_name   TEXT,
    msg_id      INTEGER NOT NULL,
    sender_id   INTEGER,
    sender_name TEXT,
    content     TEXT,
    timestamp   TEXT NOT NULL,
    UNIQUE(chat_id, msg_id)
)"""

_CREATE_INDEXES = (
    "CREATE INDEX IF NOT EXISTS idx_messages_chat_ts ON messages(chat_id, timestamp)",
    "CREATE INDEX IF NOT EXISTS idx_messages_content ON messages(content)",
    "CREATE INDEX IF NOT EXISTS idx_messages_sender ON messages(sender_name)",
)

_CREATE_REPAIR_STATE_TABLE = """CREATE TABLE message_repair_state (
    chat_id       INTEGER PRIMARY KEY,
    before_msg_id INTEGER,
    claim_token   TEXT,
    lease_until   REAL
)"""


@dataclass(frozen=True)
class MessageRepairClaim:
    chat_id: int
    token: str
    message_ids: tuple[int, ...]


def _canonical_chat_id(chat_id: int) -> int:
    """Normalize Telegram chat IDs to the bare numeric ID stored in SQLite.

    Only strips the -100 prefix from negative IDs (Telegram's convention for
    channels/supergroups).  Positive IDs starting with 100 are left as-is.
    """
    if chat_id < 0:
        digits = str(abs(chat_id))
        if digits.startswith("100") and len(digits) > 3:
            return int(digits[3:])
        return abs(chat_id)
    return chat_id


class MessageDB:
    """SQLite message store with context manager support."""

    def __init__(self, db_path: Path | str | None = None):
        if db_path is None:
            self.db_path = get_db_path()
        else:
            self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.db_path))
        self.conn.row_factory = sqlite3.Row
        try:
            self._initialize_schema()
            self.conn.execute("PRAGMA journal_mode=WAL")
        except Exception:
            self.conn.close()
            raise

    def _table_columns(self, table: str) -> tuple[str, ...]:
        return tuple(row[1] for row in self.conn.execute(f"PRAGMA table_info({table})"))

    def _tables(self) -> set[str]:
        return {
            row[0]
            for row in self.conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }

    def _validate_old_repair_table(
        self, table: str, expected_columns: tuple[str, ...]
    ) -> None:
        if self._table_columns(table) != expected_columns:
            raise ValueError(f"Unsupported legacy {table} schema")
        non_telegram = self.conn.execute(
            f"SELECT 1 FROM {table} WHERE platform != 'telegram' LIMIT 1"
        ).fetchone()
        if non_telegram:
            raise ValueError(f"Migration refusing non-Telegram rows in {table}")
        duplicate = self.conn.execute(
            f"""SELECT 1 FROM {table}
                GROUP BY platform, chat_id HAVING COUNT(*) > 1 LIMIT 1"""
        ).fetchone()
        if duplicate:
            raise ValueError(f"Migration refusing duplicate identities in {table}")

    def _validate_repair_state(self) -> None:
        if self._table_columns("message_repair_state") != _REPAIR_STATE_COLUMNS:
            raise ValueError("Unsupported message_repair_state schema")
        invalid = self.conn.execute(
            """SELECT 1 FROM message_repair_state
               WHERE (claim_token IS NULL) != (lease_until IS NULL) LIMIT 1"""
        ).fetchone()
        if invalid:
            raise ValueError("Unsupported message_repair_state claim invariant")

    def _create_current_schema(self) -> None:
        self.conn.execute(_CREATE_TABLE)
        for statement in _CREATE_INDEXES:
            self.conn.execute(statement)
        self.conn.execute(_CREATE_REPAIR_STATE_TABLE)

    def _migrate_legacy_schema(self, tables: set[str]) -> None:
        if "message_repair_state" in tables:
            raise ValueError("Unsupported partially migrated repair schema")

        for table, columns in (
            ("message_repair_cursors", _OLD_CURSOR_COLUMNS),
            ("message_repair_claims", _OLD_CLAIM_COLUMNS),
        ):
            if table in tables:
                self._validate_old_repair_table(table, columns)

        if self.conn.execute(
            "SELECT 1 FROM messages WHERE platform != 'telegram' LIMIT 1"
        ).fetchone():
            raise ValueError("Migration refusing non-Telegram message rows")
        if self.conn.execute(
            "SELECT 1 FROM messages WHERE COALESCE(raw_json, '') != '' LIMIT 1"
        ).fetchone():
            raise ValueError("Migration refusing non-empty raw_json rows")

        max_id = self.conn.execute("SELECT COALESCE(MAX(id), 0) FROM messages").fetchone()[0]
        sequence_row = self.conn.execute(
            "SELECT seq FROM sqlite_sequence WHERE name = 'messages'"
        ).fetchone()
        sequence = sequence_row[0] if sequence_row else max_id
        if sequence < max_id:
            raise ValueError("Unsupported messages sqlite_sequence")

        cursors = []
        if "message_repair_cursors" in tables:
            cursors = self.conn.execute(
                "SELECT chat_id, before_msg_id FROM message_repair_cursors"
            ).fetchall()

        for index_name in (
            "idx_messages_chat_ts",
            "idx_messages_content",
            "idx_messages_sender",
        ):
            self.conn.execute(f"DROP INDEX IF EXISTS {index_name}")
        self.conn.execute("ALTER TABLE messages RENAME TO messages_legacy")
        self.conn.execute(_CREATE_TABLE)
        self.conn.execute(
            """INSERT INTO messages
               (id, chat_id, chat_name, msg_id, sender_id, sender_name, content, timestamp)
               SELECT id, chat_id, chat_name, msg_id, sender_id, sender_name, content, timestamp
               FROM messages_legacy"""
        )
        self.conn.execute("DROP TABLE messages_legacy")
        for statement in _CREATE_INDEXES:
            self.conn.execute(statement)
        self.conn.execute("DELETE FROM sqlite_sequence WHERE name = 'messages'")
        self.conn.execute(
            "INSERT INTO sqlite_sequence(name, seq) VALUES ('messages', ?)", (sequence,)
        )

        self.conn.execute(_CREATE_REPAIR_STATE_TABLE)
        self.conn.executemany(
            """INSERT INTO message_repair_state
               (chat_id, before_msg_id, claim_token, lease_until)
               VALUES (?, ?, NULL, NULL)""",
            cursors,
        )
        for table in ("message_repair_cursors", "message_repair_claims"):
            if table in tables:
                self.conn.execute(f"DROP TABLE {table}")

    def _initialize_schema(self) -> None:
        try:
            self.conn.execute("BEGIN IMMEDIATE")
            tables = self._tables()
            if "messages" not in tables:
                repair_tables = {
                    "message_repair_cursors",
                    "message_repair_claims",
                    "message_repair_state",
                }
                if repair_tables & tables:
                    raise ValueError("Unsupported repair tables without messages")
                self._create_current_schema()
            else:
                columns = self._table_columns("messages")
                if columns == _OLD_MESSAGE_COLUMNS:
                    self._migrate_legacy_schema(tables)
                elif columns == _MESSAGE_COLUMNS:
                    if {"message_repair_cursors", "message_repair_claims"} & tables:
                        raise ValueError("Unsupported legacy repair tables with current messages")
                    if "message_repair_state" in tables:
                        self._validate_repair_state()
                    else:
                        self.conn.execute(_CREATE_REPAIR_STATE_TABLE)
                    for statement in _CREATE_INDEXES:
                        self.conn.execute(statement)
                else:
                    raise ValueError("Unsupported messages schema")
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()
        return False

    def find_chats(self, chat_str: str) -> list[dict]:
        """Return chats matching a numeric ID, exact name, or partial name."""
        chats = self.get_chats()

        try:
            numeric_id = _canonical_chat_id(int(chat_str))
            exact_id_matches = [c for c in chats if c["chat_id"] == numeric_id]
            if exact_id_matches:
                return exact_id_matches
        except ValueError:
            pass

        exact_name_matches = [
            c for c in chats if c["chat_name"] and c["chat_name"].casefold() == chat_str.casefold()
        ]
        if exact_name_matches:
            return exact_name_matches

        partial_matches = [
            c for c in chats if c["chat_name"] and chat_str.casefold() in c["chat_name"].casefold()
        ]
        return partial_matches

    def resolve_chat_id(self, chat_str: str) -> int | None:
        """Resolve a chat string (name or numeric ID) to a unique database chat_id."""
        matches = self.find_chats(chat_str)
        if len(matches) == 1:
            return matches[0]["chat_id"]
        return None

    def insert_message(
        self,
        *,
        chat_id: int,
        chat_name: str | None,
        msg_id: int,
        sender_id: int | None,
        sender_name: str | None,
        content: str | None,
        timestamp: datetime,
    ) -> bool:
        """Insert a message, returns True if inserted (not duplicate)."""
        try:
            cursor = self.conn.execute(
                """INSERT OR IGNORE INTO messages
                   (
                       chat_id,
                       chat_name,
                       msg_id,
                       sender_id,
                       sender_name,
                       content,
                       timestamp
                   )
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (
                    chat_id,
                    chat_name,
                    msg_id,
                    sender_id,
                    sender_name,
                    content,
                    timestamp.isoformat(),
                ),
            )
            self.conn.commit()
            return cursor.rowcount > 0
        except sqlite3.Error as e:
            log.debug("insert_message failed: %s", e)
            return False

    def insert_batch(self, messages: list[dict]) -> int:
        """Batch insert messages in a single transaction.

        Returns the number of rows inserted or upgraded from empty to non-empty content.
        """
        if not messages:
            return 0
        rows = [
            (
                m["chat_id"],
                m.get("chat_name"),
                m["msg_id"],
                m.get("sender_id"),
                m.get("sender_name"),
                m.get("content"),
                (
                    m["timestamp"].isoformat()
                    if isinstance(m["timestamp"], datetime)
                    else m["timestamp"]
                ),
            )
            for m in messages
        ]
        try:
            before = self.conn.total_changes
            self.conn.executemany(
                """INSERT INTO messages
                   (
                       chat_id,
                       chat_name,
                       msg_id,
                       sender_id,
                       sender_name,
                       content,
                       timestamp
                   )
                   VALUES (?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(chat_id, msg_id) DO UPDATE SET
                       content = excluded.content
                   WHERE COALESCE(messages.content, '') = ''
                     AND COALESCE(excluded.content, '') != ''""",
                rows,
            )
            self.conn.commit()
            return self.conn.total_changes - before
        except sqlite3.Error:
            self.conn.rollback()
            raise

    def search(
        self,
        keyword: str,
        chat_id: int | None = None,
        sender: str | None = None,
        hours: int | None = None,
        limit: int = 50,
    ) -> list[dict]:
        """Search messages by keyword."""
        query = "SELECT * FROM messages WHERE content LIKE ?"
        params: list[Any] = [f"%{keyword}%"]
        if chat_id is not None:
            query += " AND chat_id = ?"
            params.append(chat_id)
        if sender is not None:
            query += " AND sender_name LIKE ?"
            params.append(f"%{sender}%")
        if hours is not None:
            cutoff = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
            query += " AND timestamp >= ?"
            params.append(cutoff)
        query += " ORDER BY timestamp DESC LIMIT ?"
        params.append(limit)
        rows = self.conn.execute(query, params).fetchall()
        return [dict(r) for r in rows]

    def search_regex(
        self,
        pattern: str,
        chat_id: int | None = None,
        sender: str | None = None,
        hours: int | None = None,
        limit: int = 50,
    ) -> list[dict]:
        """Search messages by regex pattern."""
        regex = re.compile(pattern, re.IGNORECASE)
        query = "SELECT * FROM messages WHERE content IS NOT NULL"
        params: list[Any] = []
        if chat_id is not None:
            query += " AND chat_id = ?"
            params.append(chat_id)
        if sender is not None:
            query += " AND sender_name LIKE ?"
            params.append(f"%{sender}%")
        if hours is not None:
            cutoff = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
            query += " AND timestamp >= ?"
            params.append(cutoff)
        query += " ORDER BY timestamp DESC LIMIT ?"
        params.append(limit * 10)

        rows = self.conn.execute(query, params).fetchall()
        results: list[dict] = []
        for row in rows:
            msg = dict(row)
            content = msg.get("content") or ""
            if regex.search(content):
                results.append(msg)
                if len(results) >= limit:
                    break
        return results

    def get_recent(
        self,
        chat_id: int | None = None,
        sender: str | None = None,
        hours: int | None = 24,
        limit: int = 500,
    ) -> list[dict]:
        """Get the latest messages, returned in chronological order."""
        if hours is not None:
            cutoff = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
            base_query = "SELECT * FROM messages WHERE timestamp >= ?"
            params: list[Any] = [cutoff]
        else:
            base_query = "SELECT * FROM messages WHERE 1=1"
            params = []
        if chat_id is not None:
            base_query += " AND chat_id = ?"
            params.append(chat_id)
        if sender is not None:
            base_query += " AND sender_name LIKE ?"
            params.append(f"%{sender}%")
        query = (
            f"SELECT * FROM ({base_query} ORDER BY timestamp DESC LIMIT ?) ORDER BY timestamp ASC"
        )
        rows = self.conn.execute(query, params + [limit]).fetchall()
        return [dict(r) for r in rows]

    def get_today(
        self,
        chat_id: int | None = None,
        tz_offset_hours: int | None = None,
        limit: int = 5000,
    ) -> list[dict]:
        """Get today's messages (in local timezone).

        Args:
            tz_offset_hours: Local timezone offset from UTC.
                             If None, auto-detect from system timezone.
        """
        # Today 00:00 in local time → UTC
        now_utc = datetime.now(timezone.utc)
        if tz_offset_hours is not None:
            local_tz = timezone(timedelta(hours=tz_offset_hours))
        else:
            # Auto-detect system timezone
            local_tz = datetime.now().astimezone().tzinfo
        today_local = now_utc.astimezone(local_tz).replace(
            hour=0,
            minute=0,
            second=0,
            microsecond=0,
        )
        cutoff_utc = today_local.astimezone(timezone.utc).isoformat()

        query = "SELECT * FROM messages WHERE timestamp >= ?"
        params: list[Any] = [cutoff_utc]
        if chat_id is not None:
            query += " AND chat_id = ?"
            params.append(chat_id)
        query += " ORDER BY chat_name, timestamp ASC LIMIT ?"
        params.append(limit)
        rows = self.conn.execute(query, params).fetchall()
        return [dict(r) for r in rows]

    def get_chats(self) -> list[dict]:
        """Get all known chats with message counts."""
        rows = self.conn.execute(
            """SELECT chat_id, chat_name, COUNT(*) as msg_count,
                      MIN(timestamp) as first_msg, MAX(timestamp) as last_msg
               FROM messages
               GROUP BY chat_id
               ORDER BY msg_count DESC"""
        ).fetchall()
        return [dict(r) for r in rows]

    def get_last_msg_id(self, chat_id: int) -> int | None:
        """Get the latest msg_id for a chat, used for incremental sync."""
        row = self.conn.execute(
            "SELECT MAX(msg_id) FROM messages WHERE chat_id = ?", (chat_id,)
        ).fetchone()
        return row[0] if row and row[0] is not None else None

    def claim_empty_message_repairs(
        self,
        chat_id: int,
        limit: int = 100,
        lease_seconds: float = 300,
    ) -> MessageRepairClaim | None:
        """Claim the next descending page without advancing its repair cursor."""
        if not 1 <= limit <= 100:
            raise ValueError("limit must be between 1 and 100")
        if lease_seconds <= 0:
            raise ValueError("lease_seconds must be positive")

        try:
            self.conn.execute("BEGIN IMMEDIATE")
            now = time.time()
            state = self.conn.execute(
                """SELECT before_msg_id, claim_token, lease_until
                   FROM message_repair_state
                   WHERE chat_id = ?""",
                (chat_id,),
            ).fetchone()
            if state and state[1] is not None and state[2] > now:
                self.conn.commit()
                return None

            before_msg_id = state[0] if state else None

            params: list[Any] = [chat_id]
            before_clause = ""
            if before_msg_id is not None:
                before_clause = " AND msg_id < ?"
                params.append(before_msg_id)
            params.append(limit)
            rows = self.conn.execute(
                f"""SELECT msg_id
                    FROM messages
                    WHERE chat_id = ?
                      AND COALESCE(content, '') = ''
                      {before_clause}
                    ORDER BY msg_id DESC
                    LIMIT ?""",
                params,
            ).fetchall()

            if not rows and before_msg_id is not None:
                rows = self.conn.execute(
                    """SELECT msg_id
                       FROM messages
                       WHERE chat_id = ?
                         AND COALESCE(content, '') = ''
                       ORDER BY msg_id DESC
                       LIMIT ?""",
                    (chat_id, limit),
                ).fetchall()

            ids = [row[0] for row in rows]
            if not ids:
                self.conn.execute(
                    "DELETE FROM message_repair_state WHERE chat_id = ?",
                    (chat_id,),
                )
                self.conn.commit()
                return None

            token = secrets.token_hex(16)
            self.conn.execute(
                """INSERT INTO message_repair_state
                   (chat_id, before_msg_id, claim_token, lease_until)
                   VALUES (?, ?, ?, ?)
                   ON CONFLICT(chat_id) DO UPDATE SET
                       claim_token = excluded.claim_token,
                       lease_until = excluded.lease_until""",
                (chat_id, before_msg_id, token, now + lease_seconds),
            )
            self.conn.commit()
            return MessageRepairClaim(chat_id, token, tuple(ids))
        except sqlite3.Error as e:
            self.conn.rollback()
            log.warning("empty message repair claim failed: %s", e)
            return None

    def finish_empty_message_repair(
        self,
        claim: MessageRepairClaim,
        *,
        succeeded: bool,
    ) -> bool:
        """Finish a live claim, advancing its cursor only after a successful request."""
        try:
            self.conn.execute("BEGIN IMMEDIATE")
            active_claim = self.conn.execute(
                """SELECT claim_token
                   FROM message_repair_state
                   WHERE chat_id = ?""",
                (claim.chat_id,),
            ).fetchone()
            if not active_claim or active_claim[0] != claim.token:
                self.conn.commit()
                return False

            if succeeded:
                self.conn.execute(
                    """UPDATE message_repair_state
                       SET before_msg_id = ?, claim_token = NULL, lease_until = NULL
                       WHERE chat_id = ? AND claim_token = ?""",
                    (min(claim.message_ids), claim.chat_id, claim.token),
                )
            else:
                self.conn.execute(
                    """UPDATE message_repair_state
                       SET claim_token = NULL, lease_until = NULL
                       WHERE chat_id = ? AND claim_token = ?""",
                    (claim.chat_id, claim.token),
                )
            self.conn.commit()
            return True
        except sqlite3.Error as e:
            self.conn.rollback()
            log.warning("empty message repair completion failed: %s", e)
            return False

    def count(self, chat_id: int | None = None) -> int:
        if chat_id is not None:
            row = self.conn.execute(
                "SELECT COUNT(*) FROM messages WHERE chat_id = ?", (chat_id,)
            ).fetchone()
        else:
            row = self.conn.execute("SELECT COUNT(*) FROM messages").fetchone()
        return row[0]

    def get_latest_timestamp(self, chat_id: int | None = None) -> str | None:
        """Return the latest stored message timestamp for a chat or the whole DB."""
        if chat_id is not None:
            row = self.conn.execute(
                "SELECT MAX(timestamp) FROM messages WHERE chat_id = ?", (chat_id,)
            ).fetchone()
        else:
            row = self.conn.execute("SELECT MAX(timestamp) FROM messages").fetchone()
        return row[0] if row and row[0] is not None else None

    def delete_chat(self, chat_id: int) -> int:
        """Delete all messages for a chat. Returns number of deleted rows."""
        cursor = self.conn.execute("DELETE FROM messages WHERE chat_id = ?", (chat_id,))
        self.conn.commit()
        return cursor.rowcount

    def top_senders(
        self,
        chat_id: int | None = None,
        hours: int | None = None,
        limit: int = 20,
    ) -> list[dict]:
        """Get most active senders ranked by message count."""
        conditions = ["(sender_id IS NOT NULL OR sender_name IS NOT NULL)"]
        params: list[Any] = []
        if chat_id is not None:
            conditions.append("chat_id = ?")
            params.append(chat_id)
        if hours is not None:
            cutoff = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
            conditions.append("timestamp >= ?")
            params.append(cutoff)

        where = " AND ".join(conditions)
        rows = self.conn.execute(
            f"""SELECT MAX(sender_name) as sender_name, sender_id, COUNT(*) as msg_count,
                       MIN(timestamp) as first_msg, MAX(timestamp) as last_msg
                FROM messages WHERE {where}
                GROUP BY COALESCE(CAST(sender_id AS TEXT), 'name:' || COALESCE(sender_name, ''))
                ORDER BY msg_count DESC
                LIMIT ?""",
            params + [limit],
        ).fetchall()
        return [dict(r) for r in rows]

    def timeline(
        self,
        chat_id: int | None = None,
        hours: int | None = None,
        granularity: str = "day",
    ) -> list[dict]:
        """Get message count grouped by time period."""
        if granularity == "hour":
            time_expr = "substr(timestamp, 1, 13)"  # YYYY-MM-DDTHH
        else:
            time_expr = "substr(timestamp, 1, 10)"  # YYYY-MM-DD

        conditions = ["1=1"]
        params: list[Any] = []
        if chat_id is not None:
            conditions.append("chat_id = ?")
            params.append(chat_id)
        if hours is not None:
            cutoff = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
            conditions.append("timestamp >= ?")
            params.append(cutoff)

        where = " AND ".join(conditions)
        rows = self.conn.execute(
            f"""SELECT {time_expr} as period, COUNT(*) as msg_count
                FROM messages WHERE {where}
                GROUP BY period
                ORDER BY period ASC""",
            params,
        ).fetchall()
        return [dict(r) for r in rows]

    def close(self):
        self.conn.close()
