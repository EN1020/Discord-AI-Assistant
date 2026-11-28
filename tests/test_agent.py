"""Agent loop 與工具的單元測試。

這裡用假的 OpenAI client,所以測試不會呼叫 API、不花錢、也不需要網路。
重點測的是「迴圈的控制流程」—— 什麼時候該繼續、什麼時候該停、
工具失敗時會不會炸掉 —— 這些是確定性的邏輯,必須每次都正確。
模型回答的品質是機率性的,不適合寫成斷言。
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from discord_ai_bot.agent import Agent, AgentError, TransientAgentError
from discord_ai_bot.agent_tools import AgentToolbox
from discord_ai_bot.config import Settings


# ----------------------------------------------------------------------
# 測試替身
# ----------------------------------------------------------------------
def make_settings(**overrides) -> Settings:
    base = dict(
        discord_token="fake",
        openai_api_key="fake",
        chat_model="gpt-4o-mini",
        web_model="gpt-4o-mini",
        embed_model="text-embedding-3-small",
        system_prompt="You are a helpful assistant.",
        docs_dir=Path("./docs"),
        index_dir=Path("./rag_store"),
        memory_messages=16,
        discord_message_limit=1900,
        web_search_mode="auto",
        web_search_live=True,
        web_search_allowed_domains=(),
        web_search_blocked_domains=(),
        user_location_country="TW",
        user_location_city=None,
        user_location_region=None,
        user_location_timezone="Asia/Taipei",
        rag_top_k=5,
        rag_min_score=0.2,
        rag_suggest_threshold=0.82,
        rag_context_chars=1200,
        rag_chunk_chars=1200,
        rag_chunk_overlap=180,
        embed_batch_size=64,
        auto_build_rag_on_start=False,
        agent_max_iterations=8,
        agent_retry_attempts=3,
        agent_state_dir=Path("./agent_state"),
    )
    base.update(overrides)
    return Settings(**base)


def function_call(name: str, arguments: str, call_id: str) -> SimpleNamespace:
    """模擬模型輸出的 function_call 項目。"""
    return SimpleNamespace(
        type="function_call", name=name, arguments=arguments, call_id=call_id
    )


def text_response(text: str) -> SimpleNamespace:
    """模擬模型的最終回答(沒有工具呼叫)。"""
    return SimpleNamespace(output=[], output_text=text)


class FakeOpenAI:
    """依序回傳預先準備好的回應,並記錄每次收到的 input。"""

    def __init__(self, responses: list[SimpleNamespace]):
        self._responses = list(responses)
        self.calls: list[dict] = []
        self.responses = SimpleNamespace(create=self._create)

    def _create(self, **kwargs):
        self.calls.append(kwargs)
        if not self._responses:
            raise AssertionError("FakeOpenAI 被呼叫的次數超過預期")
        return self._responses.pop(0)


class FakeRAG:
    def __init__(self, contexts=None, ready=True):
        self._contexts = contexts or []
        self._ready = ready
        self.queries: list[str] = []

    def ready(self) -> bool:
        return self._ready

    async def retrieve(self, query: str, k=None, history=None):
        self.queries.append(query)
        return self._contexts


def context(score=0.9, path="faq.json", content="保險可以保護你的裝備。"):
    return SimpleNamespace(score=score, path=path, content=content)


# ======================================================================
# Agent loop 的控制流程
# ======================================================================
class TestAgentLoop:
    @pytest.mark.asyncio
    async def test_answers_directly_when_no_tool_needed(self) -> None:
        """沒有工具呼叫時,一圈就結束 —— 閒聊不該浪費 API 呼叫。"""
        client = FakeOpenAI([text_response("你好!")])
        agent = Agent(make_settings(), FakeRAG(), client=client)

        result = await agent.run("哈囉")

        assert result.text == "你好!"
        assert result.tool_calls == []
        assert result.iterations == 1
        assert len(client.calls) == 1

    @pytest.mark.asyncio
    async def test_executes_tool_then_answers(self) -> None:
        """模型要求工具 → 執行 → 把結果送回 → 模型給出最終回答。"""
        client = FakeOpenAI([
            SimpleNamespace(
                output=[function_call("search_local_docs", '{"query": "保險"}', "c1")],
                output_text="",
            ),
            text_response("根據知識庫,保險可以保護裝備。"),
        ])
        rag = FakeRAG(contexts=[context()])
        agent = Agent(make_settings(), rag, client=client)

        result = await agent.run("保險怎麼運作?")

        assert result.tool_calls == ["search_local_docs"]
        assert result.iterations == 2
        assert rag.queries == ["保險"]
        assert "保護裝備" in result.text

    @pytest.mark.asyncio
    async def test_sends_tool_result_back_with_matching_call_id(self) -> None:
        """工具結果必須帶著相同的 call_id 送回,模型才知道對應哪次呼叫。"""
        client = FakeOpenAI([
            SimpleNamespace(
                output=[function_call("search_local_docs", '{"query": "x"}', "call_abc")],
                output_text="",
            ),
            text_response("好了"),
        ])
        agent = Agent(make_settings(), FakeRAG(contexts=[context()]), client=client)

        await agent.run("問題")

        second_input = client.calls[1]["input"]
        outputs = [
            item
            for item in second_input
            if isinstance(item, dict) and item.get("type") == "function_call_output"
        ]
        assert len(outputs) == 1
        assert outputs[0]["call_id"] == "call_abc"

    @pytest.mark.asyncio
    async def test_handles_parallel_tool_calls(self) -> None:
        """模型可能一次要求多個工具,必須全部執行並全部回傳。"""
        client = FakeOpenAI([
            SimpleNamespace(
                output=[
                    function_call("search_local_docs", '{"query": "a"}', "c1"),
                    function_call("search_local_docs", '{"query": "b"}', "c2"),
                ],
                output_text="",
            ),
            text_response("整合後的回答"),
        ])
        rag = FakeRAG(contexts=[context()])
        agent = Agent(make_settings(), rag, client=client)

        result = await agent.run("兩個問題")

        assert result.tool_calls == ["search_local_docs", "search_local_docs"]
        assert rag.queries == ["a", "b"]

    @pytest.mark.asyncio
    async def test_stops_at_iteration_limit(self) -> None:
        """
        成本護欄:模型一直要求工具時必須強制停止。
        沒有這個上限,鬼打牆會讓 API 費用無限增加。
        """
        looping = [
            SimpleNamespace(
                output=[function_call("search_local_docs", '{"query": "x"}', f"c{i}")],
                output_text="",
            )
            for i in range(3)
        ]
        client = FakeOpenAI(looping)
        agent = Agent(
            make_settings(agent_max_iterations=3),
            FakeRAG(contexts=[context()]),
            client=client,
        )

        result = await agent.run("無限迴圈")

        assert result.iterations == 3
        assert len(client.calls) == 3
        assert "無法完成" in result.text

    @pytest.mark.asyncio
    async def test_malformed_arguments_do_not_crash(self) -> None:
        """
        模型送來壞掉的 JSON 時,要把錯誤當成工具結果回傳,
        讓它自己看到問題並重試 —— 而不是讓整個對話中斷。
        """
        client = FakeOpenAI([
            SimpleNamespace(
                output=[function_call("search_local_docs", "{不是合法JSON", "c1")],
                output_text="",
            ),
            text_response("我重新查一次"),
        ])
        agent = Agent(make_settings(), FakeRAG(), client=client)

        result = await agent.run("問題")

        output = next(
            item
            for item in client.calls[1]["input"]
            if isinstance(item, dict) and item.get("type") == "function_call_output"
        )
        assert "無法解析" in output["output"]
        assert result.text == "我重新查一次"

    @pytest.mark.asyncio
    async def test_history_is_passed_to_model(self) -> None:
        """對話記憶要接在最前面,模型才接得上前文。"""
        client = FakeOpenAI([text_response("記得")])
        agent = Agent(make_settings(), FakeRAG(), client=client)

        history = [{"role": "user", "content": "我叫小明"}]
        await agent.run("我叫什麼?", history=history)

        sent = client.calls[0]["input"]
        assert sent[0] == {"role": "user", "content": "我叫小明"}
        assert sent[-1] == {"role": "user", "content": "我叫什麼?"}

    @pytest.mark.asyncio
    async def test_both_tools_are_offered(self) -> None:
        """本地知識庫與網路搜尋都要給模型,它才有得選。"""
        client = FakeOpenAI([text_response("hi")])
        agent = Agent(make_settings(), FakeRAG(), client=client)

        await agent.run("問題")

        tool_names = {
            tool.get("name") or tool.get("type") for tool in client.calls[0]["tools"]
        }
        assert "search_local_docs" in tool_names
        assert "web_search" in tool_names

    @pytest.mark.asyncio
    async def test_records_server_side_web_search_tool_call(self) -> None:
        response = SimpleNamespace(
            output=[SimpleNamespace(type="web_search_call")],
            output_text="根據最新搜尋結果回答。",
        )
        agent = Agent(make_settings(), FakeRAG(), client=FakeOpenAI([response]))

        result = await agent.run("最新消息")

        assert result.tool_calls == ["web_search"]

    @pytest.mark.asyncio
    async def test_retries_only_transient_model_failures(self) -> None:
        agent = Agent(make_settings(), FakeRAG(), client=FakeOpenAI([text_response("好了")]))
        original = agent._create_response
        attempts = 0

        async def fail_once(input_items):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise TransientAgentError("temporary timeout")
            return await original(input_items)

        agent._create_response = fail_once
        result = await agent.run("問題")

        assert result.text == "好了"
        assert result.iterations == 1
        assert attempts == 2

    @pytest.mark.asyncio
    async def test_does_not_retry_permanent_model_failures(self) -> None:
        agent = Agent(make_settings(), FakeRAG(), client=FakeOpenAI([]))
        attempts = 0

        async def fail_permanently(input_items):
            nonlocal attempts
            attempts += 1
            raise AgentError("invalid API request")

        agent._create_response = fail_permanently
        with pytest.raises(AgentError):
            await agent.run("問題")
        assert attempts == 1

    @pytest.mark.asyncio
    async def test_stops_after_configured_transient_retry_limit(self) -> None:
        agent = Agent(
            make_settings(agent_retry_attempts=2),
            FakeRAG(),
            client=FakeOpenAI([]),
        )
        attempts = 0

        async def always_fails(input_items):
            nonlocal attempts
            attempts += 1
            raise TransientAgentError("temporary outage")

        agent._create_response = always_fails
        with pytest.raises(TransientAgentError):
            await agent.run("問題")
        assert attempts == 2

    @pytest.mark.asyncio
    async def test_checkpoint_stores_completed_agent_state(self) -> None:
        from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

        async with AsyncSqliteSaver.from_conn_string(":memory:") as checkpointer:
            agent = Agent(make_settings(), FakeRAG(), client=FakeOpenAI([text_response("完成")]))
            agent.set_checkpointer(checkpointer)
            thread_id = "offline-agent-checkpoint"

            result = await agent.run("問題", thread_id=thread_id)
            snapshot = await agent.graph.aget_state(
                {"configurable": {"thread_id": thread_id}}
            )

        assert result.text == "完成"
        assert snapshot.values["answer"] == "完成"
        assert snapshot.next == ()

    @pytest.mark.asyncio
    async def test_checkpoint_serializes_tool_call_state(self) -> None:
        from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

        client = FakeOpenAI(
            [
                SimpleNamespace(
                    output=[function_call("search_local_docs", '{"query":"x"}', "c1")],
                    output_text="",
                ),
                text_response("查完了"),
            ]
        )
        async with AsyncSqliteSaver.from_conn_string(":memory:") as checkpointer:
            agent = Agent(make_settings(), FakeRAG(contexts=[context()]), client=client)
            agent.set_checkpointer(checkpointer)
            result = await agent.run("問題", thread_id="checkpoint-tool-call")
            snapshot = await agent.graph.aget_state(
                {"configurable": {"thread_id": "checkpoint-tool-call"}}
            )

        assert result.text == "查完了"
        assert result.tool_calls == ["search_local_docs"]
        assert snapshot.values["input_items"][-1]["call_id"] == "c1"


# ======================================================================
# 工具實作
# ======================================================================
class TestAgentToolbox:
    @pytest.mark.asyncio
    async def test_formats_results_with_score(self) -> None:
        """附上相關度分數,模型才知道這筆資料有多可信。"""
        toolbox = AgentToolbox(make_settings(), FakeRAG(contexts=[context(score=0.87)]))

        result = await toolbox.search_local_docs("保險")

        assert "0.87" in result
        assert "保護你的裝備" in result

    @pytest.mark.asyncio
    async def test_empty_result_says_so_explicitly(self) -> None:
        """
        查不到時不能回空字串 —— 模型會不知道發生什麼事。
        要明確說「查過了但沒有」,它才會改用網路搜尋。
        """
        toolbox = AgentToolbox(make_settings(), FakeRAG(contexts=[]))

        result = await toolbox.search_local_docs("不存在的東西")

        assert "找不到" in result
        assert result.strip() != ""

    @pytest.mark.asyncio
    async def test_index_missing_is_distinguishable_from_no_results(self) -> None:
        """「索引沒建」和「查了沒有」是不同的狀況,訊息要分得開。"""
        toolbox = AgentToolbox(make_settings(), FakeRAG(ready=False))

        result = await toolbox.search_local_docs("任何東西")

        assert "尚未建立" in result

    @pytest.mark.asyncio
    async def test_unknown_tool_returns_error_not_exception(self) -> None:
        toolbox = AgentToolbox(make_settings(), FakeRAG())

        result = await toolbox.execute("delete_everything", {})

        assert "不存在的工具" in result

    @pytest.mark.asyncio
    async def test_bad_arguments_return_error_not_exception(self) -> None:
        toolbox = AgentToolbox(make_settings(), FakeRAG())

        result = await toolbox.execute("search_local_docs", {"wrong": "arg"})

        assert "參數不正確" in result
