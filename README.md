# Discord AI Assistant

An OpenAI-powered Discord assistant that can answer directly, search local knowledge files, search the web, or combine both sources. The latest LangGraph agent implementation is on the feature/agent-loop branch.

> **Branch status:** This is the default branch’s earlier baseline. The LangGraph agent features described here are implemented on feature/agent-loop, which has not been merged yet.
>
> **Runtime status:** The Google Cloud VM is currently paused. The bot is being tested locally; it is not currently running 24/7.

## 中文摘要

這是一個以 Python 開發的 Discord AI 助理。它會依問題選擇直接回答、查詢本地文件、搜尋網路或結合不同來源。它以 SQLite 保存分開管理的近期對話，公告則必須經管理員核准才會發布。最新版 Agent 實作位於 feature/agent-loop 分支；Google Cloud VM 目前暫停，現階段以本機測試。

## What it does

- Works through Discord slash commands, mentions, and direct messages.
- Lets the model choose whether to use local documents, web search, both, or neither.
- Combines local reference material with current web information when a question needs both.
- Keeps recent conversation context scoped by server, channel, and user.
- Drafts announcements for a server manager to approve before publishing.
- Includes bounded retries, an agent-iteration limit, offline tests, and an optional live route-evaluation runner.

## How the agent works

The earlier command-based version made the user choose /rag or /web. The LangGraph agent now decides which sources a question needs.

Example: “How does the insurance system work, and did the latest update change it?”

1. Search local documents for the game mechanic.
2. Search the web for recent update information.
3. Combine the findings into one answer with sources where available.

The workflow repeats only when the model requests another tool, and stops when it has an answer or reaches the configured iteration limit.

![Architecture](assets/architecture.png)

## Design and reliability

- **Scoped memory:** SQLite stores recent conversation history separately for each server, channel, and user.
- **Restart recovery:** LangGraph SQLite checkpoints preserve work that is still in progress, including announcements waiting for approval.
- **Human approval:** The AI drafts an announcement; a server manager must approve it before the bot publishes it.
- **Bounded retries:** Temporary connection, timeout, rate-limit, and server errors can be retried a limited number of times.
- **Cost guardrail:** AGENT_MAX_ITERATIONS limits how often one question can cycle through model and tool calls.
- **Recoverable tool failures:** Lookup errors are returned to the model as results, so it can try another source instead of ending the conversation immediately.
- **Safe command boundary:** Clearing memory remains an explicit /forget command because it is destructive and should not happen from a mistaken model decision.
- **Optional tracing:** LangSmith tracing is off by default. Traces may contain prompts, retrieved text, and tool inputs or outputs.

## Discord commands

| Command | What it does |
| --- | --- |
| /ask | Let the agent choose local search, web search, both, or neither. |
| /web | Ask for a web-grounded answer. |
| /rag | Answer from the local knowledge base. |
| /sources | Show relevant local knowledge sources. |
| /summarize | Summarize recent conversation context. |
| /forget | Clear the current conversation memory. |
| /announce | Draft an announcement for manager approval before publishing. |
| /reload_rag | Reload an already-built knowledge index. |
| Mention or DM | Ask the bot naturally. |

## Local knowledge base

Place supported files in docs/ and build the index:

~~~powershell
python rag_index.py
~~~

Supported file formats are TXT, PDF, JSON, JSONL, and CSV. The indexer creates local vector and metadata files under rag_store/. The retrieval pipeline uses OpenAI embeddings and NumPy cosine similarity; it does not fine-tune or train an AI model.

## Setup

Requirements: Python 3.11, a Discord application and bot, and an OpenAI API key.

1. Enable Message Content Intent in the Discord Developer Portal for mention and DM support.
2. Invite the bot with the bot and applications.commands scopes.
3. Copy .env.example to .env and fill in your Discord token and OpenAI API key.
4. Install dependencies and build the knowledge index if you use local documents.

~~~powershell
python -m venv .venv
.\.venv\Scripts\activate
pip install -r requirements.txt
Copy-Item .env.example .env
~~~

## Model and environment settings

The example below uses GPT-6.2 Sol for chat and web-enabled requests. Model IDs are configurable; confirm that your API account can access the selected model and review current pricing before use. GPT-6.2 Sol supports Responses API tools, including function calling and web search. Model usage and web search can incur API charges.

~~~env
DISCORD_TOKEN=YOUR_DISCORD_TOKEN
OPENAI_API_KEY=YOUR_OPENAI_KEY

OPENAI_CHAT_MODEL=gpt-6.2-sol
OPENAI_WEB_MODEL=gpt-6.2-sol
OPENAI_EMBED_MODEL=text-embedding-3-small

WEB_SEARCH_MODE=auto
WEB_SEARCH_LIVE=true
USER_LOCATION_COUNTRY=TW
USER_LOCATION_TIMEZONE=Asia/Taipei

RAG_INDEX_DIR=./rag_store
DOCS_DIR=./docs
SYSTEM_PROMPT=You are a helpful assistant.

AGENT_MAX_ITERATIONS=8
AGENT_RETRY_ATTEMPTS=3
AGENT_STATE_DIR=./agent_state
LANGSMITH_TRACING=false
~~~

These are example settings. They do not modify a private .env file or start the bot.

## Run the bot

~~~powershell
python bot.py
~~~

## Docker

Build and run the bot locally with Docker Compose:

~~~powershell
docker compose up -d --build bot
docker compose logs -f bot
~~~

Build or refresh the knowledge index in the indexer container:

~~~powershell
docker compose --profile tools build indexer
docker compose --profile tools run --rm indexer
docker compose restart bot
~~~

The agent_state/ directory holds SQLite conversation memory, checkpoints, and approval records. Keep it on persistent storage if the bot container may be recreated. Back it up if you need to retain conversation context and pending approvals.

## Tests and evaluation

The automated tests run offline with a stub OpenAI client; they check deterministic program behavior without making model API calls.

~~~powershell
pip install -r requirements-dev.txt
pytest -q
ruff check .
~~~

A separate, optional route-evaluation runner uses the configured live model and can incur API charges:

~~~powershell
python -m evals.run_agent_eval
~~~

The evaluation set checks whether the model chooses suitable tools. It does not prove that generated answers are factually correct; review answers against retrieved sources.

GitHub Actions runs lint, compile checks, and tests on pushes and pull requests.

## Deployment status

The Google Cloud VM used for 24/7 hosting is currently paused. Local testing remains available, and the repository contains Docker Compose configuration and Google Cloud deployment instructions for a future restart. Current hosting should not be considered active.

## Project structure

~~~text
.
├── bot.py
├── rag_index.py
├── discord_ai_bot/
│   ├── agent.py
│   ├── agent_tools.py
│   ├── approvals.py
│   ├── config.py
│   ├── indexing.py
│   ├── memory.py
│   ├── openai_service.py
│   ├── rag.py
│   └── discord_utils.py
├── docs/
├── evals/
├── tests/
├── deploy/
├── portfolio/
└── assets/
~~~

## Security and cost notes

- Keep .env and API keys private; do not commit credentials.
- Retrieved local document text is sent to the model as part of the question context.
- LangSmith tracing is disabled by default because traces can contain prompts and retrieved content.
- Web search, model requests, and live evaluations may incur API charges.
- The iteration limit and bounded retries help limit repeated calls during one request.

## Portfolio

A resume-ready description and interview talking points are in [portfolio/discord-ai-assistant.md](portfolio/discord-ai-assistant.md).

## References

- [OpenAI models](https://developers.openai.com/api/docs/models)
- [GPT-6.2 Sol](https://developers.openai.com/api/docs/models/gpt-6.2-sol)
