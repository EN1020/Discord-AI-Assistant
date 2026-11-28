"""Durable, human-approved Discord announcement workflow."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, TypedDict

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

logger = logging.getLogger(__name__)


async def publish_announcement_once(
    channel: Any,
    text: str,
    announcement_id: str,
    allowed_mentions: Any,
) -> int:
    """Find a prior delivery before sending again after a checkpoint/restart gap."""
    marker = f"\u2063announcement:{announcement_id}\u2063"
    async for message in channel.history(limit=500):
        if marker in message.content:
            return message.id
    message = await channel.send(
        f"{text}\n{marker}", allowed_mentions=allowed_mentions
    )
    return message.id


class AnnouncementState(TypedDict):
    announcement_id: str
    guild_id: int
    channel_id: int
    requester_id: int
    request: str
    draft: str
    approved: bool | None
    approver_id: int | None
    published_message_id: int | None


class ApprovalRecord(TypedDict):
    announcement_id: str
    guild_id: int
    channel_id: int
    requester_id: int
    request: str
    draft: str
    card_message_id: int | None
    decision: str | None
    approver_id: int | None
    status: str


class AnnouncementApprovalStore:
    """Small SQLite ledger for persistent Discord approval cards and decisions."""

    def __init__(self, db_path: Path):
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as connection:
            connection.execute(
                """CREATE TABLE IF NOT EXISTS announcement_approvals (
                    announcement_id TEXT PRIMARY KEY,
                    guild_id INTEGER NOT NULL,
                    channel_id INTEGER NOT NULL,
                    requester_id INTEGER NOT NULL,
                    request TEXT NOT NULL,
                    draft TEXT NOT NULL,
                    card_message_id INTEGER,
                    decision TEXT CHECK(decision IN ('approved', 'rejected')),
                    approver_id INTEGER,
                    status TEXT NOT NULL DEFAULT 'pending',
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                )"""
            )

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(self.db_path, timeout=10)
        connection.row_factory = sqlite3.Row
        try:
            yield connection
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def create(self, state: AnnouncementState) -> None:
        with self._connect() as connection:
            connection.execute(
                """INSERT INTO announcement_approvals
                (announcement_id, guild_id, channel_id, requester_id, request, draft)
                VALUES (?, ?, ?, ?, ?, ?)""",
                (
                    state["announcement_id"],
                    state["guild_id"],
                    state["channel_id"],
                    state["requester_id"],
                    state["request"],
                    state["draft"],
                ),
            )

    def set_card_message(self, announcement_id: str, message_id: int) -> None:
        with self._connect() as connection:
            connection.execute(
                "UPDATE announcement_approvals SET card_message_id = ? "
                "WHERE announcement_id = ? AND status = 'pending'",
                (message_id, announcement_id),
            )

    def get(self, announcement_id: str) -> ApprovalRecord | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM announcement_approvals WHERE announcement_id = ?",
                (announcement_id,),
            ).fetchone()
        return self._as_record(row) if row else None

    def open_records(self) -> list[ApprovalRecord]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM announcement_approvals "
                "WHERE status IN ('pending', 'approved') ORDER BY created_at"
            ).fetchall()
        return [self._as_record(row) for row in rows]

    def decide(self, announcement_id: str, decision: str, approver_id: int) -> bool:
        if decision not in {"approved", "rejected"}:
            raise ValueError("decision must be approved or rejected")
        with self._connect() as connection:
            cursor = connection.execute(
                """UPDATE announcement_approvals
                SET decision = ?, approver_id = ?
                WHERE announcement_id = ? AND status = 'pending' AND decision IS NULL""",
                (decision, approver_id, announcement_id),
            )
            return cursor.rowcount == 1

    def finish(self, announcement_id: str, status: str) -> None:
        if status not in {"published", "rejected", "failed"}:
            raise ValueError("unsupported final approval status")
        with self._connect() as connection:
            connection.execute(
                "UPDATE announcement_approvals SET status = ?, request = '', draft = '' "
                "WHERE announcement_id = ?",
                (status, announcement_id),
            )

    @staticmethod
    def _as_record(row: sqlite3.Row) -> ApprovalRecord:
        return {
            "announcement_id": row["announcement_id"],
            "guild_id": row["guild_id"],
            "channel_id": row["channel_id"],
            "requester_id": row["requester_id"],
            "request": row["request"],
            "draft": row["draft"],
            "card_message_id": row["card_message_id"],
            "decision": row["decision"],
            "approver_id": row["approver_id"],
            "status": row["status"],
        }


class AnnouncementApprovalWorkflow:
    """Pause a draft at human review and publish only after approval."""

    def __init__(
        self,
        checkpointer: BaseCheckpointSaver,
        publish: Any,
    ):
        self.checkpointer = checkpointer
        self.publish = publish
        builder = StateGraph(AnnouncementState)
        builder.add_node("human_review", self._human_review)
        builder.add_node("publish", self._publish)
        builder.add_edge(START, "human_review")
        builder.add_conditional_edges(
            "human_review",
            lambda state: "publish" if state["approved"] else "end",
            {"publish": "publish", "end": END},
        )
        builder.add_edge("publish", END)
        self.graph = builder.compile(checkpointer=checkpointer)

    async def start(self, state: AnnouncementState) -> dict[str, Any]:
        return await self.graph.ainvoke(state, self._config(state["announcement_id"]))

    async def resume(self, announcement_id: str, decision: dict[str, Any]) -> dict[str, Any]:
        config = self._config(announcement_id)
        snapshot = await self.graph.aget_state(config)
        has_interrupt = any(task.interrupts for task in snapshot.tasks)
        if has_interrupt:
            return await self.graph.ainvoke(Command(resume=decision), config)
        if snapshot.next:
            return await self.graph.ainvoke(None, config)
        return dict(snapshot.values)

    async def state(self, announcement_id: str):
        return await self.graph.aget_state(self._config(announcement_id))

    async def delete_state(self, announcement_id: str) -> None:
        await self.checkpointer.adelete_thread(announcement_id)

    async def _human_review(self, state: AnnouncementState) -> dict[str, Any]:
        decision = interrupt(
            {
                "announcement_id": state["announcement_id"],
                "draft": state["draft"],
                "requester_id": state["requester_id"],
            }
        )
        return {
            "approved": bool(decision.get("approved")),
            "approver_id": int(decision["approver_id"]),
        }

    async def _publish(self, state: AnnouncementState) -> dict[str, Any]:
        message_id = await self.publish(
            state["channel_id"], state["draft"], state["announcement_id"]
        )
        return {"published_message_id": int(message_id)}

    @staticmethod
    def _config(announcement_id: str) -> dict[str, Any]:
        return {"configurable": {"thread_id": announcement_id}}


class AnnouncementApprovalManager:
    """Coordinate durable approval records, graph resumes, and Discord cards."""

    def __init__(self, client: Any, workflow: AnnouncementApprovalWorkflow, store: AnnouncementApprovalStore):
        self.client = client
        self.workflow = workflow
        self.store = store
        self._locks: dict[str, asyncio.Lock] = {}

    async def create(self, state: AnnouncementState) -> ApprovalRecord:
        await self.workflow.start(state)
        self.store.create(state)
        record = self.store.get(state["announcement_id"])
        assert record is not None
        return await self._ensure_card(record)

    async def recover(self) -> None:
        for record in self.store.open_records():
            try:
                if record["decision"]:
                    await self._finish_decision(record)
                else:
                    await self._ensure_card(record)
            except Exception:
                logger.exception(
                    "Failed to restore announcement approval %s",
                    record["announcement_id"],
                )

    async def decide(self, announcement_id: str, approved: bool, approver_id: int) -> str:
        decision = "approved" if approved else "rejected"
        lock = self._locks.setdefault(announcement_id, asyncio.Lock())
        async with lock:
            if not self.store.decide(announcement_id, decision, approver_id):
                record = self.store.get(announcement_id)
                if (
                    record is None
                    or record["decision"] is None
                    or record["status"] != "pending"
                ):
                    return "already_handled"
            else:
                record = self.store.get(announcement_id)
            assert record is not None
            await self._finish_decision(record)
            updated = self.store.get(announcement_id)
            return updated["status"] if updated is not None else "failed"

    async def _finish_decision(self, record: ApprovalRecord) -> None:
        state = await self.workflow.resume(
            record["announcement_id"],
            {
                "approved": record["decision"] == "approved",
                "approver_id": record["approver_id"],
            },
        )
        status = "published" if state.get("published_message_id") else "rejected"
        self.store.finish(record["announcement_id"], status)
        await self._update_card(record, status)
        try:
            await self.workflow.delete_state(record["announcement_id"])
        except Exception:
            logger.exception(
                "Failed to remove completed announcement checkpoint %s",
                record["announcement_id"],
            )

    async def _ensure_card(self, record: ApprovalRecord) -> ApprovalRecord:
        view = self._view(record["announcement_id"])
        if record["card_message_id"]:
            self.client.add_view(view, message_id=record["card_message_id"])
            return record
        channel = await self._channel(record["channel_id"])
        marker = f"\u2063approval-card:{record['announcement_id']}\u2063"
        async for existing in channel.history(limit=500):
            if marker in existing.content:
                self.store.set_card_message(record["announcement_id"], existing.id)
                self.client.add_view(view, message_id=existing.id)
                return self.store.get(record["announcement_id"])  # type: ignore[return-value]
        message = await channel.send(
            self._card_text(record),
            view=view,
            allowed_mentions=self._allowed_mentions_none(),
        )
        self.store.set_card_message(record["announcement_id"], message.id)
        return self.store.get(record["announcement_id"])  # type: ignore[return-value]

    async def _update_card(self, record: ApprovalRecord, status: str) -> None:
        if not record["card_message_id"]:
            return
        try:
            channel = await self._channel(record["channel_id"])
            message = await channel.fetch_message(record["card_message_id"])
            if status == "published":
                content = f"✅ 公告已由 <@{record['approver_id']}> 核准並發布。\n\n{record['draft']}"
            else:
                content = f"❌ 公告草稿已由 <@{record['approver_id']}> 拒絕。\n\n{record['draft']}"
            await message.edit(content=content, view=None, allowed_mentions=self._allowed_mentions_none())
        except Exception:
            # The action and its result are already durable; an unavailable preview card
            # must not roll back a published announcement or an explicit rejection.
            logger.exception(
                "Failed to update announcement approval card %s",
                record["announcement_id"],
            )

    async def _channel(self, channel_id: int):
        channel = self.client.get_channel(channel_id)
        if channel is None:
            channel = await self.client.fetch_channel(channel_id)
        return channel

    def _view(self, announcement_id: str):
        import discord

        manager = self
        view = discord.ui.View(timeout=None)

        async def decide(interaction, approved: bool) -> None:
            record = self.store.get(announcement_id)
            if (
                record is None
                or interaction.guild_id is None
                or interaction.guild_id != record["guild_id"]
                or not interaction.user.guild_permissions.manage_guild
            ):
                await interaction.response.send_message(
                    "只有此伺服器的管理員可以審核公告。", ephemeral=True
                )
                return
            await interaction.response.defer(ephemeral=True)
            try:
                status = await manager.decide(
                    announcement_id, approved, interaction.user.id
                )
            except Exception:
                await interaction.followup.send(
                    "審核已記錄，但流程暫時無法完成；系統會在重啟後恢復。",
                    ephemeral=True,
                )
                raise
            message = "公告已發布。" if status == "published" else (
                "草稿已拒絕。" if status == "rejected" else "這個草稿已經處理過。"
            )
            await interaction.followup.send(message, ephemeral=True)

        approve = discord.ui.Button(
            label="核准並發布",
            style=discord.ButtonStyle.success,
            custom_id=f"announcement:approve:{announcement_id}",
        )
        reject = discord.ui.Button(
            label="拒絕",
            style=discord.ButtonStyle.danger,
            custom_id=f"announcement:reject:{announcement_id}",
        )
        approve.callback = lambda interaction: decide(interaction, True)
        reject.callback = lambda interaction: decide(interaction, False)
        view.add_item(approve)
        view.add_item(reject)
        return view

    @staticmethod
    def _card_text(record: ApprovalRecord) -> str:
        return (
            f"📝 **公告草稿：尚未發布**\n"
            f"提出者：<@{record['requester_id']}>\n"
            "\n"
            f"{record['draft']}\n\n"
            "請由伺服器管理員核准或拒絕。\n"
            f"\u2063approval-card:{record['announcement_id']}\u2063"
        )

    @staticmethod
    def _allowed_mentions_none():
        import discord

        return discord.AllowedMentions.none()
