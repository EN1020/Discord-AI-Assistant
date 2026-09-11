from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, tzinfo
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

if TYPE_CHECKING:
    from .config import Settings


@dataclass(frozen=True)
class Source:
    title: str
    url: str


def resolve_timezone(name: str | None) -> tzinfo:
    """解析時區名稱,失敗時退回 UTC。

    注意這裡的 fallback 用的是 `datetime.timezone.utc` 而不是 `ZoneInfo("UTC")`。
    ZoneInfo 依賴作業系統的時區資料庫,而 Windows 沒有內建 —— 也就是說
    `ZoneInfo("UTC")` 這個「安全退路」在 Windows 上會拋出跟原本一樣的例外,
    等於沒有退路。`timezone.utc` 是純 Python 常數,任何平台都不會失敗。
    """
    if name:
        try:
            return ZoneInfo(name)
        except Exception:  # noqa: BLE001 - 缺少 tzdata 時的例外型別依平台而異
            pass
    return UTC


def build_web_search_tool(settings: Settings) -> dict[str, Any]:
    """OpenAI 的 server-side 網路搜尋工具定義。

    server-side 的意思是:搜尋在 OpenAI 的伺服器上執行完才把結果回傳,
    我們這邊不需要實作任何函式。這跟 search_local_docs 那種
    「模型說要呼叫、我們自己執行」的 client-side 工具不同。
    """
    tool: dict[str, Any] = {
        "type": "web_search",
        "external_web_access": settings.web_search_live,
    }

    filters: dict[str, Any] = {}
    if settings.web_search_allowed_domains:
        filters["allowed_domains"] = list(settings.web_search_allowed_domains)
    if settings.web_search_blocked_domains:
        filters["blocked_domains"] = list(settings.web_search_blocked_domains)
    if filters:
        tool["filters"] = filters

    location = {
        key: value
        for key, value in {
            "country": settings.user_location_country,
            "city": settings.user_location_city,
            "region": settings.user_location_region,
            "timezone": settings.user_location_timezone,
        }.items()
        if value
    }
    if location:
        tool["user_location"] = {"type": "approximate", **location}

    return tool


def to_plain_data(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, list):
        return [to_plain_data(item) for item in value]
    if isinstance(value, tuple):
        return [to_plain_data(item) for item in value]
    if isinstance(value, dict):
        return {str(key): to_plain_data(item) for key, item in value.items()}
    if hasattr(value, "model_dump"):
        return to_plain_data(value.model_dump())
    if hasattr(value, "dict"):
        return to_plain_data(value.dict())
    return value


def extract_output_text(response: Any) -> str:
    text = getattr(response, "output_text", None)
    if text:
        return str(text).strip()

    data = to_plain_data(response)
    chunks: list[str] = []

    def walk(value: Any) -> None:
        if isinstance(value, dict):
            if value.get("type") in {"output_text", "text"} and value.get("text"):
                chunks.append(str(value["text"]))
            for item in value.values():
                walk(item)
        elif isinstance(value, list):
            for item in value:
                walk(item)

    walk(data)
    return "".join(chunks).strip()


def collect_sources(response: Any) -> list[Source]:
    data = to_plain_data(response)
    found: list[Source] = []

    def add_source(raw: dict[str, Any]) -> None:
        url = raw.get("url") or raw.get("uri")
        if not url:
            return
        title = raw.get("title") or raw.get("name") or str(url)
        found.append(Source(title=str(title), url=str(url)))

    def walk(value: Any) -> None:
        if isinstance(value, dict):
            if isinstance(value.get("sources"), list):
                for source in value["sources"]:
                    if isinstance(source, dict):
                        add_source(source)
            if value.get("type") in {"url_citation", "citation"}:
                add_source(value)
            for key in ("annotations", "citations"):
                if isinstance(value.get(key), list):
                    for item in value[key]:
                        if isinstance(item, dict):
                            walk(item)
            for item in value.values():
                walk(item)
        elif isinstance(value, list):
            for item in value:
                walk(item)

    walk(data)

    deduped: list[Source] = []
    seen: set[str] = set()
    for source in found:
        if source.url in seen:
            continue
        seen.add(source.url)
        deduped.append(source)
    return deduped
