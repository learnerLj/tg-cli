"""Tests for MessageDB — uses temp SQLite, no Telegram dependency."""

import sqlite3

import pytest
from conftest import make_msg

from tg_cli.db import MessageDB


def create_legacy_db(
    path,
    *,
    cursor: bool = False,
    claim: bool = False,
    platform: str = "telegram",
    raw_json: str | None = None,
):
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            platform TEXT NOT NULL DEFAULT 'telegram',
            chat_id INTEGER NOT NULL,
            chat_name TEXT,
            msg_id INTEGER NOT NULL,
            sender_id INTEGER,
            sender_name TEXT,
            content TEXT,
            timestamp TEXT NOT NULL,
            raw_json TEXT,
            UNIQUE(platform, chat_id, msg_id)
        );
        CREATE INDEX idx_messages_chat_ts ON messages(chat_id, timestamp);
        CREATE INDEX idx_messages_content ON messages(content);
        CREATE INDEX idx_messages_sender ON messages(sender_name);
        """
    )
    conn.execute(
        """INSERT INTO messages
           (id, platform, chat_id, chat_name, msg_id, sender_id, sender_name, content,
            timestamp, raw_json)
           VALUES (5, ?, 100, 'BC Monitor', 10, 7, 'Bot', 'content',
                   '2026-08-19T20:53:14+08:00', ?)""",
        (platform, raw_json),
    )
    conn.execute("UPDATE sqlite_sequence SET seq = 42 WHERE name = 'messages'")
    if cursor:
        conn.executescript(
            """
            CREATE TABLE message_repair_cursors (
                platform TEXT NOT NULL,
                chat_id INTEGER NOT NULL,
                before_msg_id INTEGER,
                PRIMARY KEY(platform, chat_id)
            );
            INSERT INTO message_repair_cursors VALUES ('telegram', 100, 9);
            """
        )
    if claim:
        conn.executescript(
            """
            CREATE TABLE message_repair_claims (
                platform TEXT NOT NULL,
                chat_id INTEGER NOT NULL,
                token TEXT NOT NULL,
                lease_until REAL NOT NULL,
                PRIMARY KEY(platform, chat_id)
            );
            INSERT INTO message_repair_claims VALUES ('telegram', 100, 'old-token', 9999999999);
            """
        )
    conn.commit()
    conn.close()


class TestSchemaMigration:
    def test_new_database_uses_telegram_only_schema_idempotently(self, tmp_path):
        db_path = tmp_path / "new.db"

        MessageDB(db_path).close()
        MessageDB(db_path).close()

        conn = sqlite3.connect(db_path)
        columns = [row[1] for row in conn.execute("PRAGMA table_info(messages)")]
        repair_columns = [
            row[1] for row in conn.execute("PRAGMA table_info(message_repair_state)")
        ]
        conn.close()
        assert columns == [
            "id",
            "chat_id",
            "chat_name",
            "msg_id",
            "sender_id",
            "sender_name",
            "content",
            "timestamp",
        ]
        assert repair_columns == ["chat_id", "before_msg_id", "claim_token", "lease_until"]

    @pytest.mark.parametrize(
        ("has_cursor", "has_claim", "expected_state"),
        [
            (False, False, None),
            (True, False, (100, 9, None, None)),
            (False, True, None),
            (True, True, (100, 9, None, None)),
        ],
    )
    def test_migrates_legacy_schema_without_losing_messages(
        self, tmp_path, has_cursor, has_claim, expected_state
    ):
        db_path = tmp_path / "legacy.db"
        create_legacy_db(db_path, cursor=has_cursor, claim=has_claim)

        MessageDB(db_path).close()

        conn = sqlite3.connect(db_path)
        columns = [row[1] for row in conn.execute("PRAGMA table_info(messages)")]
        row = conn.execute("SELECT * FROM messages").fetchone()
        sequence = conn.execute(
            "SELECT seq FROM sqlite_sequence WHERE name = 'messages'"
        ).fetchone()[0]
        indexes = {
            item[1]
            for item in conn.execute("PRAGMA index_list(messages)")
            if item[1].startswith("idx_")
        }
        state = conn.execute("SELECT * FROM message_repair_state").fetchone()
        tables = {
            item[0] for item in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        conn.close()

        assert "platform" not in columns
        assert "raw_json" not in columns
        assert row == (
            5,
            100,
            "BC Monitor",
            10,
            7,
            "Bot",
            "content",
            "2026-08-19T20:53:14+08:00",
        )
        assert sequence == 42
        assert indexes == {
            "idx_messages_chat_ts",
            "idx_messages_content",
            "idx_messages_sender",
        }
        assert state == expected_state
        assert "message_repair_cursors" not in tables
        assert "message_repair_claims" not in tables

    @pytest.mark.parametrize("unsafe", ["unknown_schema", "non_telegram", "raw_json"])
    def test_unsafe_legacy_database_fails_closed(self, tmp_path, unsafe):
        db_path = tmp_path / f"{unsafe}.db"
        create_legacy_db(
            db_path,
            platform="discord" if unsafe == "non_telegram" else "telegram",
            raw_json='{"kept": true}' if unsafe == "raw_json" else None,
        )
        if unsafe == "unknown_schema":
            conn = sqlite3.connect(db_path)
            conn.execute("ALTER TABLE messages ADD COLUMN unexpected TEXT")
            conn.commit()
            conn.close()

        with pytest.raises(ValueError, match="Unsupported|refusing"):
            MessageDB(db_path)

        conn = sqlite3.connect(db_path)
        columns = [row[1] for row in conn.execute("PRAGMA table_info(messages)")]
        row = conn.execute("SELECT platform, raw_json FROM messages").fetchone()
        conn.close()
        assert "platform" in columns
        assert row == (
            "discord" if unsafe == "non_telegram" else "telegram",
            '{"kept": true}' if unsafe == "raw_json" else None,
        )

    def test_empty_raw_json_is_treated_as_unused(self, tmp_path):
        db_path = tmp_path / "empty-raw.db"
        create_legacy_db(db_path, raw_json="")

        MessageDB(db_path).close()

        conn = sqlite3.connect(db_path)
        assert conn.execute("SELECT content FROM messages").fetchone()[0] == "content"
        conn.close()

    @pytest.mark.parametrize("table", ["message_repair_cursors", "message_repair_claims"])
    @pytest.mark.parametrize("unsafe", ["unknown_schema", "non_telegram"])
    def test_unsafe_legacy_repair_table_fails_closed(self, tmp_path, table, unsafe):
        db_path = tmp_path / f"{table}-{unsafe}.db"
        create_legacy_db(
            db_path,
            cursor=table == "message_repair_cursors",
            claim=table == "message_repair_claims",
        )
        conn = sqlite3.connect(db_path)
        if unsafe == "unknown_schema":
            conn.execute(f"ALTER TABLE {table} ADD COLUMN unexpected TEXT")
        else:
            conn.execute(f"UPDATE {table} SET platform = 'discord'")
        conn.commit()
        conn.close()

        with pytest.raises(ValueError, match="Unsupported|refusing"):
            MessageDB(db_path)

        conn = sqlite3.connect(db_path)
        tables = {
            row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        conn.close()
        assert "messages" in tables
        assert table in tables

    def test_current_repair_state_with_partial_claim_fails_closed(self, tmp_path):
        db_path = tmp_path / "partial-claim.db"
        with MessageDB(db_path) as db:
            db.conn.execute(
                """INSERT INTO message_repair_state
                   (chat_id, before_msg_id, claim_token, lease_until)
                   VALUES (100, NULL, 'token', NULL)"""
            )
            db.conn.commit()

        with pytest.raises(ValueError, match="claim invariant"):
            MessageDB(db_path)

    def test_unsupported_schema_does_not_change_journal_mode(self, tmp_path):
        db_path = tmp_path / "unsupported-journal.db"
        create_legacy_db(db_path)
        conn = sqlite3.connect(db_path)
        conn.execute("ALTER TABLE messages ADD COLUMN unexpected TEXT")
        before_mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        conn.commit()
        conn.close()

        with pytest.raises(ValueError, match="Unsupported messages schema"):
            MessageDB(db_path)

        conn = sqlite3.connect(db_path)
        after_mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        conn.close()
        assert before_mode == "delete"
        assert after_mode == before_mode


def take_empty_repair_ids(
    db: MessageDB,
    chat_id: int,
    *,
    limit: int = 100,
) -> list[int]:
    claim = db.claim_empty_message_repairs(chat_id, limit=limit)
    if claim is None:
        return []
    assert db.finish_empty_message_repair(claim, succeeded=True)
    return list(claim.message_ids)


# ─────────────────────── insert_message ───────────────────────


class TestInsertMessage:
    def test_insert_and_count(self, db):
        ok = db.insert_message(**make_msg())
        assert ok is True
        assert db.count() == 1

    def test_duplicate_ignored(self, db):
        db.insert_message(**make_msg(msg_id=1))
        ok = db.insert_message(**make_msg(msg_id=1))
        assert ok is False
        assert db.count() == 1

    def test_different_msg_ids(self, db):
        db.insert_message(**make_msg(msg_id=1))
        db.insert_message(**make_msg(msg_id=2))
        assert db.count() == 2


# ─────────────────────── insert_batch ───────────────────────


class TestInsertBatch:
    def test_batch_insert(self, db):
        msgs = [make_msg(msg_id=i) for i in range(50)]
        result = db.insert_batch(msgs)
        assert result == 50
        assert db.count() == 50

    def test_batch_empty(self, db):
        result = db.insert_batch([])
        assert result == 0

    def test_batch_with_duplicates(self, db):
        db.insert_message(**make_msg(msg_id=1))
        msgs = [make_msg(msg_id=i) for i in range(1, 6)]
        inserted = db.insert_batch(msgs)
        assert inserted == 4
        assert db.count() == 5

    def test_batch_upgrades_empty_duplicate_content(self, db):
        db.insert_message(**make_msg(msg_id=1, content=""))

        changed = db.insert_batch([make_msg(msg_id=1, content="restored rich content")])

        assert changed == 1
        assert db.count() == 1
        assert db.get_recent(hours=None, limit=1)[0]["content"] == "restored rich content"


class TestEmptyMessageRepairCursor:
    def test_active_short_page_is_not_claimed_by_second_connection(self, tmp_path):
        db_path = tmp_path / "active-claim.db"
        with MessageDB(db_path) as seed:
            seed.insert_batch([make_msg(msg_id=i, content="") for i in range(1, 21)])

        with MessageDB(db_path) as first, MessageDB(db_path) as second:
            first_claim = first.claim_empty_message_repairs(100)
            overlapping_claim = second.claim_empty_message_repairs(100)

        assert first_claim is not None
        assert first_claim.message_ids == tuple(range(20, 0, -1))
        assert overlapping_claim is None

    def test_pages_empty_ids_with_hard_limit_and_wraparound(self, db):
        db.insert_batch([make_msg(msg_id=i, content="") for i in range(1, 131)])
        db.insert_message(**make_msg(msg_id=200, content="already present"))

        first = take_empty_repair_ids(db, 100)
        second = take_empty_repair_ids(db, 100)
        wrapped = take_empty_repair_ids(db, 100)

        assert first == list(range(130, 30, -1))
        assert second == list(range(30, 0, -1))
        assert wrapped == first
        assert 200 not in first + second

    def test_isolates_cursor_by_chat(self, db):
        db.insert_batch([make_msg(chat_id=100, msg_id=i, content="") for i in range(1, 4)])
        db.insert_batch([make_msg(chat_id=200, msg_id=i, content="") for i in range(20, 23)])

        assert take_empty_repair_ids(db, 100, limit=2) == [3, 2]
        assert take_empty_repair_ids(db, 200, limit=2) == [22, 21]
        assert take_empty_repair_ids(db, 100, limit=2) == [1]

    @pytest.mark.parametrize("limit", [0, 101])
    def test_rejects_limits_outside_bounded_page(self, db, limit):
        with pytest.raises(ValueError, match="1.*100"):
            take_empty_repair_ids(db, 100, limit=limit)

    def test_two_connections_claim_non_overlapping_pages(self, tmp_path):
        db_path = tmp_path / "concurrent.db"
        with MessageDB(db_path) as seed:
            seed.insert_batch([make_msg(msg_id=i, content="") for i in range(1, 201)])

        with MessageDB(db_path) as first, MessageDB(db_path) as second:
            first_claim = first.claim_empty_message_repairs(100)
            assert first_claim is not None
            assert second.claim_empty_message_repairs(100) is None
            assert first.finish_empty_message_repair(first_claim, succeeded=True)
            second_claim = second.claim_empty_message_repairs(100)

        assert second_claim is not None
        assert first_claim.message_ids == tuple(range(200, 100, -1))
        assert second_claim.message_ids == tuple(range(100, 0, -1))
        assert set(first_claim.message_ids).isdisjoint(second_claim.message_ids)

    def test_expired_lease_can_be_reclaimed_and_stale_token_cannot_finish(
        self, db, monkeypatch
    ):
        import tg_cli.db as db_mod

        db.insert_batch([make_msg(msg_id=i, content="") for i in range(1, 4)])
        monkeypatch.setattr(db_mod.time, "time", lambda: 100.0)
        old_claim = db.claim_empty_message_repairs(100, lease_seconds=10)
        assert old_claim is not None

        monkeypatch.setattr(db_mod.time, "time", lambda: 111.0)
        new_claim = db.claim_empty_message_repairs(100, lease_seconds=10)
        assert new_claim is not None
        assert new_claim.message_ids == old_claim.message_ids
        assert new_claim.token != old_claim.token

        assert not db.finish_empty_message_repair(old_claim, succeeded=True)
        assert not db.finish_empty_message_repair(old_claim, succeeded=False)
        state = db.conn.execute(
            "SELECT before_msg_id, claim_token FROM message_repair_state WHERE chat_id = 100"
        ).fetchone()
        assert tuple(state) == (None, new_claim.token)
        assert db.finish_empty_message_repair(new_claim, succeeded=True)


# ─────────────────────── search ───────────────────────


class TestSearch:
    def test_search_found(self, db):
        db.insert_message(**make_msg(content="Rust is great"))
        db.insert_message(**make_msg(msg_id=2, content="Python is good"))
        results = db.search("Rust")
        assert len(results) == 1
        assert "Rust" in results[0]["content"]

    def test_search_not_found(self, db):
        db.insert_message(**make_msg(content="Hello"))
        results = db.search("Golang")
        assert len(results) == 0

    def test_search_case_insensitive(self, db):
        db.insert_message(**make_msg(content="Hello World"))
        results = db.search("hello")
        assert len(results) == 1

    def test_search_with_chat_filter(self, db):
        db.insert_message(**make_msg(chat_id=100, content="Web3 job"))
        db.insert_message(**make_msg(chat_id=200, msg_id=2, content="Web3 course"))
        results = db.search("Web3", chat_id=100)
        assert len(results) == 1

    def test_search_with_sender_filter(self, db):
        db.insert_message(**make_msg(msg_id=1, sender_name="Alice", content="Rust job"))
        db.insert_message(**make_msg(msg_id=2, sender_name="Bob", content="Rust course"))
        results = db.search("Rust", sender="Ali")
        assert len(results) == 1
        assert results[0]["sender_name"] == "Alice"

    def test_search_with_hours_filter(self, db):
        db.insert_message(**make_msg(msg_id=1, content="Rust today", hours_ago=1))
        db.insert_message(**make_msg(msg_id=2, content="Rust old", hours_ago=72))
        results = db.search("Rust", hours=24)
        assert len(results) == 1
        assert results[0]["content"] == "Rust today"

    def test_search_limit(self, db):
        for i in range(20):
            db.insert_message(**make_msg(msg_id=i, content=f"test msg {i}"))
        results = db.search("test", limit=5)
        assert len(results) == 5

    def test_search_regex_found(self, db):
        db.insert_message(**make_msg(msg_id=1, content="Rust and Go"))
        db.insert_message(**make_msg(msg_id=2, content="Python only"))
        results = db.search_regex(r"Rust.*Go")
        assert len(results) == 1
        assert results[0]["content"] == "Rust and Go"

    def test_search_regex_with_sender_filter(self, db):
        db.insert_message(**make_msg(msg_id=1, sender_name="Alice", content="Rust remote"))
        db.insert_message(**make_msg(msg_id=2, sender_name="Bob", content="Rust remote"))
        results = db.search_regex(r"rust\s+remote", sender="Ali")
        assert len(results) == 1
        assert results[0]["sender_name"] == "Alice"


# ─────────────────────── get_recent ───────────────────────


class TestGetRecent:
    def test_recent_within_hours(self, db):
        db.insert_message(**make_msg(msg_id=1, hours_ago=1))
        db.insert_message(**make_msg(msg_id=2, hours_ago=48))
        results = db.get_recent(hours=24)
        assert len(results) == 1

    def test_recent_all(self, db):
        db.insert_message(**make_msg(msg_id=1, hours_ago=1))
        db.insert_message(**make_msg(msg_id=2, hours_ago=720))
        results = db.get_recent(hours=None, limit=100)
        assert len(results) == 2

    def test_recent_with_chat_filter(self, db):
        db.insert_message(**make_msg(chat_id=100, msg_id=1))
        db.insert_message(**make_msg(chat_id=200, msg_id=2))
        results = db.get_recent(chat_id=100, hours=24)
        assert len(results) == 1

    def test_recent_with_sender_filter(self, db):
        db.insert_message(**make_msg(msg_id=1, sender_name="Alice"))
        db.insert_message(**make_msg(msg_id=2, sender_name="Bob"))
        results = db.get_recent(sender="Ali", hours=24)
        assert len(results) == 1
        assert results[0]["sender_name"] == "Alice"

    def test_recent_limit_returns_latest_messages(self, db):
        for i in range(5):
            db.insert_message(**make_msg(msg_id=10 + i, content=f"msg {i}", hours_ago=5 - i))
        results = db.get_recent(hours=24, limit=2)
        assert [r["content"] for r in results] == ["msg 3", "msg 4"]


# ─────────────────────── get_chats ───────────────────────


class TestGetChats:
    def test_chats_summary(self, db):
        for i in range(5):
            db.insert_message(**make_msg(chat_id=100, chat_name="GroupA", msg_id=i))
        for i in range(3):
            db.insert_message(**make_msg(chat_id=200, chat_name="GroupB", msg_id=100 + i))

        chats = db.get_chats()
        assert len(chats) == 2
        assert chats[0]["chat_name"] == "GroupA"
        assert chats[0]["msg_count"] == 5
        assert chats[1]["chat_name"] == "GroupB"
        assert chats[1]["msg_count"] == 3


# ─────────────────────── get_last_msg_id ───────────────────────


class TestGetLastMsgId:
    def test_returns_max_id(self, db):
        for i in [10, 20, 15]:
            db.insert_message(**make_msg(msg_id=i))
        assert db.get_last_msg_id(100) == 20

    def test_returns_none_for_empty(self, db):
        assert db.get_last_msg_id(999) is None


# ─────────────────────── get_latest_timestamp ───────────────────────


class TestGetLatestTimestamp:
    def test_latest_timestamp(self, db):
        db.insert_message(**make_msg(msg_id=1, hours_ago=3))
        db.insert_message(**make_msg(msg_id=2, hours_ago=1))
        latest = db.get_latest_timestamp()
        assert latest is not None
        assert latest.endswith("+00:00")

    def test_latest_timestamp_empty(self, db):
        assert db.get_latest_timestamp() is None


# ─────────────────────── resolve_chat_id ───────────────────────


class TestResolveChatId:
    def test_resolve_by_name(self, db):
        db.insert_message(**make_msg(chat_id=100, chat_name="MyGroup"))
        assert db.resolve_chat_id("MyGroup") == 100

    def test_resolve_by_partial_name(self, db):
        db.insert_message(**make_msg(chat_id=100, chat_name="DeJob—Web3招聘"))
        assert db.resolve_chat_id("DeJob") == 100

    def test_resolve_by_numeric_id(self, db):
        db.insert_message(**make_msg(chat_id=1570628112))
        assert db.resolve_chat_id("-1001570628112") == 1570628112

    def test_resolve_unknown(self, db):
        result = db.resolve_chat_id("nonexistent")
        assert result is None

    def test_resolve_ambiguous_returns_none(self, db):
        db.insert_message(**make_msg(chat_id=100, chat_name="Dev Group"))
        db.insert_message(**make_msg(chat_id=200, chat_name="Dev Chat", msg_id=2))
        assert db.resolve_chat_id("Dev") is None

    def test_find_chats_returns_all_partial_matches(self, db):
        db.insert_message(**make_msg(chat_id=100, chat_name="Dev Group"))
        db.insert_message(**make_msg(chat_id=200, chat_name="Dev Chat", msg_id=2))
        matches = db.find_chats("Dev")
        assert len(matches) == 2


# ─────────────────────── delete_chat ───────────────────────


class TestDeleteChat:
    def test_delete(self, db):
        for i in range(5):
            db.insert_message(**make_msg(chat_id=100, msg_id=i))
        db.insert_message(**make_msg(chat_id=200, msg_id=99))

        deleted = db.delete_chat(100)
        assert deleted == 5
        assert db.count() == 1

    def test_delete_nonexistent(self, db):
        deleted = db.delete_chat(999)
        assert deleted == 0


# ─────────────────────── context manager ───────────────────────


class TestContextManager:
    def test_context_manager(self, tmp_path):
        from tg_cli.db import MessageDB

        db_path = tmp_path / "ctx.db"
        with MessageDB(db_path=db_path) as d:
            d.insert_message(**make_msg())
            assert d.count() == 1


# ─────────────────────── top_senders ───────────────────────


class TestTopSenders:
    def test_top_senders(self, db):
        for i in range(5):
            db.insert_message(**make_msg(msg_id=i, sender_id=101, sender_name="Alice"))
        for i in range(3):
            db.insert_message(**make_msg(msg_id=10 + i, sender_id=202, sender_name="Bob"))

        results = db.top_senders()
        assert len(results) == 2
        assert results[0]["sender_name"] == "Alice"
        assert results[0]["msg_count"] == 5

    def test_top_senders_with_chat_filter(self, db):
        db.insert_message(**make_msg(chat_id=100, msg_id=1, sender_id=101, sender_name="Alice"))
        db.insert_message(**make_msg(chat_id=200, msg_id=2, sender_id=202, sender_name="Bob"))
        results = db.top_senders(chat_id=100)
        assert len(results) == 1

    def test_top_senders_with_hours(self, db):
        db.insert_message(**make_msg(msg_id=1, sender_id=101, sender_name="Alice", hours_ago=1))
        db.insert_message(**make_msg(msg_id=2, sender_id=202, sender_name="Bob", hours_ago=48))
        results = db.top_senders(hours=24)
        assert len(results) == 1

    def test_top_senders_limit(self, db):
        for i in range(10):
            db.insert_message(**make_msg(msg_id=i, sender_id=100 + i, sender_name=f"User{i}"))
        results = db.top_senders(limit=3)
        assert len(results) == 3

    def test_top_senders_keeps_same_name_different_ids_separate(self, db):
        db.insert_message(**make_msg(msg_id=1, sender_id=101, sender_name="Alex"))
        db.insert_message(**make_msg(msg_id=2, sender_id=202, sender_name="Alex"))
        results = db.top_senders(limit=10)
        assert len(results) == 2


# ─────────────────────── timeline ───────────────────────


class TestTimeline:
    def test_timeline_by_day(self, db):
        db.insert_message(**make_msg(msg_id=1, hours_ago=0))
        db.insert_message(**make_msg(msg_id=2, hours_ago=1))
        db.insert_message(**make_msg(msg_id=3, hours_ago=25))

        results = db.timeline(granularity="day")
        assert len(results) >= 1
        for r in results:
            assert "period" in r
            assert "msg_count" in r

    def test_timeline_by_hour(self, db):
        db.insert_message(**make_msg(msg_id=1, hours_ago=0))
        db.insert_message(**make_msg(msg_id=2, hours_ago=2))
        results = db.timeline(granularity="hour")
        assert len(results) >= 1

    def test_timeline_with_chat_filter(self, db):
        db.insert_message(**make_msg(chat_id=100, msg_id=1))
        db.insert_message(**make_msg(chat_id=200, msg_id=2))
        results = db.timeline(chat_id=100)
        total = sum(r["msg_count"] for r in results)
        assert total == 1

    def test_timeline_empty(self, db):
        results = db.timeline()
        assert results == []


# ─────────────────────── get_today ───────────────────────


class TestGetToday:
    def test_today_returns_recent(self, db):
        # Message from 1 hour ago should be "today"
        db.insert_message(**make_msg(msg_id=1, hours_ago=1))
        # Message from 48 hours ago should not be "today"
        db.insert_message(**make_msg(msg_id=2, hours_ago=48))
        results = db.get_today()
        assert len(results) == 1

    def test_today_with_chat_filter(self, db):
        db.insert_message(**make_msg(chat_id=100, msg_id=1, hours_ago=1))
        db.insert_message(**make_msg(chat_id=200, msg_id=2, hours_ago=1))
        results = db.get_today(chat_id=100)
        assert len(results) == 1
