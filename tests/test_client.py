"""Tests for Telegram client helpers without hitting the network."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timezone

import pytest
from telethon.errors import FloodWaitError
from telethon.tl import types

from tg_cli.client import fetch_history, sync_all


@pytest.mark.asyncio
async def test_connect_uses_telethon_client_defaults(monkeypatch):
    import tg_cli.client as client_mod

    constructed = []

    class FakeTelegramClient:
        def __init__(self, *args, **kwargs):
            constructed.append((args, kwargs))

        async def start(self):
            return self

        async def disconnect(self):
            return None

    monkeypatch.setattr(client_mod, "TelegramClient", FakeTelegramClient)
    monkeypatch.setattr(client_mod, "get_session_path", lambda: "session-path")
    monkeypatch.setattr(client_mod, "get_api_id", lambda: 12345)
    monkeypatch.setattr(client_mod, "get_api_hash", lambda: "api-hash")
    monkeypatch.setattr(client_mod, "is_default_api_id", lambda: False)

    async with client_mod.connect() as client:
        assert isinstance(client, FakeTelegramClient)

    assert constructed == [(('session-path', 12345, 'api-hash'), {})]


@dataclass
class FakeEntity:
    id: int
    title: str


@dataclass
class FakeDialog:
    entity: FakeEntity
    name: str


@dataclass
class FakeSender:
    id: int
    first_name: str = "User"
    last_name: str = ""
    username: str | None = None


@dataclass
class FakeMessage:
    id: int
    sender_id: int
    text: str
    date: datetime
    message: str | None = None
    rich_message: object | None = None
    _sender: object = None

    def __post_init__(self):
        if self._sender is None:
            self._sender = FakeSender(id=self.sender_id)


class FakeClient:
    def __init__(
        self,
        dialogs: list[FakeDialog],
        messages_by_chat: dict[int, list[FakeMessage]],
        exact_responses: list[object] | None = None,
    ):
        self._dialogs = dialogs
        self._messages_by_chat = messages_by_chat
        self._exact_responses = list(exact_responses or [])
        self.exact_calls: list[list[int]] = []

    async def get_entity(self, chat):
        if isinstance(chat, FakeEntity):
            return chat
        for dialog in self._dialogs:
            if chat == dialog.entity.id or chat == dialog.name:
                return dialog.entity
        raise ValueError(f"unknown chat: {chat}")

    async def iter_dialogs(self):
        for dialog in self._dialogs:
            yield dialog

    async def iter_messages(self, entity, limit: int, min_id: int = 0):
        messages = self._messages_by_chat.get(entity.id, [])
        for msg in messages[:limit]:
            if msg.id > min_id:
                yield msg

    async def get_messages(self, entity, *, ids):
        exact_ids = list(ids)
        self.exact_calls.append(exact_ids)
        if self._exact_responses:
            response = self._exact_responses.pop(0)
            if isinstance(response, BaseException):
                raise response
            return response

        messages = {msg.id: msg for msg in self._messages_by_chat.get(entity.id, [])}
        return [messages.get(msg_id) for msg_id in exact_ids]


@pytest.mark.asyncio
async def test_fetch_history_returns_inserted_count(db):
    entity = FakeEntity(id=100, title="Test Group")
    client = FakeClient(
        dialogs=[FakeDialog(entity=entity, name="Test Group")],
        messages_by_chat={
            100: [
                FakeMessage(id=1, sender_id=1, text="old", date=datetime.now(timezone.utc)),
                FakeMessage(id=2, sender_id=1, text="new-1", date=datetime.now(timezone.utc)),
                FakeMessage(id=3, sender_id=1, text="new-2", date=datetime.now(timezone.utc)),
            ]
        },
    )

    db.insert_message(
        chat_id=100,
        chat_name="Test Group",
        msg_id=1,
        sender_id=1,
        sender_name="Alice",
        content="old",
        timestamp=datetime.now(timezone.utc),
    )

    inserted = await fetch_history(client, 100, db=db, limit=10, batch_delay=0)
    assert inserted == 2


@pytest.mark.asyncio
async def test_fetch_history_extracts_rich_message_content(db):
    entity = FakeEntity(id=100, title="Test Group")
    rich_message = types.RichMessage(
        blocks=[
            types.PageBlockHeading2(types.TextPlain("🔔 充提变化｜OKX")),
            types.PageBlockTable(
                title=types.TextEmpty(),
                rows=[
                    types.PageTableRow(
                        [
                            types.PageTableCell(text=types.TextPlain("项目")),
                            types.PageTableCell(text=types.TextPlain("内容")),
                        ]
                    ),
                    types.PageTableRow(
                        [
                            types.PageTableCell(text=types.TextPlain("币种")),
                            types.PageTableCell(text=types.TextBold(types.TextPlain("OKSOL"))),
                        ]
                    ),
                ],
            ),
            types.PageBlockHeading3(types.TextPlain("行情")),
            types.PageBlockParagraph(types.TextPlain("行情请求超时")),
        ],
        photos=[],
        documents=[],
    )
    client = FakeClient(
        dialogs=[FakeDialog(entity=entity, name="Test Group")],
        messages_by_chat={
            100: [
                FakeMessage(
                    id=1,
                    sender_id=1,
                    text="",
                    message="",
                    rich_message=rich_message,
                    date=datetime.now(timezone.utc),
                )
            ]
        },
    )

    inserted = await fetch_history(client, 100, db=db, limit=10, batch_delay=0)

    assert inserted == 1
    assert db.get_recent(chat_id=100, hours=None, limit=1)[0]["content"] == (
        "🔔 充提变化｜OKX\n项目 | 内容\n币种 | OKSOL\n行情\n行情请求超时"
    )


@pytest.mark.asyncio
async def test_incremental_fetch_repairs_one_empty_page_without_counting_it_as_new(db):
    entity = FakeEntity(id=100, title="Test Group")
    now = datetime.now(timezone.utc)
    db.insert_message(
        chat_id=100,
        chat_name="Test Group",
        msg_id=1,
        sender_id=1,
        sender_name="Alice",
        content="",
        timestamp=now,
    )
    db.insert_message(
        chat_id=100,
        chat_name="Test Group",
        msg_id=10,
        sender_id=1,
        sender_name="Alice",
        content="existing",
        timestamp=now,
    )
    client = FakeClient(
        dialogs=[FakeDialog(entity=entity, name="Test Group")],
        messages_by_chat={100: [FakeMessage(id=1, sender_id=1, text="repaired", date=now)]},
    )

    new_count = await fetch_history(client, entity, db=db, min_id=10, batch_delay=0)

    assert new_count == 0
    assert client.exact_calls == [[1]]
    contents = {row["msg_id"]: row["content"] for row in db.get_recent(100, hours=None)}
    assert contents[1] == "repaired"


@pytest.mark.asyncio
async def test_incremental_fetch_preserves_new_count_when_repair_also_changes_a_row(db):
    entity = FakeEntity(id=100, title="Test Group")
    now = datetime.now(timezone.utc)
    db.insert_message(
        chat_id=100,
        chat_name="Test Group",
        msg_id=1,
        sender_id=1,
        sender_name="Alice",
        content="",
        timestamp=now,
    )
    db.insert_message(
        chat_id=100,
        chat_name="Test Group",
        msg_id=10,
        sender_id=1,
        sender_name="Alice",
        content="existing",
        timestamp=now,
    )
    client = FakeClient(
        dialogs=[FakeDialog(entity=entity, name="Test Group")],
        messages_by_chat={
            100: [
                FakeMessage(id=11, sender_id=1, text="new", date=now),
                FakeMessage(id=1, sender_id=1, text="repaired", date=now),
            ]
        },
    )

    new_count = await fetch_history(client, entity, db=db, min_id=10, batch_delay=0)

    assert new_count == 1
    assert db.count(chat_id=100) == 3
    contents = {
        row["msg_id"]: row["content"] for row in db.get_recent(chat_id=100, hours=None, limit=10)
    }
    assert contents == {1: "repaired", 10: "existing", 11: "new"}


@pytest.mark.asyncio
async def test_repair_flood_wait_preserves_new_count(db, monkeypatch):
    entity = FakeEntity(id=100, title="Test Group")
    now = datetime.now(timezone.utc)
    db.insert_message(
        chat_id=100,
        chat_name="Test Group",
        msg_id=1,
        sender_id=1,
        sender_name="Alice",
        content="",
        timestamp=now,
    )
    db.insert_message(
        chat_id=100,
        chat_name="Test Group",
        msg_id=10,
        sender_id=1,
        sender_name="Alice",
        content="existing",
        timestamp=now,
    )
    client = FakeClient(
        dialogs=[FakeDialog(entity=entity, name="Test Group")],
        messages_by_chat={100: [FakeMessage(id=11, sender_id=1, text="new", date=now)]},
        exact_responses=[FloodWaitError(None, capture=1)],
    )
    waits = []

    async def record_wait(delay):
        waits.append(delay)

    monkeypatch.setattr("tg_cli.client.asyncio.sleep", record_wait)
    monkeypatch.setattr("tg_cli.client.random.uniform", lambda _start, _end: 0)

    new_count = await fetch_history(client, entity, db=db, min_id=10, batch_delay=0)

    assert new_count == 1
    assert client.exact_calls == [[1]]
    assert waits == [1]
    contents = {row["msg_id"]: row["content"] for row in db.get_recent(100, hours=None)}
    assert contents[1] == ""


@pytest.mark.asyncio
async def test_repair_transport_error_preserves_new_count(db, caplog):
    entity = FakeEntity(id=100, title="Test Group")
    now = datetime.now(timezone.utc)
    db.insert_message(
        chat_id=100,
        chat_name="Test Group",
        msg_id=1,
        sender_id=1,
        sender_name="Alice",
        content="",
        timestamp=now,
    )
    db.insert_message(
        chat_id=100,
        chat_name="Test Group",
        msg_id=10,
        sender_id=1,
        sender_name="Alice",
        content="existing",
        timestamp=now,
    )
    client = FakeClient(
        dialogs=[FakeDialog(entity=entity, name="Test Group")],
        messages_by_chat={100: [FakeMessage(id=11, sender_id=1, text="new", date=now)]},
        exact_responses=[OSError("transport unavailable")],
    )
    caplog.set_level(logging.WARNING, logger="tg_cli.client")

    new_count = await fetch_history(client, entity, db=db, min_id=10, batch_delay=0)

    assert new_count == 1
    assert client.exact_calls == [[1]]
    assert "repair failed" in caplog.text
    contents = {row["msg_id"]: row["content"] for row in db.get_recent(100, hours=None)}
    assert contents[1] == ""


@pytest.mark.asyncio
async def test_repair_transport_error_retries_same_page_on_next_fetch(db, caplog):
    entity = FakeEntity(id=100, title="Test Group")
    now = datetime.now(timezone.utc)
    db.insert_batch(
        [
            dict(
                chat_id=100,
                chat_name="Test Group",
                msg_id=msg_id,
                sender_id=1,
                sender_name="Alice",
                content="",
                timestamp=now,
            )
            for msg_id in range(1, 121)
        ]
    )
    db.insert_message(
        chat_id=100,
        chat_name="Test Group",
        msg_id=200,
        sender_id=1,
        sender_name="Alice",
        content="existing",
        timestamp=now,
    )
    client = FakeClient(
        dialogs=[FakeDialog(entity=entity, name="Test Group")],
        messages_by_chat={100: []},
        exact_responses=[OSError("transport unavailable"), [None] * 100],
    )
    caplog.set_level(logging.WARNING, logger="tg_cli.client")

    await fetch_history(client, entity, db=db, min_id=200, batch_delay=0)
    await fetch_history(client, entity, db=db, min_id=200, batch_delay=0)

    expected_page = list(range(120, 20, -1))
    assert client.exact_calls == [expected_page, expected_page]


@pytest.mark.asyncio
async def test_repair_database_error_retries_same_page_on_next_fetch(db, caplog):
    entity = FakeEntity(id=100, title="Test Group")
    now = datetime.now(timezone.utc)
    db.insert_batch(
        [
            dict(
                chat_id=100,
                chat_name="Test Group",
                msg_id=msg_id,
                sender_id=1,
                sender_name="Alice",
                content="",
                timestamp=now,
            )
            for msg_id in range(1, 121)
        ]
    )
    repaired_page = [
        FakeMessage(id=msg_id, sender_id=1, text=f"repaired-{msg_id}", date=now)
        for msg_id in range(120, 20, -1)
    ]
    client = FakeClient(
        dialogs=[FakeDialog(entity=entity, name="Test Group")],
        messages_by_chat={100: []},
        exact_responses=[repaired_page, repaired_page],
    )
    db.conn.execute(
        """CREATE TRIGGER fail_repair_write BEFORE UPDATE ON messages
           BEGIN SELECT RAISE(ABORT, 'simulated write failure'); END"""
    )
    db.conn.commit()
    caplog.set_level(logging.WARNING, logger="tg_cli.client")

    await fetch_history(client, entity, db=db, min_id=200, batch_delay=0)
    await fetch_history(client, entity, db=db, min_id=200, batch_delay=0)

    expected_page = list(range(120, 20, -1))
    assert client.exact_calls == [expected_page, expected_page]
    assert "repair failed" in caplog.text


@pytest.mark.asyncio
async def test_empty_exact_results_advance_to_older_repair_page(db):
    entity = FakeEntity(id=100, title="Test Group")
    now = datetime.now(timezone.utc)
    db.insert_batch(
        [
            dict(
                chat_id=100,
                chat_name="Test Group",
                msg_id=msg_id,
                sender_id=1,
                sender_name="Alice",
                content="",
                timestamp=now,
            )
            for msg_id in range(1, 121)
        ]
    )
    older_messages = [
        FakeMessage(id=msg_id, sender_id=1, text=f"repaired-{msg_id}", date=now)
        for msg_id in range(20, 0, -1)
    ]
    client = FakeClient(
        dialogs=[FakeDialog(entity=entity, name="Test Group")],
        messages_by_chat={100: []},
        exact_responses=[
            [None, types.MessageEmpty(id=119, peer_id=types.PeerChannel(100))] + [None] * 98,
            older_messages,
        ],
    )

    first_count = await fetch_history(client, entity, db=db, min_id=120, batch_delay=0)
    second_count = await fetch_history(client, entity, db=db, min_id=120, batch_delay=0)

    assert first_count == 0
    assert second_count == 0
    assert client.exact_calls == [list(range(120, 20, -1)), list(range(20, 0, -1))]
    contents = {
        row["msg_id"]: row["content"] for row in db.get_recent(chat_id=100, hours=None, limit=120)
    }
    assert contents[1] == "repaired-1"


@pytest.mark.asyncio
async def test_incremental_fetch_without_empty_rows_skips_exact_request(db):
    entity = FakeEntity(id=100, title="Test Group")
    now = datetime.now(timezone.utc)
    db.insert_message(
        chat_id=100,
        chat_name="Test Group",
        msg_id=10,
        sender_id=1,
        sender_name="Alice",
        content="existing",
        timestamp=now,
    )
    client = FakeClient(
        dialogs=[FakeDialog(entity=entity, name="Test Group")],
        messages_by_chat={100: []},
    )

    new_count = await fetch_history(client, entity, db=db, min_id=10, batch_delay=0)

    assert new_count == 0
    assert client.exact_calls == []


@pytest.mark.asyncio
async def test_sync_all_discovers_dialogs_from_client(db):
    dialogs = [
        FakeDialog(entity=FakeEntity(id=100, title="Group A"), name="Group A"),
        FakeDialog(entity=FakeEntity(id=200, title="Group B"), name="Group B"),
    ]
    client = FakeClient(
        dialogs=dialogs,
        messages_by_chat={
            100: [FakeMessage(id=1, sender_id=1, text="hello", date=datetime.now(timezone.utc))],
            200: [FakeMessage(id=1, sender_id=2, text="world", date=datetime.now(timezone.utc))],
        },
    )

    results = await sync_all(client, db, limit_per_chat=10, delay=0)
    assert results == {"Group A": 1, "Group B": 1}
    assert db.count() == 2


@pytest.mark.asyncio
async def test_sync_all_max_chats_limits_synced_dialogs(db):
    dialogs = [
        FakeDialog(entity=FakeEntity(id=100, title="Group A"), name="Group A"),
        FakeDialog(entity=FakeEntity(id=200, title="Group B"), name="Group B"),
        FakeDialog(entity=FakeEntity(id=300, title="Group C"), name="Group C"),
    ]
    client = FakeClient(
        dialogs=dialogs,
        messages_by_chat={
            100: [FakeMessage(id=1, sender_id=1, text="hello", date=datetime.now(timezone.utc))],
            200: [FakeMessage(id=1, sender_id=2, text="world", date=datetime.now(timezone.utc))],
            300: [FakeMessage(id=1, sender_id=3, text="bye", date=datetime.now(timezone.utc))],
        },
    )

    results = await sync_all(client, db, limit_per_chat=10, delay=0, max_chats=1)
    assert len(results) == 1
    assert db.count() == 1


@pytest.mark.asyncio
async def test_connect_uses_default_credentials_when_env_unset(monkeypatch):
    """When TG_API_ID/TG_API_HASH are not set, connect() should use Telegram Desktop defaults."""
    monkeypatch.delenv("TG_API_ID", raising=False)
    monkeypatch.delenv("TG_API_HASH", raising=False)

    from tg_cli.config import get_api_hash, get_api_id

    api_id = get_api_id()
    api_hash = get_api_hash()
    # Defaults should be set (Telegram Desktop credentials)
    assert api_id is not None
    assert api_hash is not None
    assert isinstance(api_id, int)
    assert len(api_hash) > 0
