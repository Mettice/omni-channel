# Architecture

How Omni AI works today, traced from the code. Line numbers refer to commit `d583c41`.

## 1. Overview

- **What:** an AI customer-support agent that answers by **web chat** and **voice calls**.
- **For whom:** small businesses in one industry ("domain") at a time. The default domain is `fmcg`; others are `ecommerce`, `igaming`, `healthcare`, `fintech`, `realestate` and `generic`.
- **Channels:** a full chat/voice page (`demo.html`), an embeddable chat widget (`widget.js`), and browser voice calls through Retell AI.
- **Memory:** both channels share one conversation history per customer ID, stored in Supabase.
- **Actions:** for `fmcg`, the model can track a shipment, request a quote and open a ticket for a person. Quotes and tickets are saved in Supabase, and the team hears about them in Slack.

## 2. Components

```mermaid
flowchart TB
  subgraph Browser
    DEMO[demo.html<br/>chat + voice page]
    WID[widget.js<br/>embeddable chat]
    ADM[admin.html<br/>dashboard, demo only]
    LAND[index.html<br/>landing page]
  end

  subgraph Server["retell/server.py (aiohttp, port 8080, deployed on Railway)"]
    CHAT["POST /chat → chat()"]
    CALL["POST /create-call → create_call()"]
    WS["WS /llm-websocket/{secret}/{call_id} → llm_websocket()"]
    API["/api/analytics/*, /api/domains, /api/voices"]
    PI["_process_intents() (background task)"]
  end

  CFG[config.py<br/>env, prompts, keywords, greetings]
  LLM[llm.py<br/>OpenAI gpt-4o, normal + streaming]
  GRAPH[graph.py + agent.py<br/>LangGraph: route, search, tool loop]
  TOOLS[tools/<br/>confirmation, run once]
  DB[db.py<br/>Supabase history + call mappings]
  EMB[embeddings.py<br/>hybrid intent detection]
  ANA[analytics.py<br/>metrics, partly in memory]
  SUM["summarization.py<br/>REMOVED in c64176b (never ran)"]:::gone

  OAI[(OpenAI API)]
  SB[(Supabase Postgres<br/>migrations/001, 002)]
  RT[Retell AI<br/>speech-to-text, text-to-speech]
  SLACK[Slack]

  DEMO & WID --> CHAT
  DEMO --> CALL --> RT
  RT <--> WS
  ADM --> API
  CHAT & WS --> GRAPH --> LLM --> OAI
  GRAPH -->|TOOLS_ENABLED| TOOLS -. "new quote or ticket" .-> SLACK
  TOOLS --> SB
  CHAT & WS --> DB --> SB
  CHAT & WS --> ANA --> SB
  CHAT & WS -. "asyncio.create_task" .-> PI
  PI --> EMB --> OAI
  PI --> ANA
  API --> SB
  CFG -.-> CHAT & WS & EMB & LLM & DB

  classDef gone stroke-dasharray: 5 5,opacity:0.5
```

| File | Job |
|---|---|
| `retell/server.py` | HTTP and WebSocket routes, validation, rate limiting, CORS, static files |
| `retell/graph.py` | One turn of the conversation, as a LangGraph graph ([3c](#3c-the-conversation-graph--retellgraphpy)) |
| `retell/agent.py` | The model and tools loop, as a second graph |
| `retell/dialogue.py`, `retell/handoff.py` | Rules that need no model: silence, repeats, goodbyes, the open question, handing over to a person |
| `retell/latency.py` | How long each reply took, and a summary for the call |
| `retell/speech.py` | On a call: collects the reply into sentences and makes them sound right ("S H P, 4 8 2 1 3"), and puts the written form back in the transcript |
| `retell/llm.py` | Calls OpenAI chat completions; streaming version passes tokens on as they arrive |
| `retell/db.py` | Reads/writes `player_sessions` and `call_mappings` in Supabase |
| `retell/embeddings.py` | Intent detection: semantic (embeddings) plus keyword matching |
| `retell/analytics.py` | Message/intent metrics to Supabase; active conversations in memory |
| `prompts/fmcg/`, `retell/prompts.py` | Versioned `fmcg` prompt and greeting, and their loader. Rules added for the knowledge base and tools are in `retell/kb/prompting.py` and aren't versioned here |
| `retell/config.py` | Loads `.env`; per-domain system prompts (except `fmcg`), keyword intents, greetings, voices |
| `widget.js` | Floating chat bubble for any website; random session ID in `localStorage` |
| `admin.html` | Dashboard for analytics and domain configs (demo only) |
| `migrations/` | SQL to create the Supabase tables |

## 3. Request traces

### 3a. One web chat message — `chat()` at `retell/server.py:395`

1. **Rate limit** by client IP, 30 requests per minute, in memory (`server.py:89`, `:401`).
2. **Identify the customer** from the signed session token (`Authorization: Bearer …`), never from the body: a missing or bad token gets a 401. Then parse the JSON; message max 2,000 characters.
3. **Sanitize**: strip control characters (`:137`, `:424`).
4. **Start metrics** for this customer (`start_conversation`, `:428`).
5. **Load history**: last 20 messages for this customer from Supabase (`:432`, `db.py:44`).
6. **Save the user message** (`:434`). Done *after* loading, so it isn't sent twice (fixed in `225ea94`).
7. **Run the graph** ([3c](#3c-the-conversation-graph--retellgraphpy)). Its `agent` node calls the LLM with `system prompt + history + user message` (`:438`, `llm.py:43`). gpt-4o, max 150 tokens.
8. **Save the reply** and record response time (`:450-451`).
9. **Start intent detection in the background** (`asyncio.create_task`, `:454`). The reply does not wait for it.
10. **Return** `{"response": ...}` (`:456`).

```mermaid
sequenceDiagram
  autonumber
  participant B as Browser (demo.html / widget.js)
  participant S as chat() server.py
  participant DB as Supabase
  participant L as OpenAI gpt-4o
  participant I as _process_intents (background)

  B->>S: POST /chat {message} + Bearer session token
  S->>S: rate limit, verify token → customer_id, validate, sanitize
  S->>DB: get last 20 messages (player_sessions)
  S->>DB: insert user message
  S->>L: system + history + message
  L-->>S: reply (≤150 tokens)
  S->>DB: insert agent reply + metrics
  S-)I: create_task(message)
  S-->>B: {"response": reply}
  I->>L: embed message (semantic intents)
  I->>DB: record each intent (analytics_intents)
```

### 3b. One voice turn — `llm_websocket()` at `retell/server.py:502`

Before the call: the browser calls `POST /create-call` with its session token; the customer ID comes from the token. The server asks Retell for a web call, stores `call_id → customer_id` in `call_mappings` (`:383`), and returns an access token. The browser starts the call with the Retell SDK. Retell then opens a WebSocket to `/llm-websocket/<LLM_WS_SECRET>/{call_id}`; without the right secret the handshake is refused (403).

When the socket opens, the server asks for the call details, sets two silence reminders, and sends the greeting as reply 0, in one message. Retell doesn't ask for the greeting.

If the connection drops in the middle of a call, Retell opens a new one. The server keeps what it knows about the call for 3 minutes (`CALLS`), so it carries on: no second greeting, and nothing is loaded twice. This is in memory, so it doesn't survive a server restart.

Inside the WebSocket loop:

1. **`call_details`** (`:535`): read `customer_id` from the call metadata; load what was said before this call, once, and save the greeting.
2. **`ping_pong`** (`:554`): reply to keep-alive.
3. **`update_only`** (`:562`): transcript update, ignore.
4. **`response_required`** (`:566`): the user finished speaking.
   - No user text yet → say the greeting again: a new request discards older replies, so it may not have been heard.
   - Otherwise: save the user's words, call OpenAI **with streaming** (`:614`, `llm.py:100`). Each sentence is converted for speech and sent as soon as it's complete (`_SpeakingWS`). Retell waits for a full sentence anyway.
   - What we save, and what the model sees on the next turn, is the written form: `SHP-48213`, not "S H P, 4 8 2 1 3".
   - Save the full reply, then start background intent detection (`:628`).
   - "Say that again" and "that's all, bye" are answered by code, without the model (`dialogue.py`). A goodbye sets `end_call`, and Retell hangs up once it has been spoken.
5. **`reminder_required`**: the caller has gone quiet. The first time, ask "Are you still there?"; the second time, say goodbye and end the call. Nothing is saved.
6. **Call ends**: forget the call and delete its mapping (`_forget_call`).

```mermaid
sequenceDiagram
  autonumber
  participant U as Caller (browser mic)
  participant R as Retell AI
  participant S as llm_websocket() server.py
  participant DB as Supabase
  participant L as OpenAI gpt-4o (stream)
  participant I as _process_intents (background)

  R->>S: opens the WebSocket
  S-->>R: config, silence reminders, greeting (reply 0)
  R->>S: call_details {metadata.customer_id}
  S->>DB: load last 20 messages from before the call
  U->>R: speaks
  R->>S: response_required {transcript, response_id}
  S->>DB: insert user words
  S->>L: system + earlier messages + Retell transcript (stream=True)
  loop each sentence
    L-->>S: tokens
    S->>S: convert for speech
    S-->>R: {response_id, content, content_complete:false}
  end
  S-->>R: {content_complete:true}
  R-->>U: speaks reply (text-to-speech)
  S->>DB: insert agent reply
  S-)I: create_task(words)
```

**How long the caller waits** (`retell/latency.py`). Each reply logs four times, from the moment Retell asks: `ready` (history loaded, words saved), `first words` (the first sentence, perhaps only "One moment, let me check that."), `answer` (the first sentence of the real answer) and `done`. When the call ends, one line gives the typical wait (p50) and the slow ones (p95). The server can't see when the caller stopped speaking or when the voice started, so it also asks Retell for its own end-to-end numbers about 10 seconds after the call.

**When the caller speaks over the bot** (`_stop_reply` in `server.py`). Each reply is its own task, so the server keeps reading Retell's events while it answers. Retell asks for a new reply when the caller speaks again, and throws older replies away. The server then stops the old one: it isn't finished, saved or measured, and an open question stays open. Hanging up does the same.

A quote or ticket that is being sent is the exception: it always runs to the end, and the next reply waits for it. If the same speech asks for the same quote again ("yes"... "please"), it gets the first result instead of a second quote.

A reply that was already sent in full is still saved in full, even if the caller cut it off while it was being spoken. Inside the call this doesn't matter, because the model sees Retell's transcript. A later chat can still read it.

### 3c. The conversation graph — `retell/graph.py`

Chat and calls both run one turn through this LangGraph graph. Dotted arrows are choices; solid arrows always happen. The diagrams are drawn from the code by `python scripts/draw_graph.py`, and a test fails if they are out of date.

<!-- graph:conversation -->
```mermaid
---
config:
  flowchart:
    curve: linear
---
graph TD;
	__start__([<p>__start__</p>]):::first
	route(route)
	check_in(check_in)
	goodbye(goodbye)
	repeat(repeat)
	handoff(handoff)
	retrieve(retrieve)
	agent(agent)
	check_reply(check_reply)
	remember(remember)
	__end__([<p>__end__</p>]):::last
	__start__ --> route;
	agent --> check_reply;
	check_reply --> remember;
	retrieve --> agent;
	route -.-> check_in;
	route -.-> goodbye;
	route -.-> handoff;
	route -.-> repeat;
	route -.-> retrieve;
	check_in --> __end__;
	goodbye --> __end__;
	handoff --> __end__;
	remember --> __end__;
	repeat --> __end__;
	classDef default fill:#f2f0ff,line-height:1.2
	classDef first fill-opacity:0
	classDef last fill:#bfb6fc
```
<!-- /graph:conversation -->

| Node | Job | Calls the model? |
|---|---|---|
| `route` | Chooses the path, with plain rules (`dialogue.py`, `handoff.py`) | No |
| `check_in` | Calls only: "Are you still there?" when the caller goes quiet | No |
| `goodbye` | Calls only: says goodbye and hangs up, after a second silence or "that's all, bye" | No |
| `repeat` | Calls only: says the last reply again | No |
| `handoff` | Asks for a contact, reads a phone number back, or opens a ticket | No |
| `retrieve` | Searches the knowledge base | No |
| `agent` | Runs the second graph below | Yes |
| `check_reply` | On a second "I don't know" in a row, asks for a contact | No |
| `remember` | Notes the open question and the stage | No |

The `agent` node runs the tool loop (`retell/agent.py`), at most three rounds of tools:

<!-- graph:agent -->
```mermaid
---
config:
  flowchart:
    curve: linear
---
graph TD;
	__start__([<p>__start__</p>]):::first
	model(model)
	tools(tools)
	__end__([<p>__end__</p>]):::last
	__start__ --> model;
	model -.-> __end__;
	model -.-> tools;
	tools --> model;
	classDef default fill:#f2f0ff,line-height:1.2
	classDef first fill-opacity:0
	classDef last fill:#bfb6fc
```
<!-- /graph:agent -->

| Node | Job |
|---|---|
| `model` | Asks the LLM for an answer or for tools |
| `tools` | Checks and runs each tool the LLM asked for |

The graph decides what runs next. It is not the safety guard: a customer's confirmation and "run only once" are enforced by `tools/actions.py` and its database table.

## 4. Data model

Migration 006 closes every table to browsers: row-level security is on with no policies, and only the server's secret key has access. So nothing in the database stops the server itself from mixing up two customers; that depends on every query filtering by customer ID. There are no foreign keys and no retention policy.

### `migrations/001_initial_schema.sql`

| Table | Purpose | Key columns | Notes |
|---|---|---|---|
| `player_sessions` | Every chat/voice message | `player_id`, `channel` (`web`/`voice`), `role` (`user`/`agent`), `message`, `created_at` | The name comes from the first (iGaming) version; it holds all customers. Indexed on `player_id` and `created_at DESC` so "last 20 for this customer" is fast. |
| `call_mappings` | Links a Retell `call_id` to a `customer_id` | `call_id` (primary key), `customer_id`, `created_at` | Replaces an old in-memory dict so any server instance can look it up. Deleted when the call ends. Cleanup of stale rows is commented out. |

### `migrations/002_analytics_tables.sql`

| Table | Purpose | Written by | Read by |
|---|---|---|---|
| `analytics_messages` | One row per message: response time, intent, domain | `track_message` (`analytics.py:69`) on every message | nothing yet |
| `analytics_conversations` | One row per finished conversation | `end_conversation` (`analytics.py:127`) — **never called**, so this table stays empty | admin dashboard stats and list |
| `analytics_intents` | One row per detected intent, for statistics. `webhook_triggered` is no longer used | `track_intent` | nothing yet |
| `domain_configs` | Prompt, greeting, colours per domain; seeded with 6 domains | admin `/api/domains` POST/PUT | admin list only. **The bot does not read it**: prompts come from `config.py`. |
| `analytics_daily_stats` + `aggregate_daily_stats()` | Daily roll-up for fast dashboards | the SQL function, if scheduled with a cron job | nothing in the app |

With `TOOL_BACKEND=supabase`, `track_shipment` reads the `shipments` table (migration 005). It returns only the columns a customer may see, because anyone who knows a reference can ask. Quotes and tickets become rows in `team_requests`, the team's work list. If no answer comes back, the same row is sent once more: its unique key makes that safe. If that fails too, the customer hears that it isn't known whether the request went through. After saving, the team gets a Slack message in the background (`SLACK_WEBHOOK_URL`). If Slack fails, `alerted_at` stays empty and the request is still in the table; nothing sends the alert again.

Escalations made through the `escalate_to_human` tool are logged in `tool_actions` (migration 004).

## 5. Actions, handoff and intent detection

**Actions are tools** (`TOOLS_ENABLED=1`, `fmcg` only). The model calls them during its reply, sees the result, and has to ask first for quotes. Writing needs the `tool_actions` table. n8n workflows used to do this; they were removed because three short actions are easier to test and retry safely in Python.

**Intents are only statistics.** After the reply, a detector records what the customer wanted in `analytics_intents`. It never acts on it. The other domains have no tools, so there the bot can only answer.

**Handoff rule** (`retell/handoff.py`). With write tools on, the server also steps in itself, without asking the model:

- The customer asks for a person, or says yes to the bot's offer of one: the server asks once for an email or phone number, then opens a ticket.
- The bot can't answer twice in a row: the server asks for a contact.
- A customer gets one automatic ticket every 2 hours. Asking again returns the same reference.
- In a call, it asks for a phone number and reads it back before opening the ticket. It follows Retell's transcript, so a question the caller never heard doesn't count.
- A contact given for a quote doesn't open a ticket. The server refuses a quote request without an email or phone number.

The rest of this section describes intent detection.

```mermaid
flowchart LR
  M[user message] --> SEM["semantic: detect_intent_semantic<br/>embeddings.py:421"]
  M --> KW["keyword: word-start regex<br/>embeddings.py:497"]
  SEM -->|"best intent with cosine ≥ its threshold"| H[detected list]
  KW -->|"every intent with a keyword hit<br/>(skips ones semantic found)"| H
  H --> LOOP["_process_intents, server.py:459"]
  LOOP --> T[track_intent → analytics_intents]
```

**Semantic.** Each intent has 5–7 example phrases (`INTENT_EXAMPLES`, `embeddings.py:24`). They're embedded once with `text-embedding-3-small` and averaged into one "centroid" vector per intent (`compute_intent_embeddings`, `:384`). The centroids are cached only if every intent succeeded (fixed in `1acf4d7`). For each message: embed it, compute cosine similarity to every centroid, and keep the single best intent above that intent's threshold (0.74–0.80). A domain with no examples (fmcg) skips semantic detection (`e86e935`).

**Keyword.** Each domain has keyword lists (`DOMAIN_INTENTS`, `config.py:163`). Since `e346d08` a keyword must match at the **start** of a word (`\bship` matches "shipping", not "relationship"). Keyword hits get a fixed confidence of 0.5.

**Measured quality** (keyword only; `python evals/intent_eval.py --keyword-only`):

| Dataset | Precision | Recall | False triggers |
|---|---|---|---|
| fmcg (44) | 0.81 | 0.61 | 10% |
| fmcg holdout (21) | 0.83 | 0.71 | 14% |
| ecommerce (50) | 0.88 | 0.38 | 7% |
| ecommerce holdout (21) | 0.91 | 0.67 | 17% |

The semantic baseline is not measured yet (the OpenAI account has no credit).

## 6. Context management

**Today: a sliding window.** `get_customer_messages` returns the last `HISTORY_LIMIT = 20` messages (`config.py:16`, `db.py:44`). Older messages stay in Supabase but are never sent to the model. Worst case, 20 messages is about 6,500 estimated tokens, well within gpt-4o's context.

**On a call**, those messages are loaded once, at the start. The call itself comes from Retell's transcript, not from our saved replies: a saved reply may be one the caller talked over and never heard. The transcript isn't cut, so a detour can't push out a quantity.

**The open question** is the one thing the LangGraph checkpointer remembers between messages (`graph.py`), under one `thread_id` per call or chat customer. If the customer asks something else, the model is told once to come back to it. It is kept in memory, so a restart forgets it, and several server processes wouldn't share it.

**What `smart_context_management` was, and why it's gone.** `summarization.py` tried to summarize older history with gpt-4o-mini when the history passed 4,000 estimated tokens and 20 messages. With the 10-message window of that time, neither condition could ever be met, so it never ran. If it had run, it would have made an extra LLM call on every turn, because the summary was never stored. Its fallback also kept a raw message as if it were a summary. It was removed in `c64176b`.

**If long memory is needed later:** store a rolling summary per customer in the database, and update it in the background after each reply. Then the prompt is `system + stored summary + last N messages`, with no extra latency.
