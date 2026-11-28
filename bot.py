#!/usr/bin/env python3
from __future__ import annotations

import logging
from uuid import uuid4

import discord
from discord import app_commands
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

from discord_ai_bot.agent import Agent, AgentError, AgentResult
from discord_ai_bot.approvals import (
    AnnouncementApprovalManager,
    AnnouncementApprovalStore,
    AnnouncementApprovalWorkflow,
    AnnouncementState,
    publish_announcement_once,
)
from discord_ai_bot.config import load_settings
from discord_ai_bot.discord_utils import (
    append_sources,
    interaction_key,
    message_key,
    split_discord_message,
    strip_bot_mentions,
)
from discord_ai_bot.indexing import build_index
from discord_ai_bot.memory import ConversationKey, ConversationMemory
from discord_ai_bot.openai_service import OpenAIResponder, OpenAIServiceError
from discord_ai_bot.rag import RAG

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger("discord-ai-bot")

settings = load_settings()
settings.validate_runtime()

intents = discord.Intents.default()
intents.message_content = True


class AssistantClient(discord.Client):
    async def setup_hook(self) -> None:
        settings.agent_state_dir.mkdir(parents=True, exist_ok=True)
        self._checkpoint_context = AsyncSqliteSaver.from_conn_string(
            str(settings.agent_state_dir / "checkpoints.sqlite")
        )
        checkpointer = await self._checkpoint_context.__aenter__()
        self.checkpointer = checkpointer
        agent.set_checkpointer(checkpointer)

        async def publish_announcement(
            channel_id: int, text: str, announcement_id: str
        ) -> int:
            channel = self.get_channel(channel_id)
            if channel is None:
                channel = await self.fetch_channel(channel_id)
            return await publish_announcement_once(
                channel,
                text,
                announcement_id,
                allowed_mentions=discord.AllowedMentions.none(),
            )

        workflow = AnnouncementApprovalWorkflow(checkpointer, publish_announcement)
        self.approvals = AnnouncementApprovalManager(
            self,
            workflow,
            AnnouncementApprovalStore(settings.agent_state_dir / "approvals.sqlite"),
        )
        await self.approvals.recover()

    async def close(self) -> None:
        try:
            await super().close()
        finally:
            checkpoint_context = getattr(self, "_checkpoint_context", None)
            if checkpoint_context is not None:
                await checkpoint_context.__aexit__(None, None, None)
                self._checkpoint_context = None


client = AssistantClient(intents=intents)
tree = app_commands.CommandTree(client)
memory = ConversationMemory(
    max_messages=settings.memory_messages,
    db_path=settings.agent_state_dir / "conversations.sqlite",
)
responder = OpenAIResponder(settings)
rag = RAG(settings)
# agent 會自己決定要查本地知識庫、上網、還是兩個都查。
# 舊的 responder 保留給 /web(強制上網)與 /summarize 使用。
agent = Agent(settings, rag)
startup_checked = False


@client.event
async def on_ready() -> None:
    global startup_checked
    try:
        if not startup_checked:
            startup_checked = True
            await _maybe_build_rag_on_start()
        await tree.sync()
        logger.info("Logged in as %s (ID: %s)", client.user, client.user.id if client.user else "?")
    except Exception:
        logger.exception("Slash commands sync failed")


@tree.command(name="ask", description="向 AI 詢問問題，它會自行決定要查知識庫或網路")
@app_commands.describe(question="你的問題")
async def ask(interaction: discord.Interaction, question: str) -> None:
    await _answer_with_agent(interaction, question)


@tree.command(name="web", description="強制使用網路搜尋回答最新資訊")
@app_commands.describe(question="需要查網路的問題")
async def web(interaction: discord.Interaction, question: str) -> None:
    await _answer_with_openai(interaction, question, force_web=True)


@tree.command(name="rag", description="從本地 docs/RAG 知識庫回答")
@app_commands.describe(query="你的問題")
async def rag_cmd(interaction: discord.Interaction, query: str) -> None:
    await interaction.response.defer(thinking=True)
    key = interaction_key(interaction)
    history = memory.snapshot(key)

    if not rag.ready():
        await interaction.followup.send(
            "RAG 索引尚未建立。請先把文件放到 `./docs`，然後執行：\n`python rag_index.py`"
        )
        return

    try:
        answer = await rag.answer(query, history=history)
    except Exception:
        logger.exception("RAG command failed")
        await interaction.followup.send("RAG 查詢失敗，請稍後再試或查看伺服器 log。")
        return

    memory.add_user(key, query)
    memory.add_assistant(key, answer)
    await _send_interaction_text(interaction, answer)


@tree.command(name="sources", description="查看本地 RAG 最相關來源")
@app_commands.describe(query="要搜尋本地知識庫的問題")
async def sources(interaction: discord.Interaction, query: str) -> None:
    await interaction.response.defer(thinking=True, ephemeral=True)
    if not rag.ready():
        await interaction.followup.send("RAG 索引尚未建立。")
        return
    try:
        hits = await rag.search(query, k=settings.rag_top_k)
    except Exception:
        logger.exception("RAG sources lookup failed")
        await interaction.followup.send("來源查詢失敗。")
        return
    if not hits:
        await interaction.followup.send("沒有找到本地來源。")
        return
    lines = ["Top local sources:"]
    for index, hit in enumerate(hits, start=1):
        path = hit.get("path") or hit.get("source") or hit.get("id")
        question = hit.get("question") or ""
        lines.append(f"{index}. score={hit['score']:.2f} - {path} {question}")
    await interaction.followup.send("\n".join(lines)[: settings.discord_message_limit])


@tree.command(name="summarize", description="摘要你和機器人的近期對話")
async def summarize(interaction: discord.Interaction) -> None:
    await interaction.response.defer(thinking=True, ephemeral=True)
    key = interaction_key(interaction)
    transcript = memory.transcript(key)
    if not transcript:
        await interaction.followup.send("目前沒有可摘要的近期對話。")
        return
    prompt = "請用繁體中文摘要以下對話，列出重點與待辦：\n\n" + transcript
    try:
        result = await responder.answer(prompt, history=[], force_web=False)
    except OpenAIServiceError:
        logger.exception("Summarize failed")
        await interaction.followup.send("摘要失敗，請稍後再試。")
        return
    await _send_interaction_text(interaction, result.text)


@tree.command(name="forget", description="清除你在此頻道的對話記憶")
async def forget(interaction: discord.Interaction) -> None:
    await interaction.response.defer(ephemeral=True, thinking=True)
    key = interaction_key(interaction)
    checkpoint_error = False
    checkpointer = getattr(client, "checkpointer", None)
    for thread_id in memory.checkpoint_threads(key):
        try:
            if checkpointer is not None:
                await checkpointer.adelete_thread(thread_id)
            memory.unregister_checkpoint(key, thread_id)
        except Exception:
            checkpoint_error = True
            logger.exception("Failed to clear agent checkpoint %s", thread_id)
    memory.clear(key)
    response = (
        "已清除對話記憶；部分 Agent 執行 checkpoint 暫時無法清除，請稍後再試。"
        if checkpoint_error
        else "已清除你在此頻道的對話記憶與 Agent 執行 checkpoint。"
    )
    await interaction.followup.send(response, ephemeral=True)


@tree.command(name="announce", description="草擬社群公告，經管理員核准後才發布")
@app_commands.describe(request="描述公告重點；草稿核准前不會發布")
@app_commands.checks.has_permissions(manage_guild=True)
async def announce(interaction: discord.Interaction, request: str) -> None:
    if interaction.guild_id is None or interaction.channel_id is None:
        await interaction.response.send_message(
            "公告草擬只能在伺服器頻道使用。", ephemeral=True
        )
        return

    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        draft_result = await responder.answer(
            "請根據管理員提供的重點，草擬一則清楚、自然的 Discord 社群公告。"
            "只輸出公告正文，不要加入前言、說明或虛構資訊。\n\n"
            f"管理員提供的重點：\n{request}",
            history=[],
            force_web=False,
        )
        draft = draft_result.text.strip()[:1700]
        if not draft:
            await interaction.followup.send("沒有產生公告草稿，請重新描述重點。", ephemeral=True)
            return

        announcement_id = str(uuid4())
        state: AnnouncementState = {
            "announcement_id": announcement_id,
            "guild_id": interaction.guild_id,
            "channel_id": interaction.channel_id,
            "requester_id": interaction.user.id,
            "request": request[:500],
            "draft": draft,
            "approved": None,
            "approver_id": None,
            "published_message_id": None,
        }
        await client.approvals.create(state)
    except Exception:
        logger.exception("Announcement draft workflow failed")
        await interaction.followup.send(
            "草稿流程啟動失敗，請稍後再試或查看伺服器 log。", ephemeral=True
        )
        return

    await interaction.followup.send(
        "草稿已送到目前頻道，核准前不會發布。", ephemeral=True
    )


@announce.error
async def announce_error(
    interaction: discord.Interaction, error: app_commands.AppCommandError
) -> None:
    if isinstance(error, app_commands.MissingPermissions):
        await interaction.response.send_message(
            "這個指令需要 Manage Server 權限。", ephemeral=True
        )
        return
    logger.error("announce command error", exc_info=error)
    if not interaction.response.is_done():
        await interaction.response.send_message("公告草擬失敗。", ephemeral=True)


@tree.command(name="reload_rag", description="重新載入已建立的 RAG 索引")
@app_commands.checks.has_permissions(manage_guild=True)
async def reload_rag(interaction: discord.Interaction) -> None:
    rag.reload()
    status = "已重新載入 RAG 索引。" if rag.ready() else "找不到 RAG 索引，請先執行 `python rag_index.py`。"
    await interaction.response.send_message(status, ephemeral=True)


@reload_rag.error
async def reload_rag_error(interaction: discord.Interaction, error: app_commands.AppCommandError) -> None:
    if isinstance(error, app_commands.MissingPermissions):
        await interaction.response.send_message("這個指令需要 Manage Server 權限。", ephemeral=True)
        return
    logger.error("reload_rag command error", exc_info=error)
    await interaction.response.send_message("重新載入失敗。", ephemeral=True)


@client.event
async def on_message(message: discord.Message) -> None:
    if message.author.bot:
        return

    mentioned = client.user in message.mentions if client.user else False
    if not (isinstance(message.channel, discord.DMChannel) or mentioned):
        return

    question = strip_bot_mentions(message.content, client.user.id if client.user else None)
    if not question:
        await message.reply("嗨，需要我做什麼？可以用 `/ask`、`/rag` 或 `/web` 問我。")
        return

    async with message.channel.typing():
        key = message_key(message)
        history = memory.snapshot(key)
        try:
            result = await _run_agent_for_key(
                question,
                history,
                key,
                f"discord-message-{message.id}",
            )
        except AgentError:
            logger.exception("Agent run failed")
            await message.reply("我剛剛連 OpenAI 時失敗了，請稍後再試。")
            return

        answer = _format_agent_answer(result)
        memory.add_user(key, question)
        memory.add_assistant(key, answer)
        await _send_message_text(message, answer)


def _format_agent_answer(result: AgentResult) -> str:
    """把 agent 的回答加上「它做了什麼」的footer。

    顯示工具呼叫紀錄不只是好看 —— 使用者看得到 agent 的決策過程,
    才能判斷這個答案是根據本地資料還是網路資料而來。
    """
    answer = append_sources(result.text, result.sources)
    if not result.tool_calls:
        return answer

    # 保留呼叫順序但去除重複,讓 footer 精簡
    seen: list[str] = []
    for name in result.tool_calls:
        if name not in seen:
            seen.append(name)

    labels = {
        "search_local_docs": "📚 本地知識庫",
        "web_search": "🌐 網路搜尋",
    }
    used = "、".join(labels.get(name, name) for name in seen)
    return f"{answer}\n\n-# 使用了:{used}"


async def _answer_with_agent(
    interaction: discord.Interaction,
    question: str,
) -> None:
    await interaction.response.defer(thinking=True)
    key = interaction_key(interaction)
    history = memory.snapshot(key)

    try:
        result = await _run_agent_for_key(
            question,
            history,
            key,
            f"discord-interaction-{interaction.id}",
        )
    except AgentError:
        logger.exception("Agent run failed")
        await interaction.followup.send("我剛剛連 OpenAI 時失敗了，請稍後再試。")
        return

    answer = _format_agent_answer(result)
    memory.add_user(key, question)
    memory.add_assistant(key, answer)
    await _send_interaction_text(interaction, answer)


async def _run_agent_for_key(
    question: str,
    history: list[dict[str, str]],
    key: ConversationKey,
    thread_id: str,
):
    memory.register_checkpoint(key, thread_id)
    try:
        return await agent.run(question, history=history, thread_id=thread_id)
    finally:
        checkpointer = getattr(client, "checkpointer", None)
        if checkpointer is None:
            memory.unregister_checkpoint(key, thread_id)
        else:
            try:
                await checkpointer.adelete_thread(thread_id)
            except Exception:
                logger.exception(
                    "Failed to remove completed Agent checkpoint %s", thread_id
                )
            else:
                memory.unregister_checkpoint(key, thread_id)


async def _answer_with_openai(
    interaction: discord.Interaction,
    question: str,
    force_web: bool,
) -> None:
    await interaction.response.defer(thinking=True)
    key = interaction_key(interaction)
    history = memory.snapshot(key)
    try:
        result = await responder.answer(question, history=history, force_web=force_web)
    except OpenAIServiceError:
        logger.exception("OpenAI answer failed")
        await interaction.followup.send("我剛剛連 OpenAI 時失敗了，請稍後再試。")
        return

    answer = append_sources(result.text, result.sources)
    memory.add_user(key, question)
    memory.add_assistant(key, answer)
    await _send_interaction_text(interaction, answer)


async def _send_interaction_text(interaction: discord.Interaction, text: str) -> None:
    for chunk in split_discord_message(text, settings.discord_message_limit):
        await interaction.followup.send(chunk)


async def _send_message_text(message: discord.Message, text: str) -> None:
    chunks = split_discord_message(text, settings.discord_message_limit)
    await message.reply(chunks[0])
    for chunk in chunks[1:]:
        await message.channel.send(chunk)


async def _maybe_build_rag_on_start() -> None:
    if rag.ready() or not settings.auto_build_rag_on_start:
        return
    logger.info("RAG index missing; AUTO_BUILD_RAG_ON_START is enabled")
    count = await build_index(settings)
    rag.reload()
    logger.info("RAG startup build completed with %s records", count)


if __name__ == "__main__":
    client.run(settings.discord_token)
