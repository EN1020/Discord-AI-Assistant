"""Agent loop。

這是這個專案從「LLM 應用」變成「AI Agent」的關鍵。

升級前:使用者用 slash command 決定走哪條路
    /rag  → 查本地知識庫
    /web  → 網路搜尋
    /ask  → 一般回答
路由決策在「人」手上,程式只是照著指令走固定流程。

升級後:一個入口,模型自己決定
    使用者提問
      → 模型判斷需要什麼資訊
      → 呼叫 search_local_docs / web_search(可以連續呼叫多次)
      → 看到結果後決定資訊夠不夠
      → 不夠就再查,夠了才回答
路由決策在「模型」手上,呼叫幾次、何時停止都由它決定。

「呼叫幾次模型、什麼時候停,由模型決定而不是程式寫死」——
這一點就是 agent 與一般 LLM 應用的分界線。
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from openai import OpenAI, OpenAIError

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


@dataclass(frozen=True)
class AgentResult:
    text: str
    sources: list[Source] = field(default_factory=list)
    # 這次用了哪些工具。回傳出來是為了能在 Discord 上顯示 agent 的決策過程,
    # 讓使用者看得到「它為什麼這樣回答」。
    tool_calls: list[str] = field(default_factory=list)
    iterations: int = 0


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
    """驅動 agent loop。"""

    def __init__(
        self,
        settings: Settings,
        rag: RAG,
        client: OpenAI | None = None,
    ):
        self.settings = settings
        self.rag = rag
        self.client = client or OpenAI(api_key=settings.openai_api_key)
        self.toolbox = AgentToolbox(settings, rag)

    # ------------------------------------------------------------------
    async def run(
        self,
        question: str,
        history: list[dict[str, str]] | None = None,
    ) -> AgentResult:
        """跑完一輪 agent 對話,直到模型不再要求使用工具為止。"""

        # input_items 是送給模型的完整對話。API 是無狀態的,
        # 所以每一圈都要把「歷史 + 這輪已經發生的工具往返」整包重送。
        input_items: list[Any] = list(history or [])
        input_items.append({"role": "user", "content": question})

        tool_calls: list[str] = []

        # 迴圈上限是成本護欄。萬一模型鬼打牆(查→查→查),
        # 沒有這個上限 API 費用會無限增加。
        for iteration in range(1, self.settings.agent_max_iterations + 1):
            response = await self._create_response(input_items)

            calls = [
                item
                for item in (response.output or [])
                if getattr(item, "type", None) == "function_call"
            ]

            # 沒有要呼叫工具 → 模型認為資訊夠了 → 結束
            if not calls:
                return AgentResult(
                    text=extract_output_text(response) or "(沒有產生回答)",
                    sources=collect_sources(response),
                    tool_calls=tool_calls,
                    iterations=iteration,
                )

            # 把模型這一輪的完整輸出加回對話。
            # 必須整包加(不能只加文字),否則 function_call 項目會遺失,
            # 下一次請求會因為「有結果卻找不到對應的呼叫」而失敗。
            input_items.extend(to_plain_data(item) for item in response.output)

            # 模型可能一次要求呼叫多個工具(平行呼叫),所以要全部執行。
            for call in calls:
                tool_calls.append(call.name)
                output = await self._execute_call(call)
                input_items.append(
                    {
                        "type": "function_call_output",
                        # call_id 是配對用的:模型可能同時發出多個呼叫,
                        # 靠這個 ID 才知道哪個結果對應哪個呼叫。
                        "call_id": call.call_id,
                        "output": output,
                    }
                )

            # 迴圈回到頂端 → 模型看到工具結果 → 決定下一步

        logger.warning("Agent 達到迴圈上限 %s", self.settings.agent_max_iterations)
        return AgentResult(
            text=(
                "這個問題我查了很多次仍然無法完成,請換個問法或縮小範圍再試一次。"
            ),
            tool_calls=tool_calls,
            iterations=self.settings.agent_max_iterations,
        )

    # ------------------------------------------------------------------
    async def _create_response(self, input_items: list[Any]) -> Any:
        """呼叫 OpenAI。SDK 是同步的,用 to_thread 避免卡住 Discord 的事件迴圈。"""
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
        except OpenAIError as exc:
            raise AgentError(f"OpenAI API error: {exc.__class__.__name__}") from exc

    async def _execute_call(self, call: Any) -> str:
        """解析參數並執行工具。"""
        try:
            # arguments 是 JSON 字串,不是 dict,一定要 json.loads。
            # 也絕對不要用字串比對去解析它 —— 不同模型的跳脫方式不一樣。
            arguments = json.loads(call.arguments or "{}")
        except json.JSONDecodeError as exc:
            return f"錯誤:無法解析工具參數({exc})。"

        if not isinstance(arguments, dict):
            return "錯誤:工具參數必須是物件。"

        logger.info("Agent 呼叫工具 %s(%s)", call.name, arguments)
        return await self.toolbox.execute(call.name, arguments)

    # ------------------------------------------------------------------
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
