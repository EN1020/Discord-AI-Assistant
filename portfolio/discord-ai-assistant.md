# Discord AI Assistant - Resume / Portfolio Copy

## One-line summary

Built and deployed a 24/7 Discord AI agent using Python, Discord.py, OpenAI Responses API
with tool use, local RAG, web search, Docker, and Google Cloud Free Tier — the model routes
its own retrieval rather than the user picking a command.

## Chinese resume version

**Discord AI Agent | Python, Discord.py, OpenAI API, LangGraph, Tool Use, RAG, Docker, Google Cloud**

- 開發可在 Discord 內使用的 AI 助理，支援 slash commands、mention、DM、對話上下文記憶、本地知識庫 RAG 與即時網路搜尋回答。
- 實作 LangGraph workflow（以 `agent`、`tools` 節點和條件路由表達「模型決策 → 工具執行 → 結果回饋」循環），將原本由使用者以 `/rag`、`/web` 指令決定的檢索路徑，改由模型自行判斷該查本地知識庫、網路、兩者皆查或都不查；使單一問題能跨越兩種來源，這是原本固定路由無法表達的。
- 加入有限次暫時性 API 錯誤重試、LangGraph SQLite checkpoint，以及可跨 bot 重啟保留的 SQLite 對話記憶。
- 建立公告草稿人工審核流程：AI 先產生草稿，伺服器管理員按核准後才發布；待審流程和核准結果會跨重啟恢復。
- 加入可選 LangSmith tracing 與工具路由評估案例；離線測試以假模型驗證確定性流程，另提供需要實際 API 呼叫的評估工具。
- 進行 agent 工具邊界設計：以「模型能否自行完成」「是否可逆」「判斷錯誤的代價」為準則決定哪些能力該暴露為工具，將不可逆的清除記憶保留為 slash command，避免機率性判斷造成資料永久遺失。
- 將工具錯誤以結構化文字回傳給模型而非拋出例外，使 agent 在檢索失敗時能自行改用其他來源而不中斷對話；另以迴圈上限作為 API 成本護欄。
- 實作以 NumPy cosine similarity 為核心的輕量 RAG pipeline，支援 TXT、PDF、JSON、JSONL、CSV 文件索引與查詢。
- 設計以 `(server, channel, user)` 為範圍的對話記憶，避免不同使用者或頻道的上下文互相污染。
- 撰寫以測試替身取代 OpenAI client 的離線測試，涵蓋迴圈控制流程、`call_id` 配對、平行工具呼叫與錯誤復原；過程中發現並修正既有的時區 fallback 缺陷（`ZoneInfo("UTC")` 在無 tzdata 的平台上會拋出與原例外相同的錯誤，等同沒有退路）。
- 將專案容器化並以 Docker Compose 部署到 Google Cloud Free Tier VM，讓 Discord bot 在本機關機後仍可 24/7 運行。
- 建立 CI、單元測試、雲端部署腳本與部署文件，提升專案可維護性與可交付性。

## English resume version

**Discord AI Agent | Python, Discord.py, OpenAI API, LangGraph, Tool Use, RAG, Docker, Google Cloud**

- Built a Discord AI assistant with slash commands, mentions, DMs, scoped conversation memory, local RAG, and web-grounded answers.
- Implemented a LangGraph workflow with explicit `agent` and `tools` nodes plus conditional routing for model decision → tool execution → result feedback that moved retrieval routing from the user to the model: it now decides whether a question needs the local knowledge base, live web search, both, or neither. A single question can span both sources, which the previous command-based routing could not express.
- Added bounded retries for transient OpenAI failures, LangGraph SQLite checkpoints, and SQLite-backed per-user conversation memory that survives process restarts.
- Built a human-in-the-loop announcement flow: the agent drafts a message, a Discord server manager reviews it, and the bot publishes only after approval. Pending approvals restore after a restart.
- Added optional LangSmith tracing and a documented route-selection evaluation set with deterministic offline coverage and an opt-in live-model runner.
- Designed the tool boundary deliberately, using "can the model already do this", "is it reversible", and "what does a wrong call cost" as criteria — keeping irreversible memory deletion as a slash command so a probabilistic judgement cannot destroy user history.
- Returned tool failures to the model as structured text rather than raising, so the agent recovers by trying another source instead of the conversation dying; capped loop iterations as an API cost guardrail.
- Implemented a lightweight NumPy cosine-similarity RAG pipeline supporting TXT, PDF, JSON, JSONL, and CSV knowledge files.
- Designed conversation memory scoped by `(server, channel, user)` to preserve follow-up context without leaking context across users.
- Wrote offline tests with a stubbed OpenAI client covering loop control flow, `call_id` pairing, parallel tool calls, and error recovery; this surfaced a latent timezone bug in existing code where the `ZoneInfo("UTC")` fallback raises the same exception it was meant to catch on platforms without tzdata.
- Containerized the bot with Docker Compose and deployed it to a Google Cloud Free Tier VM for 24/7 operation independent of the local machine.
- Added CI, unit tests, deployment scripts, and cloud deployment documentation to make the project easier to maintain and reproduce.

## Short portfolio description

This project is a production-style Discord AI assistant that combines conversational AI, retrieval-augmented generation, and web search in a real-time community environment. The bot can answer general questions, search local knowledge files, retrieve current web information, summarize recent conversations, and preserve context across follow-up messages. It is containerized with Docker Compose and deployed on a Google Cloud VM so it stays online even when the developer's local computer is shut down.

## Technical stack

- Python 3.11
- Discord.py
- OpenAI Responses API
- LangGraph
- LangGraph SQLite Checkpoint
- LangSmith (optional tracing)
- OpenAI Embeddings
- NumPy vector search
- Docker and Docker Compose
- Google Cloud Compute Engine
- GitHub Actions
- Pytest / unittest

## Interview talking points

- **Agent vs. LLM application.** The first version had the user pick the retrieval path with
  a slash command, so the routing logic lived in the human. The distinguishing property of an
  agent is that the number of model calls and the stopping condition are decided by the model.
  The current implementation expresses that loop with LangGraph agent and tools nodes,
  conditional routing, and an iteration limit.
- **What a question like "how does insurance work, and did the latest patch change it?"
  exposes.** Under command routing it is unanswerable: `/rag` has the mechanics but no patch
  notes, `/web` has the patch notes but no game context. The agent splits it, queries both,
  and merges — that is the concrete value of model-driven routing.
- **Deciding what should not be a tool.** Conversation summarisation was rejected because the
  history is already in the model's context; a redundant tool is prompt overhead and one more
  thing to misuse. Clearing memory was rejected because it is irreversible — a misread of
  "you don't need to remember that" would permanently destroy state, so it stays a slash command.
- **Errors as data, not exceptions.** Tool failures are returned as `function_call_output`
  text the model can read, so a missing index or empty result makes it try web search instead
  of ending the conversation. Returning an empty string would be worse than an error message,
  because the model cannot distinguish "nothing found" from "something broke".
- **`call_id` pairing and parallel calls.** The model can emit several `function_call` items in
  one turn; every result must be sent back with its matching `call_id`, and the model's full
  output items must be appended to the conversation or the next request fails with results that
  reference calls it cannot see.
- **What is worth testing in an AI system.** Answer quality is probabilistic and a poor fit for
  assertions; the loop's control flow is deterministic and must be correct every time. The tests
  stub the OpenAI client so they run offline and free — and writing them surfaced a real latent
  bug where a `ZoneInfo("UTC")` fallback raises the exact exception it exists to catch on
  platforms without tzdata (invisible in the Linux container, fatal on Windows).
- **Why this project stayed on OpenAI.** The RAG pipeline depends on OpenAI embeddings and
  Anthropic has no embeddings API, so "unifying the provider" would have meant depending on two
  vendors instead of one.
- Discord does not automatically provide previous messages as LLM context, so the bot stores and resends scoped recent history.
- RAG indexes are generated artifacts and are intentionally excluded from Git to avoid committing binary vector stores.
- Deployment moved from local-only execution to an always-on Google Cloud VM using Docker Compose and restart policies.
