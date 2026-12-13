# Omni AI — voice + chat support agent

An AI customer-support agent that answers by **web chat** and **voice calls**, shares one conversation memory across both, and triggers **n8n** workflows (like escalating to a human) when it detects what the customer wants.

> **Demo GIF:** not recorded yet. See [Recording the demo](#recording-the-demo).

## What it does

- **Chat:** `demo.html` (full page) or `widget.js` (a chat bubble you can embed on any site).
- **Voice:** browser calls through [Retell AI](https://www.retellai.com/). Replies stream from GPT-4o sentence by sentence, so speech starts early, and references, dates and prices are turned into words that sound right.
- **Shared memory:** the last 20 messages per customer, stored in Supabase, used by both channels.
- **One conversation graph:** chat and calls run through the same [LangGraph](https://github.com/langchain-ai/langgraph) graph: route, search, tool loop, hand over to a person, and on calls silence, repeats and goodbyes. The [diagram](docs/ARCHITECTURE.md#3c-the-conversation-graph--retellgraphpy) is drawn from the code.
- **Tools** (opt-in, `fmcg`): the model can track a shipment, request a quote and escalate to a person, in chat and in calls. The server makes sure a quote is confirmed in a later message and runs once.
- **Intent → action:** without write tools, hybrid intent detection (keywords plus embeddings) posts one webhook per detected intent to n8n. With them, intents are only recorded.
- **Domains:** one industry per deployment, set with `DOMAIN`: `fmcg` (default), `ecommerce`, `igaming`, `healthcare`, `fintech`, `realestate`, `generic`.

## Architecture

```mermaid
flowchart LR
  B[demo.html / widget.js] -->|POST /chat| S[aiohttp server<br/>retell/server.py]
  B -->|POST /create-call| S
  S <-->|WebSocket, streamed sentences| R[Retell AI voice]
  S --> O[(OpenAI<br/>gpt-4o, embeddings)]
  S --> D[(Supabase<br/>history, analytics)]
  S -. background task .-> N[n8n webhooks]
```

Full walkthrough with request traces, data model and intent flow: **[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)**. How the assistant speaks and when it hands over: **[docs/PERSONA.md](docs/PERSONA.md)**.

## Measured quality

Intent detection is scored on hand-labeled sets, including **holdout sets written before any tuning** ([`evals/`](evals/)).

| Dataset (keyword detector) | Precision | Recall | False triggers* |
|---|---|---|---|
| fmcg (44) | 0.81 | 0.61 | 10% |
| fmcg holdout (21) | 0.83 | 0.71 | 14% |
| ecommerce (50) | 0.88 | 0.38 | 7% |
| ecommerce holdout (21) | 0.91 | 0.67 | 17% |

\*Share of messages with no intent that still fired a webhook. Before tuning, the fmcg holdout was at 57%.

The semantic and hybrid scores are not measured yet. Answer quality (accuracy, grounding) has no eval yet.

## Quick start

Needs Python 3.10+, and keys for OpenAI, Supabase and (for voice) Retell.

```powershell
python -m venv venv; .\venv\Scripts\Activate.ps1; pip install -r requirements.txt
```

```powershell
Copy-Item client-config-template.env .env   # then fill in your keys
```

```powershell
python run.py
```

The server listens on `http://localhost:8080`. Check it with `GET /health`, which returns `{"status": "ok", ...}`. The port is fixed in `retell/server.py`. If another app already uses 8080, `localhost` may reach that app instead, so free the port first.

> **Note:** `demo.html` and `widget.js` point at the deployed backend by default (`API_BASE` in `demo.html`, `data-api` on the widget script tag). To test against your local server, change those to `http://localhost:8080`.

### Database

Run these in the Supabase SQL editor:

1. [`migrations/001_initial_schema.sql`](migrations/001_initial_schema.sql) — conversation history and call mappings
2. [`migrations/002_analytics_tables.sql`](migrations/002_analytics_tables.sql) — analytics and domain configs
3. [`migrations/003_knowledge_base.sql`](migrations/003_knowledge_base.sql) — pgvector knowledge base (`kb_chunks`, search function)
4. [`migrations/004_tool_actions.sql`](migrations/004_tool_actions.sql) — actions the bot takes through tools: pending confirmations, duplicate protection, audit log
5. [`migrations/005_supabase_tools.sql`](migrations/005_supabase_tools.sql) — only for `TOOL_BACKEND=supabase`: shipments, products, and the team's list of quotes and tickets. For the demo rows, then run [`seed_demo_fmcg.sql`](migrations/seed_demo_fmcg.sql)
6. [`migrations/006_server_only_access.sql`](migrations/006_server_only_access.sql) — **required**: closes every table to the public key and lets the server in. Run it after 001 to 004

Then load the knowledge base (re-run after editing `docs/kb/`; only changed sections are re-embedded):

```powershell
python scripts/ingest_kb.py --domain fmcg --dry-run
```

```powershell
python scripts/ingest_kb.py --domain fmcg
```

### Environment variables

| Variable | Required | Purpose |
|---|---|---|
| `OPENAI_API_KEY` | yes | Replies (gpt-4o) and semantic intents (text-embedding-3-small) |
| `SUPABASE_URL`, `SUPABASE_SERVICE_ROLE_KEY` | yes | History, call mappings, analytics, knowledge base, tools. Without them the bot runs with no memory. Use the **secret** key (`sb_secret_...`): it bypasses RLS, and every table is closed to the public key. **Never put it in a frontend** |
| `KB_EMBEDDER` | no | `local` (default, free, needs `requirements-dev.txt`) or `openai` |
| `KB_ENABLED` | no | `1` turns on grounded answers: `/chat` adds numbered sources to the prompt and returns `sources` and `grounded` |
| `TOOLS_ENABLED` | no | `1` lets the LLM call tools on **invented demo data**: shipment tracking, plus quote requests (asks the customer first) and escalation when `SUPABASE_SERVICE_ROLE_KEY` is set and migration 004 has run. Works in chat (`/chat` returns `tools_used`) and in voice calls |
| `TOOL_BACKEND` | no | Where tools run: `demo` (default, invented data), `supabase` (your own tables, migration 005: quotes and tickets become rows in `team_requests`) or `n8n` (the three tool workflows [below](#n8n-workflows), at `N8N_WEBHOOK_BASE`) |
| `SLACK_WEBHOOK_URL` | no | Slack [incoming webhook](https://docs.slack.dev/messaging/sending-messages-using-incoming-webhooks/): tells your team about new quotes and tickets with `TOOL_BACKEND=supabase`. Contains the reference and reason, never customer details. Keep the address secret |
| `KB_MIN_SIMILARITY`, `KB_TOP_K` | no | Default `0.53` and `4`. The threshold is for local bge-small; re-tune with `evals/retrieval_eval.py` before using `openai` |
| `RETELL_API_KEY` | for voice | Creating web calls |
| `RETELL_AGENT_ID` | for voice | Your Retell agent (has a default, but set your own) |
| `PROMPT_VERSION` | no | Use an older or newer prompt, e.g. `v1`, without a code change. Only `fmcg` has versions: [changelog](prompts/fmcg/CHANGELOG.md) |
| `DOMAIN` | no | Industry config; default `fmcg` |
| `N8N_WEBHOOK_BASE` | for n8n | Base URL for intent webhooks and for tools with `TOOL_BACKEND=n8n`; no webhooks fire if unset |
| `ADMIN_API_KEY` | for admin | Bearer key for `/api/analytics/*` and `/api/domains`. Unset = those APIs return 503. Enter it in `admin.html` → Settings |
| `LLM_WS_SECRET` | for voice | Secret path segment in the Retell WebSocket URL (see [Voice locally](#voice-locally)). Unset = voice socket returns 503 |
| `SESSION_SECRET` | yes | Signs customer session tokens from `POST /session`. Unset = sessions return 503 |
| `TRUSTED_PROXY_HOPS` | on Railway | Proxies in front of the server (Railway = `1`). Rate limiting uses the IP they add to `X-Forwarded-For`. Default `0` ignores the header |
| `ALLOWED_ORIGINS` | recommended | Comma-separated browser origins allowed to call the API. Unset = any origin (`*`) |

`CUSTOM_GREETING` and `CUSTOM_SYSTEM_PROMPT` in the template are **not read by the code yet**. The `fmcg` prompt and greeting live in [`prompts/fmcg/`](prompts/fmcg/); the other domains' in [`retell/config.py`](retell/config.py).

### Voice locally

Retell must reach your WebSocket, so expose port 8080 with ngrok:

```powershell
Copy-Item ngrok.example.yml ngrok.yml; ngrok start --all --config ngrok.yml
```

Then, in the Retell dashboard, set your agent's custom LLM WebSocket URL to:

```
wss://<your-ngrok-or-deployed-host>/llm-websocket/<LLM_WS_SECRET>
```

Retell adds `/<call_id>` itself. Retell sends no auth on this socket, so the secret path segment is what keeps strangers out: connections without it are refused before the handshake. Treat the URL like a password.

## Tests and evals

For knowledge-base work, install the dev extras and download the local embedding model once (~65 MB, then everything runs offline):

```powershell
pip install -r requirements-dev.txt; python scripts/download_kb_model.py
```

```powershell
python -m unittest discover -s tests
```

23 offline tests (no API keys needed): prompt building, webhook firing, keyword matching, the embedding cache, and the eval's scoring math.

```powershell
python evals/intent_eval.py --domain fmcg --keyword-only
```

This scores intent detection offline. Drop `--keyword-only` to include semantic and hybrid detection (needs OpenAI credit; embeddings are cached in `evals/.cache/`). Use `--dataset fmcg_holdout` for the holdout set.

## n8n workflows

Import from [`n8n-workflows/`](n8n-workflows/):

| Workflow | Webhook path | Does |
|---|---|---|
| `escalation-workflow.json` | `/escalate` | Tool `escalate_to_human` and the escalate intent: posts to Slack, then confirms |
| `request-quote-workflow.json` | `/request-quote` | Tool `request_quote`: posts to a Slack sales channel, then confirms |
| `track-shipment-workflow.json` | `/track-shipment` | Tool `track_shipment`: template, put in your own tracking API |
| `calendar-booking.json` | `/book-appointment` | Books via Google Calendar |
| `ghl-integration.json` | `/ghl-contact` | Syncs a contact to GoHighLevel |
| `bonus-status-workflow.json` | `/bonus-status` | iGaming bonus lookup |
| `twilio-sms.json` | `/send-sms`, `/missed-call` | SMS via Twilio |
| `lead-gen-pipeline.json` | — (scheduled) | Daily lead scraping to Notion, with email |

After importing, choose your Slack credential and channels, then activate the workflow. The webhooks have no authentication yet, so keep their URLs private.

Intent configs reference 19 webhook paths, but only the 4 intent paths above have workflows. For `fmcg`, only `/escalate` does.

## Deploy

- **Backend:** Railway, start command `python run.py`, with the environment variables above.
- **Frontend:** any static host (`vercel.json` is included). Set `API_BASE` in `demo.html` to your backend URL.

Step-by-step: [`.agents/workflows/deploy.md`](.agents/workflows/deploy.md).

## Known limitations

This is a working prototype, not production-ready yet. The main gaps, each verified in the code:

- **Not tested with a live LLM yet:** the knowledge base and tools are off by default. Retrieval and the server's rules are tested, but not how gpt-4o uses them.
- **Tools run on invented data by default,** and only `fmcg` has tools. Other domains use fire-and-forget intent webhooks.
- **Anonymous customers only:** sessions are server-issued and signed, so a client can't pose as another *browser*, but nothing ties a session to a real logged-in person yet.
- **In-memory rate limiting, synchronous database calls,** and an analytics dashboard that stays empty.

Each has a planned fix with tests.

## Recording the demo

A 2-minute screen capture (for example [ScreenToGif](https://www.screentogif.com/) on Windows), saved as `docs/demo.gif`:

1. Chat: ask a product question, then a shipping question.
2. Voice: start a call and ask the same question, showing that it remembers the chat.
3. Say "I want to speak to a manager" and show the escalation arriving in n8n or Slack.
4. Run the eval command and show the scores.

Then replace the note at the top with `![Demo](docs/demo.gif)`.

## Docs

- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) — how it works
- [docs/kb/](docs/kb/) — the sample knowledge base the bot answers from

## License

MIT
