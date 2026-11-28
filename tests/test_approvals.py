from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

from discord_ai_bot.approvals import (
    AnnouncementApprovalManager,
    AnnouncementApprovalStore,
    AnnouncementApprovalWorkflow,
    AnnouncementState,
    publish_announcement_once,
)


def approval_state(announcement_id: str = "approval-123") -> AnnouncementState:
    return {
        "announcement_id": announcement_id,
        "guild_id": 10,
        "channel_id": 20,
        "requester_id": 30,
        "request": "週末活動延後",
        "draft": "週末活動將延後舉行。",
        "approved": None,
        "approver_id": None,
        "published_message_id": None,
    }


@pytest.mark.asyncio
async def test_announcement_waits_for_approval_then_publishes() -> None:
    published: list[tuple[int, str]] = []

    async def publish(channel_id: int, text: str, announcement_id: str) -> int:
        published.append((channel_id, text))
        return 987

    with TemporaryDirectory() as directory:
        checkpoint_path = str(Path(directory) / "checkpoints.sqlite")
        async with AsyncSqliteSaver.from_conn_string(checkpoint_path) as checkpointer:
            workflow = AnnouncementApprovalWorkflow(checkpointer, publish)
            paused = await workflow.start(approval_state())
            assert paused["__interrupt__"]
            assert published == []

        # Re-open the database, like the bot does after a restart, and resume the same run.
        async with AsyncSqliteSaver.from_conn_string(checkpoint_path) as checkpointer:
            workflow = AnnouncementApprovalWorkflow(checkpointer, publish)
            finished = await workflow.resume(
                "approval-123", {"approved": True, "approver_id": 99}
            )

    assert published == [(20, "週末活動將延後舉行。")]
    assert finished["published_message_id"] == 987
    assert finished["approver_id"] == 99


@pytest.mark.asyncio
async def test_rejected_announcement_never_publishes() -> None:
    published: list[str] = []

    async def publish(channel_id: int, text: str, announcement_id: str) -> int:
        published.append(text)
        return 123

    async with AsyncSqliteSaver.from_conn_string(":memory:") as checkpointer:
        workflow = AnnouncementApprovalWorkflow(checkpointer, publish)
        await workflow.start(approval_state("approval-reject"))
        finished = await workflow.resume(
            "approval-reject", {"approved": False, "approver_id": 99}
        )

    assert published == []
    assert finished["approved"] is False
    assert finished["published_message_id"] is None


def test_approval_store_allows_one_decision_and_restores_pending_record() -> None:
    with TemporaryDirectory() as directory:
        store = AnnouncementApprovalStore(Path(directory) / "approvals.sqlite")
        state = approval_state("approval-ledger")
        store.create(state)

        assert store.decide("approval-ledger", "approved", 99)
        assert not store.decide("approval-ledger", "rejected", 88)
        record = store.get("approval-ledger")
        assert record is not None
        assert record["decision"] == "approved"
        assert record["approver_id"] == 99
        assert store.open_records() == [record]

        store.finish("approval-ledger", "published")
        assert store.open_records() == []
        finished = store.get("approval-ledger")
        assert finished is not None
        assert finished["draft"] == ""


@pytest.mark.asyncio
async def test_manager_restores_persistent_view_and_processes_one_approval() -> None:
    class FakeMessage:
        def __init__(self, message_id: int):
            self.id = message_id
            self.edits: list[dict] = []

        async def edit(self, **kwargs):
            self.edits.append(kwargs)

    class FakeChannel:
        def __init__(self):
            self.messages: dict[int, FakeMessage] = {}

        async def send(self, content, **kwargs):
            message = FakeMessage(555)
            message.content = content
            message.view = kwargs["view"]
            self.messages[message.id] = message
            return message

        async def fetch_message(self, message_id):
            return self.messages[message_id]

        async def history(self, limit):
            for message in self.messages.values():
                yield message

    class FakeClient:
        def __init__(self):
            self.channel = FakeChannel()
            self.restored_views = []

        def get_channel(self, channel_id):
            return self.channel

        def add_view(self, view, message_id=None):
            self.restored_views.append((view, message_id))

    published: list[str] = []

    async def publish(channel_id: int, text: str, announcement_id: str) -> int:
        published.append(text)
        return 777

    with TemporaryDirectory() as directory:
        store = AnnouncementApprovalStore(Path(directory) / "approvals.sqlite")
        async with AsyncSqliteSaver.from_conn_string(":memory:") as checkpointer:
            workflow = AnnouncementApprovalWorkflow(checkpointer, publish)
            client = FakeClient()
            manager = AnnouncementApprovalManager(client, workflow, store)
            record = await manager.create(approval_state("approval-view"))

            restarted_manager = AnnouncementApprovalManager(client, workflow, store)
            await restarted_manager.recover()
            assert client.restored_views
            view, restored_message_id = client.restored_views[0]
            assert restored_message_id == record["card_message_id"]
            assert view.is_persistent()

            status = await manager.decide("approval-view", True, 99)
            duplicate = await manager.decide("approval-view", False, 88)

    assert status == "published"
    assert duplicate == "already_handled"
    assert published == ["週末活動將延後舉行。"]


@pytest.mark.asyncio
async def test_approved_publish_can_resume_after_temporary_channel_failure() -> None:
    attempts = 0

    async def publish(channel_id: int, text: str, announcement_id: str) -> int:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("temporary Discord outage")
        return 777

    class FakeClient:
        def get_channel(self, channel_id):
            return None

        async def fetch_channel(self, channel_id):
            raise AssertionError("The approval manager does not send in this test")

    with TemporaryDirectory() as directory:
        store = AnnouncementApprovalStore(Path(directory) / "approvals.sqlite")
        async with AsyncSqliteSaver.from_conn_string(":memory:") as checkpointer:
            workflow = AnnouncementApprovalWorkflow(checkpointer, publish)
            await workflow.start(approval_state("approval-retry-publish"))
            store.create(approval_state("approval-retry-publish"))
            manager = AnnouncementApprovalManager(FakeClient(), workflow, store)

            with pytest.raises(RuntimeError):
                await manager.decide("approval-retry-publish", True, 99)
            status = await manager.decide("approval-retry-publish", True, 99)

    assert status == "published"
    assert attempts == 2


@pytest.mark.asyncio
async def test_publish_reuses_existing_delivery_marker_after_checkpoint_gap() -> None:
    marker = "\u2063announcement:stable-id\u2063"

    class FakeChannel:
        def __init__(self, history):
            self._history = history
            self.sent = []

        async def history(self, limit):
            for message in self._history:
                yield message

        async def send(self, content, **kwargs):
            self.sent.append((content, kwargs))
            return type("Message", (), {"id": 456})()

    existing = type("Message", (), {"id": 123, "content": f"公告內容\n{marker}"})()
    channel = FakeChannel([existing])
    message_id = await publish_announcement_once(
        channel, "公告內容", "stable-id", allowed_mentions=None
    )

    assert message_id == 123
    assert channel.sent == []
