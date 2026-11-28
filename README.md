# Discord AI Assistant

OpenAI-powered Discord **agent** with persistent per-user context, local RAG over files in `docs/`, and web search — the model decides for itself which sources a question needs.

![Demo](assets/demo.gif)
![Architecture](assets/architecture.png)

## Project Highlights

- Built a Discord AI assistant that supports slash commands, mentions, DMs, local document RAG, and web-grounded answers.
- **Implemented an agent loop so the model routes its own retrieval** — it decides whether a question needs the local knowledge base, live web search, both, or neither, instead of the user picking a slash command.
- Implemented durable conversation memory per `(server, channel, user)` and LangGraph SQLite checkpoints so context and paused approvals survive bot restarts.
- Added bounded retries for transient OpenAI connection, timeout, rate-limit, and server errors; permanent request/authentication errors fail immediately.
- Added an administrator-approved announcement workflow: the AI drafts, Discord admins review, and the bot publishes only after approval.
- Added opt-in LangSmith tracing and a route-selection evaluation dataset with an optional live-model runner.
- Built a lightweight NumPy vector retrieval pipeline for TXT, PDF, JSON, JSONL, and CSV knowledge files.
- Containerized the bot with Docker Compose and deployed it to a Google Cloud Free Tier VM for 24/7 operation.
- Added CI, unit tests, Docker deployment scripts, and cloud deployment documentation.

## The Agent Loop

Originally the user chose the retrieval strategy by picking a command: `/rag` searched
local documents, `/web` searched the internet. The routing decision lived with the human,
and the program just followed a fixed path.

`/ask` and mentions now run a LangGraph agent loop instead. The model is given two tools and
decides what to do with them:

```
使用者:「Arena Breakout 的保險機制怎麼運作?最近改版有動到嗎?」
   → search_local_docs("保險機制怎麼運作")   # 遊戲機制 → 本地 FAQ
   → web_search("Arena Breakout 最新改版")    # 時效性 → 網路
   → 整合兩邊資料後回答
```

A single question can now span both sources, which the old command-based routing could
not express. The agent now expresses that cycle as an explicit LangGraph state graph:

```text
START → agent → tools → agent → ... → answer → END
                    └─ iteration limit → END
```

- `agent` calls the OpenAI Responses API and either stores the final answer or routes the requested calls to `tools`.
- `tools` executes every requested client-side tool and appends its result with the matching `call_id`.
- The graph returns to `agent` so the model can use the result to decide what happens next.
- `AGENT_MAX_ITERATIONS` remains a cost guardrail; the graph routes to a clear limit response when reached.
- SQLite conversation memory keeps recent turns across restarts, scoped by guild, channel, and user.
- LangGraph SQLite checkpoints preserve in-flight state. Completed Q&A checkpoints are deleted after responding; `/announce` checkpoints remain while waiting for review and are deleted after the decision.
- `AGENT_RETRY_ATTEMPTS` bounds retries for transient OpenAI failures; tool errors remain visible to the model as results so it can recover.
- LangSmith tracing is opt-in. Traces can include prompts, retrieved document text, and tool inputs/outputs, so enable it only when that data handling is acceptable.

**How many times the model is called, and when to stop, is decided by the model rather
than hard-coded** — that property is what separates an agent from a normal LLM application.

Design decisions worth noting:

- **Not everything should be a tool.** Summarising the conversation was rejected as a tool
  because the history is already in context — the model can do it unaided, and a redundant
  tool is prompt overhead plus one more thing to misuse.
- **Destructive actions stay as commands.** `memory.clear()` has no undo, so it remains
  `/forget`. A probabilistic judgement should not be able to wipe a user's history because
  it misread "you don't need to remember that".
- **Tool errors are returned as results, not raised.** A failed lookup comes back as text
  the model can read ("查不到,可以改用網路搜尋"), so it recovers instead of the
  conversation dying.
- **Relevance scores are passed through to the model**, so it can hedge on weak matches
  rather than stating them as fact.
- **`AGENT_MAX_ITERATIONS` is a cost guardrail** against a model that keeps searching.

`/rag` and `/web` are deliberately kept so the old fixed routing and the new agent routing
can be compared side by side.

## Features

- `/ask`: the agent decides whether to use local docs, web search, both, or neither.
- `/web`: forces OpenAI web search for fresh facts and source-backed answers.
- `/rag`: answers from your local `docs/` knowledge base.
- `/sources`: shows the most relevant local RAG sources for a query.
- `/summarize`: summarizes your recent conversation with the bot.
- `/forget`: clears your memory for the current channel.
- `/announce`: generates an announcement draft in the current server channel; a server manager must approve it before publication.
- `/reload_rag`: reloads an already-built RAG index without restarting the bot.
- Mention or DM the bot to ask naturally.

## Project Structure

```text
.
├── bot.py                  # Discord entrypoint
├── rag_index.py            # RAG index build entrypoint
├── rag_module.py           # Backward-compatible RAG import wrapper
├── discord_ai_bot/
│   ├── agent.py            # LangGraph workflow: model-driven tool routing
│   ├── agent_tools.py      # Tool schemas and implementations
│   ├── approvals.py        # Persisted human approval workflow and SQLite ledger
│   ├── config.py           # Environment settings
│   ├── indexing.py         # Document loading, chunking, embedding
│   ├── memory.py           # Per-user conversation memory
│   ├── openai_service.py   # Single-shot Responses API path (/web, /summarize)
│   ├── rag.py              # Local vector retrieval and grounded answers
│   └── discord_utils.py    # Discord formatting helpers
├── docs/                   # TXT, PDF, JSON, JSONL, CSV knowledge files
├── rag_store/              # Generated vectors and metadata
├── tests/                  # Offline unit tests
├── evals/                  # Route-selection cases and optional live-model runner
├── deploy/                 # Google Cloud deployment scripts
├── portfolio/              # Resume and portfolio-ready project copy
└── assets/                 # Demo media
```

## Setup

1. Create a Discord app and bot in the Discord Developer Portal.
2. Enable `Message Content Intent` for mention/DM support.
3. Invite the bot with `bot` and `applications.commands` scopes.
4. Copy `.env.example` to `.env` and fill in your secrets.

```powershell
python -m venv .venv
.\.venv\Scripts\activate
pip install -r requirements.txt
```

## Environment

```env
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
```

The examples use GPT-6.2 Sol, which supports the Responses API tools used by this project. Model availability depends on your OpenAI API account. GPT-6.2 Sol costs more per token than GPT-4o mini, so check current pricing before running the bot.

`AGENT_MAX_ITERATIONS` caps how many times the agent loop may call the model for a single
question. It is a cost guardrail: without it, a model that keeps requesting tools would
run up API charges indefinitely.

`AGENT_RETRY_ATTEMPTS` controls retries for transient OpenAI failures only. `AGENT_STATE_DIR`
stores the SQLite conversation memory, LangGraph checkpoints, and approval ledger; back up
this directory to preserve memory and pending approvals. The SQLite checkpointer suits this
single-bot deployment; use a shared production database if running multiple bot replicas.

LangSmith tracing is disabled by default. To enable it, set `LANGSMITH_TRACING=true`,
`LANGSMITH_API_KEY`, and optionally `LANGSMITH_PROJECT` or `LANGSMITH_ENDPOINT`. A trace can
contain user prompts, retrieved documents, and tool input/output, so review your data handling
requirements before enabling tracing.

`WEB_SEARCH_MODE` applies to the legacy single-shot path (`/web`, `/summarize`):

- `auto`: the model is given web search and decides when it is needed.
- `always`: answers on that path can always use web search.
- `off`: disables web search except `/web`, which still forces it.

The agent path (`/ask`, mentions, DMs) always offers both tools and lets the model choose.

## Evaluation

The deterministic test suite checks routing mechanics, retries, checkpoint persistence, and
approval pause/resume without calling an LLM. `evals/agent_cases.jsonl` contains representative
route-selection cases. To compare those cases against the configured live model (this makes
OpenAI API calls and can incur charges), run:

```powershell
python -m evals.run_agent_eval
```

Use `--output evals/results.json` to save results locally; evaluation output is git-ignored.

The live runner checks tool-route selection only. Answer faithfulness and citation quality still
need human review against the retrieved sources.

Optional web filters:

```env
WEB_SEARCH_ALLOWED_DOMAINS=
WEB_SEARCH_BLOCKED_DOMAINS=reddit.com,quora.com
```

## Build RAG Index

Put files into `docs/`, then run:

```powershell
python rag_index.py
```

The indexer supports `.txt`, `.pdf`, `.json`, `.jsonl`, and `.csv`. It writes normalized vectors to `rag_store/vectors.npy` and metadata to `rag_store/meta.json` plus `meta.pkl` for compatibility.

## Run

```powershell
python bot.py
```

## Docker

```powershell
docker build -t discord-ai-assistant .
docker run --env-file .env -v ./agent_state:/app/agent_state discord-ai-assistant
```

`.dockerignore` excludes `.env`, virtual environments, caches, and generated RAG indexes from the build context.

For a background process that restarts automatically while the host is online:

```powershell
docker compose up -d --build bot
docker compose logs -f bot
```

Rebuild the RAG index inside Docker:

```powershell
docker compose --profile tools build indexer
docker compose --profile tools run --rm indexer
docker compose restart bot
```

To keep the bot online when your own computer is shut down, deploy the same Compose setup to an always-on host. For a free VM path, use Google Cloud Free Tier; see [deploy/google/README.md](deploy/google/README.md) and [DEPLOYMENT.md](DEPLOYMENT.md).

## How Context Works

Discord does not automatically give the bot previous messages as model context. The bot must store and resend the relevant history itself.

This project now keeps a short memory per `(server, channel, user)`, so one user's follow-up questions do not leak into another user's context. `/ask`, `/web`, `/rag`, mentions, and DMs all share the same memory path.

## Testing

```powershell
pip install -r requirements-dev.txt
pytest -q
ruff check .
```

The agent tests use a stub OpenAI client, so the suite runs offline and costs nothing.
They cover the loop's control flow — when it continues, when it stops, `call_id` pairing,
parallel tool calls, the iteration cap, and that malformed tool arguments come back as a
result the model can recover from rather than an exception that kills the conversation.
Model answer *quality* is probabilistic and deliberately not asserted on.

GitHub Actions is configured in `.github/workflows/ci.yml` to run ruff, compile checks, and tests on push and pull requests.

## Resume / Portfolio

Resume-ready project descriptions are available in [portfolio/discord-ai-assistant.md](portfolio/discord-ai-assistant.md).

## Notes

- Keep `.env` private. Do not commit real Discord or OpenAI keys.
- `rag_store/` is generated output and should not be committed.
- Web search can increase API cost, especially when `WEB_SEARCH_MODE=always`.
- For factual questions, the bot is instructed to cite web sources when web search is used and to say when information is uncertain.
