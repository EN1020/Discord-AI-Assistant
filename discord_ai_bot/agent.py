"""LangGraph-based agent loop."""
from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, TypedDict
from uuid import uuid4

from langgraph.graph import END, START, StateGraph
from langgraph.types import RetryPolicy
from openai import (
    APIConnectionError,
    APIStatusError,
    APITimeoutError,
    InternalServerError,
    OpenAI,
    OpenAIError,
    RateLimitError,
)

from .agent_tools import AgentToolbox, build_tools
from .config import Settings
from .openai_utils import (
    Source,
    collect_sources,
    extract_output_text,
    resolve_timezone,
    to_plain_data,
)
from .rag import RAG

logger = logging.getLogger(__name__)


class AgentError(RuntimeError):
    pass


class TransientAgentError(AgentError):
    """An OpenAI failure that is safe to retry a small number of times."""


@dataclass(frozen=True)
class AgentResult:
    text: str
    sources: list[Source] = field(default_factory=list)
    tool_calls: list[str] = field(default_factory=list)
    iterations: int = 0


class AgentState(TypedDict):
    """Raw data passed between graph nodes for one Discord request."""

    input_items: list[Any]
    pending_calls: list[dict[str, Any]]
    tool_calls: list[str]
    iterations: int
    answer: str | None
    sources: list[dict[str, str]]


AGENT_INSTRUCTIONS = """你是一位 Discord 社群助理。

你有兩個工具可以使用,請自行判斷需要哪些:
- search_local_docs:查詢本地知識庫(Arena Breakout、Mario 的遊戲 FAQ)
- web_search:查詢網路上的最新資訊

工作方式:
- 遇到遊戲相關問題,先查本地知識庫
- 遇到時事、最新版本、價格等有時效性的問題,使用網路搜尋
- 一個問題可能同時需要兩者(例如「這個機制怎麼運作?最近改版有動到嗎?」),
  這種情況請兩個都查,再把結果整合起來回答
- 一般常識或閒聊不需要呼叫任何工具,直接回答即可
- 查不到資料時就說查不到,不要編造

使用網路資訊時請註明來源。用繁體中文回答。"""


class Agent:
    """Run model-driven tool selection as an explicit LangGraph workflow."""

    def __init__(self, settings: Settings, rag: RAG, client: OpenAI | None = None):
        self.settings = settings
        self.rag = rag
        self.client = client or OpenAI(api_key=settings.openai_api_key)
        self.toolbox = AgentToolbox(settings, rag)
        self.checkpointer: Any | None = None
        self.graph = self._build_graph()

    def set_checkpointer(self, checkpointer: Any) -> None:
        self.checkpointer = checkpointer
        self.graph = self._build_graph()

    def _build_graph(self):
        workflow = StateGraph(AgentState)
        workflow.add_node(
            "agent",
            self._agent_node,
            retry_policy=RetryPolicy(
                initial_interval=0.25,
                backoff_factor=2.0,
                max_interval=2.0,
                max_attempts=self.settings.agent_retry_attempts,
                jitter=True,
                retry_on=TransientAgentError,
            ),
        )
        workflow.add_node("tools", self._tools_node)
        workflow.add_node("iteration_limit", self._iteration_limit_node)
        workflow.add_edge(START, "agent")
        workflow.add_conditional_edges(
            "agent", self._route_after_agent, {"tools": "tools", "end": END}
        )
        workflow.add_conditional_edges(
            "tools",
            self._route_after_tools,
            {"agent": "agent", "iteration_limit": "iteration_limit"},
        )
        workflow.add_edge("iteration_limit", END)
        return workflow.compile(checkpointer=self.checkpointer)

    async def run(
        self,
        question: str,
        history: list[dict[str, str]] | None = None,
        thread_id: str | None = None,
    ) -> AgentResult:
        """Run the graph until the model answers or the cost guardrail is reached."""
        initial_state: AgentState = {
            "input_items": [*(history or []), {"role": "user", "content": question}],
            "pending_calls": [],
            "tool_calls": [],
            "iterations": 0,
            "answer": None,
            "sources": [],
        }
        run_config = {"configurable": {"thread_id": thread_id or str(uuid4())}}
        state = await self.graph.ainvoke(initial_state, config=run_config)
        return AgentResult(
            text=state["answer"] or "(沒有產生回答)",
            sources=[Source(**source) for source in state["sources"]],
            tool_calls=state["tool_calls"],
            iterations=state["iterations"],
        )

    async def _agent_node(self, state: AgentState) -> dict[str, Any]:
        """Ask the model to answer or choose the next tool call."""
        response = await self._create_response(state["input_items"])
        calls = [
            self._tool_call_data(item)
            for item in (response.output or [])
            if self._response_item_type(item) == "function_call"
        ]
        observed_tool_calls = list(state["tool_calls"])
        observed_tool_calls.extend(
            "web_search"
            for item in (response.output or [])
            if self._response_item_type(item) == "web_search_call"
        )
        updates: dict[str, Any] = {
            "iterations": state["iterations"] + 1,
            "pending_calls": calls,
            "tool_calls": observed_tool_calls,
        }
        if calls:
            updates["input_items"] = [
                *state["input_items"],
                *(self._response_item_data(item) for item in response.output),
            ]
        else:
            updates["answer"] = extract_output_text(response) or "(沒有產生回答)"
            updates["sources"] = [
                {"title": source.title, "url": source.url}
                for source in collect_sources(response)
            ]
        return updates

    @staticmethod
    def _response_item_type(item: Any) -> str | None:
        if isinstance(item, dict):
            return item.get("type")
        return getattr(item, "type", None)

    @staticmethod
    def _tool_call_data(call: Any) -> dict[str, Any]:
        data = to_plain_data(call)
        if isinstance(data, dict):
            return data
        return {
            "type": "function_call",
            "name": call.name,
            "arguments": call.arguments,
            "call_id": call.call_id,
        }

    @classmethod
    def _response_item_data(cls, item: Any) -> Any:
        data = to_plain_data(item)
        if isinstance(data, (dict, list, tuple, str, int, float, bool)) or data is None:
            return data
        if getattr(item, "type", None) == "function_call":
            return cls._tool_call_data(item)
        return str(data)

    async def _tools_node(self, state: AgentState) -> dict[str, Any]:
        """Execute all requested tools and append their paired results."""
        input_items = list(state["input_items"])
        tool_calls = list(state["tool_calls"])
        for call in state["pending_calls"]:
            tool_calls.append(call["name"])
            output = await self._execute_call(call)
            input_items.append(
                {
                    "type": "function_call_output",
                    "call_id": call["call_id"],
                    "output": output,
                }
            )
        return {
            "input_items": input_items,
            "tool_calls": tool_calls,
            "pending_calls": [],
        }

    async def _iteration_limit_node(self, state: AgentState) -> dict[str, Any]:
        logger.warning("Agent 達到迴圈上限 %s", self.settings.agent_max_iterations)
        return {
            "answer": "這個問題我查了很多次仍然無法完成,請換個問法或縮小範圍再試一次。"
        }

    def _route_after_agent(self, state: AgentState) -> str:
        return "tools" if state["pending_calls"] else "end"

    def _route_after_tools(self, state: AgentState) -> str:
        if state["iterations"] >= self.settings.agent_max_iterations:
            return "iteration_limit"
        return "agent"

    async def _create_response(self, input_items: list[Any]) -> Any:
        """Call the synchronous OpenAI SDK without blocking Discord's event loop."""
        try:
            return await asyncio.to_thread(
                self.client.responses.create,
                model=self.settings.chat_model,
                instructions=self._instructions(),
                input=input_items,
                tools=build_tools(self.settings),
                tool_choice="auto",
                include=["web_search_call.action.sources"],
            )
        except (APIConnectionError, APITimeoutError, RateLimitError, InternalServerError) as exc:
            raise TransientAgentError(
                f"OpenAI transient API error: {exc.__class__.__name__}"
            ) from exc
        except APIStatusError as exc:
            if exc.status_code in {408, 409} or exc.status_code >= 500:
                raise TransientAgentError(
                    f"OpenAI transient API error: {exc.__class__.__name__}"
                ) from exc
            raise AgentError(f"OpenAI API error: {exc.__class__.__name__}") from exc
        except OpenAIError as exc:
            raise AgentError(f"OpenAI API error: {exc.__class__.__name__}") from exc

    async def _execute_call(self, call: dict[str, Any]) -> str:
        """Parse and dispatch a model-proposed tool call."""
        try:
            arguments = json.loads(call.get("arguments") or "{}")
        except json.JSONDecodeError as exc:
            return f"錯誤:無法解析工具參數({exc})。"
        if not isinstance(arguments, dict):
            return "錯誤:工具參數必須是物件。"
        logger.info("Agent 呼叫工具 %s(%s)", call["name"], arguments)
        return await self.toolbox.execute(call["name"], arguments)

    def _instructions(self) -> str:
        return "\n".join(
            [
                self.settings.system_prompt,
                AGENT_INSTRUCTIONS,
                f"今天的日期是 {self._today()}。",
            ]
        )

    def _today(self) -> str:
        return datetime.now(resolve_timezone(self.settings.user_location_timezone)).strftime(
            "%Y-%m-%d"
        )
