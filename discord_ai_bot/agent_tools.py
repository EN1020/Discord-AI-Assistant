"""Agent 可以使用的工具。

每個工具有兩個部分:

  1. schema —— 給模型看的 JSON 說明書。模型看不到我們的 Python 程式碼,
     它只能靠這份說明書決定「要不要呼叫」「參數怎麼填」。
  2. 實作 —— 真正做事的 Python 函式。

工具分兩種:

  * client-side(search_local_docs):模型說它想呼叫,我們這邊真的去執行,
    再把結果送回去。模型本身不會執行任何東西。
  * server-side(web_search):由 OpenAI 在自己的伺服器上執行完才回傳,
    我們不需要實作。
"""

from __future__ import annotations

from typing import Any

from .config import Settings
from .openai_utils import build_web_search_tool
from .rag import RAG

# ----------------------------------------------------------------------
# 說明書
# ----------------------------------------------------------------------
SEARCH_LOCAL_DOCS_TOOL: dict[str, Any] = {
    "type": "function",
    "name": "search_local_docs",
    # description 是模型唯一的判斷依據,所以要寫三件事:
    #   1. 這個工具會查什麼(知識庫的內容範圍)
    #   2. 什麼情況下該用
    #   3. 跟其他工具的優先順序
    "description": (
        "搜尋本地知識庫。裡面收錄了 Arena Breakout(戰區突圍)與 Mario 遊戲的"
        "官方 FAQ,包含遊戲機制、系統說明與常見問題。"
        "當使用者的問題可能與這些遊戲有關時,優先使用這個工具查詢。"
        "如果查不到相關內容,再考慮使用網路搜尋。"
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                # 這句不只是說明,也在引導模型產生更好的查詢字串。
                # 向量搜尋比對的是語意,而知識庫存的是 FAQ 問句,
                # 用完整問句去比對問句,相似度會明顯高於單一關鍵字。
                "description": (
                    "要搜尋的問題。請使用完整問句而非單一關鍵字,"
                    "例如「保險機制怎麼運作」而不是「保險」。"
                ),
            }
        },
        "required": ["query"],
        "additionalProperties": False,
    },
    "strict": True,
}


def build_tools(settings: Settings) -> list[dict[str, Any]]:
    """組出要交給模型的完整工具清單。"""
    return [SEARCH_LOCAL_DOCS_TOOL, build_web_search_tool(settings)]


# ----------------------------------------------------------------------
# 實作
# ----------------------------------------------------------------------
class AgentToolbox:
    """client-side 工具的實作與派送。"""

    def __init__(self, settings: Settings, rag: RAG):
        self.settings = settings
        self.rag = rag

    async def search_local_docs(self, query: str) -> str:
        """查本地知識庫,把結果整理成模型讀得懂的文字。

        工具的回傳值一定是「字串」—— 它會被當成對話的一部分送回給模型,
        所以要整理成好讀的格式,而不是直接丟 Python 物件。
        """
        if not self.rag.ready():
            # 明確說明失敗原因,模型才知道要改用別的方式(例如網路搜尋),
            # 而不是以為「知識庫裡沒有這個資料」。
            return "錯誤:本地知識庫索引尚未建立,無法查詢。請改用其他方式回答。"

        contexts = await self.rag.retrieve(query, k=self.settings.rag_top_k)

        if not contexts:
            # 回空字串是不行的 —— 模型會不知道發生什麼事。
            # 要明確告訴它「查過了,但沒有」,它才會決定下一步。
            return (
                f"在本地知識庫中找不到與「{query}」相關的內容。"
                "如果這題需要外部資訊,可以改用網路搜尋。"
            )

        # 附上 score 是刻意的:讓模型知道這筆資料有多相關,
        # 分數低的時候它會自己保留語氣,而不是當成確定的事實陳述。
        blocks = [
            f"[來源 {index}] {ctx.path}(相關度 {ctx.score:.2f})\n{ctx.content}"
            for index, ctx in enumerate(contexts, start=1)
        ]
        return f"在本地知識庫中找到 {len(contexts)} 筆相關內容:\n\n" + "\n\n".join(blocks)

    async def execute(self, name: str, arguments: dict[str, Any]) -> str:
        """派送工具呼叫。

        這裡絕對不能讓例外往外拋。工具失敗是 agent 的正常狀況 ——
        我們把錯誤訊息當成「結果」回傳給模型,讓它看到問題、自己想辦法
        繞過去(例如改用網路搜尋)。拋例外的話整個對話就直接斷掉了。
        """
        if name != "search_local_docs":
            return f"錯誤:不存在的工具「{name}」。"

        try:
            return await self.search_local_docs(**arguments)
        except TypeError as exc:
            return f"錯誤:參數不正確({exc})。"
        except Exception as exc:  # noqa: BLE001 - 任何失敗都要變成結果回傳
            return f"錯誤:工具執行失敗({type(exc).__name__}: {exc})。"
