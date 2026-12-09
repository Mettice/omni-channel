# Upgrade Plan

Part 1 checks the audit findings against the code. Part 2 is the plan. Nothing in Part 2 is built yet.
Line numbers refer to commit `d583c41`.

## Part 1: Audit findings, verified

| # | Finding | Verdict | Evidence |
|---|---|---|---|
| 1 | No knowledge retrieval; answers come only from the system prompt | **Confirmed** | The prompt is a hard-coded string per domain (`config.py:101`, `:318`). The LLM gets `system + history + message` and nothing else (`server.py:438`, `:614`). There's no retrieval code in `retell/`. |
| 2 | User message saved before history is loaded, so it appears twice | **Confirmed, then fixed** in `225ea94` | Now history is loaded first (`server.py:432`, then save at `:434`; voice `:594` then `:600`). Test: `tests/test_history_dedup.py`. |
| 3 | Intents fire after the reply; the model never sees n8n results | **Confirmed** | `asyncio.create_task(_process_intents(...))` at `server.py:454` and `:628`, *after* the reply is generated. The webhook result only becomes a `bool` for analytics (`server.py:459`). The bot can't say "your booking is confirmed". It can also *promise* an action that never happens. |
| 4 | Keyword intents can fire the wrong action; no confirmation or idempotency | **Confirmed, partly reduced** | Measured false-trigger rate was 36–57%, now 7–17% after `b6838b4`, `96b8508`, `e346d08`. Negation still fails: "I don't want to cancel…" → `cancel`. There's no confirmation step, and the payload has no idempotency key (`intents.py:43`). |
| 5 | `/api/domains` create/update have no auth; CORS is `*` | **Confirmed, with one correction** | Routes have no auth check (`server.py:676-677`); CORS `*` at `:146`. But it does **not** change the live prompt today: it writes `domain_configs`, which the bot never reads (prompts come from `config.py:320`). It would become a real prompt-takeover once prompts move to the DB. The analytics endpoints are also open. The frontends point at a Railway URL (`widget.js:19`), but that service was found **down** on 2026-12-09, so this wasn't reachable there. **Fixed in item 2:** admin key, CORS allow-list. |
| 6 | Error responses return `str(e)` | **Confirmed** | `server.py:214`, `:250`, `:287`, `:392`, `:445`, plus the raw Retell response at `:377`. Example: `/chat` would pass OpenAI's own error text (e.g. "no credits remaining") straight to the end user. |
| 7 | Rate limits and active-conversation metrics live in memory | **Confirmed, and worse** | `_rate_limit_store` (`server.py:86`), `_active_conversations` (`analytics.py:53`). Both grow forever: keys are never removed, and `end_conversation` is never called. `start_conversation` runs on *every* chat message (`server.py:428`), resetting that customer's counters. (Call mappings are already in Supabase, so they're fine.) |
| 8 | Supabase calls are synchronous inside the async server | **Confirmed** (by reading; latency not measured) | `supabase` 2.28.0 `Client` is the sync client (`db.py:31`). Its 12 `.execute()` calls run directly inside async handlers (e.g. `server.py:432`), so each DB round-trip blocks every other chat and call on that process. |
| 9 | `customer_id` comes from the client with no auth | **Confirmed, and worse** | From the body (`server.py:414`) or query string (`:331`). IDs are 8 random base-36 characters from `Math.random` (`demo.html:818`, `widget.js:29`). It isn't only a *write* risk: whatever ID you send, that customer's history goes into the prompt, so you can ask the bot to repeat it. The voice WebSocket has no auth either: anyone can connect to `/llm-websocket/<anything>`, claim any `customer_id` in `call_details` (`:535`), and use your OpenAI key with no rate limit. Retell's docs confirm it sends no auth on this socket; the fix is designed in [DESIGN_2E_SESSIONS.md](DESIGN_2E_SESSIONS.md). |
| 10 | No tests, evals, tracing or Dockerfile; personal files in repo root | **Mostly confirmed** | Before this week: no tests and no evals. Now there are 23 tests and an intent eval harness (keyword-only so far). Still missing: tracing, Dockerfile, CI. The root tracks 20 `.png` files (screenshots, personal images); 14 are deleted locally but still in git. `ngrok.yml` has no token. `scratch/test_openai.py:29` prints the first 10 characters of your API key. |

### Extra findings from this audit

| # | Finding | Evidence |
|---|---|---|
| E1 | **The analytics dashboard is always empty.** `end_conversation` is never called, so `analytics_conversations` never gets a row. | `analytics.py:127`; no callers in `server.py` |
| E2 | **15 of 19 webhook paths have no workflow.** For fmcg (the default domain), only `/escalate` exists. The escalation workflow writes to an `escalations` table that no migration creates. | `config.py:163` vs `n8n-workflows/*.json` |
| E3 | **Voice can't be interrupted.** The token stream is awaited inside the WebSocket read loop, so new events (barge-in, pings) wait until the reply ends. | `server.py:614` inside the loop that starts at `:520` |
| E4 | **The rate limit can be bypassed** by sending a fake `X-Forwarded-For` header. | `server.py:155` |
| E5 | **Dashboard date filter is probably broken.** `"now() - interval '7 days'"` is sent as a literal string to PostgREST, not as SQL. Not verified against a live DB. | `analytics.py:221` |
| E6 | Two separate intent definitions (`DOMAIN_INTENTS` keywords and `INTENT_EXAMPLES` phrases) can drift apart. fmcg already has keywords but no examples. | `config.py:163`, `embeddings.py:24` |

## Part 2: Plan

The order is yours. Effort: **S** ≈ under 1 day, **M** ≈ 1–3 days, **L** ≈ 3+ days.

```mermaid
flowchart LR
  P1[1 Cleanup + README] --> P2[2 Security]
  P2 --> P3[3 Retrieval RAG]
  P2 --> P4[4 Tool calling]
  P3 --> P5[5 Handoff rule]
  P4 --> P5
  P8[8 pytest + mocks] -. supports .-> P3 & P4
  P6[6 Evals] -. measures .-> P3 & P4 & P5
  P7[7 Langfuse tracing] -. feeds .-> P6
  P2 -. then .-> P9[9 Docker + shared state]
```

---

### 1. Repo cleanup + README with a 2-minute demo GIF — **S**

- **What:** remove personal images and screenshots from git; move `scratch/` out (or gitignore it); keep `ngrok.yml` only as `ngrok.example.yml`. Rewrite the README around what's real: architecture link, measured eval numbers, a demo GIF, and "how to run in 3 commands".
- **Why:** an interviewer opens the repo root first. Personal files and features that don't work (summarization, admin prompt editing) hurt credibility more than missing features.
- **How:** `git rm` the `.png` files; add `docs/demo.gif`; update `.gitignore` (`scratch/`, `*.png` in root); rewrite `README.md` to match `docs/ARCHITECTURE.md`. Optionally drop `index.html`'s sales landing page into `site/`.
- **Test:** fresh clone → follow the README exactly → server starts and `GET /health` returns `ok`. Check the README for claims the code doesn't back up.
- **Note:** the old Supabase anon key stays in git history. Rotating it in the Supabase dashboard is the real fix. Rewriting history is optional.

### 2. Security: admin auth, CORS allow-list, generic errors — **S–M**

> **Status (2026-12-09):** done: generic errors (`eb5b2c2`), CORS allow-list (`9891e7b`), admin key (`2b1a981`), real client IP (`57497e3`). Signed sessions and WebSocket auth: built from [DESIGN_2E_SESSIONS.md](DESIGN_2E_SESSIONS.md). Item 2 is complete.

- **What:**
  - An `ADMIN_API_KEY` header check on `/api/domains*` and `/api/analytics*`.
  - CORS from an `ALLOWED_ORIGINS` env list.
  - `str(e)` replaced by a generic message plus a request ID; full details go to the log only.
  - Rate limit keyed on the real client IP (only trust `X-Forwarded-For` from Railway's proxy).
  - Signed customer sessions so a client can't pick someone else's `customer_id` (finding 9).
  - Rate limiting on the WebSocket.
- **Why:** findings 5, 6 and 9 plus E4. This is the first question in any production review: "who can call this, and what can they see?"
- **How:**
  - `server.py`: an aiohttp middleware for auth and CORS; one error helper; `_get_client_ip`.
  - New `POST /session` that issues a signed token (HMAC or JWT) containing a server-generated customer ID. `/chat` and `/create-call` then require that token, and `demo.html` and `widget.js` send it.
  - Turn on Supabase RLS.
- **Test:** unit tests for no key → 401, wrong origin → no CORS header, a forced exception → body has no internal text, forged `X-Forwarded-For` → still rate limited, a token for user A can't read user B's history.

### 3. Knowledge retrieval (RAG) with citations and "I don't know" — **L**

> **Status (2026-12-09):** pgvector chosen; designed in [DESIGN_3_RAG.md](DESIGN_3_RAG.md), not built.

- **What:** retrieve passages from the company's real documents and answer only from them, citing sources. If nothing relevant is found, reply "I don't know — let me connect you to a person" and trigger escalation.
- **Why:** finding 1. Without it, the bot can only repeat its prompt, or make things up. Grounding is the core of a trustworthy support agent.
- **How:**
  - A small `Retriever` interface in a new `retell/retrieval.py`: `search(query, domain, k) -> list[Passage(text, source, score)]`. That lets you swap backends:
    - **Option A, pgvector in Supabase (recommended default):** a `documents` table (`domain, source, chunk, embedding vector(1536)`) plus a migration `003_documents.sql`, an ingestion script `scripts/ingest.py` (chunk → embed → insert), and a SQL similarity function.
    - **Option B, your Advance-Smart-RAG-search-Engine:** an HTTP adapter class. I haven't seen that repo, so its API, latency and auth still need checking before committing to it.
  - `server.py`: retrieve before the LLM call; add the passages to the prompt with numbered sources.
  - `config.py`: a prompt rule to "answer only from sources, cite [n], else say you don't know".
  - A relevance threshold decides "nothing found → don't-know path".
- **Test:** unit test with a fake retriever (passages in → citations out; no passages → don't-know + escalate). Retrieval quality is measured in item 6 (hit rate@k, grounded-answer rate).
- **Trade-off to discuss:** retrieval adds about 100–300 ms. For voice, start retrieval in parallel with loading history, and keep k small.

### 4. Tool calling instead of fire-and-forget intents — **L**

- **What:** expose actions as OpenAI function-calling tools (`get_order_status`, `book_appointment`, `escalate_to_human`, …). The model decides when to call one, the server runs it (n8n webhook or API), and the model **sees the result** before replying. Risky actions (cancel, refund, book) need an explicit "yes" first.
- **Why:** finding 3, finding 4 and E2. The bot can say "your booking is confirmed for 3 pm" only if it saw that result. This is the step from "router" to "agent".
- **How:**
  - A new `retell/tools.py` with tool JSON schemas and handlers. Each handler calls `intents.trigger_intent_webhook`, extended to return n8n's response body and to send an `Idempotency-Key`.
  - `llm.py`: a tool loop (call → tool results → call again, max 3 rounds), in both the streaming and non-streaming versions.
  - A `requires_confirmation` flag per tool: the first call returns "ask the user to confirm X". Only after a "yes" does the tool run (state kept in a `pending_actions` table).
  - Keep keyword/semantic detection only as a fallback or for analytics.
  - Remove webhook paths that have no workflow, or add the workflows.
  - Voice: say a short filler line ("let me check that…") while the tool runs.
- **Test:** mock the LLM to request a tool → assert the handler is called once with the right args, and the result is in the second LLM call. A risky tool without confirmation → no webhook. The same idempotency key twice → one action. Eval cases in item 6 check "should call tool X".

### 5. Human handoff rule — **M**

- **What:** escalate automatically when (a) retrieval finds nothing relevant, (b) the model's answer isn't grounded, (c) the customer is angry or asks for a human, or (d) the same issue repeats 3 times. Tell the customer what happens next.
- **Why:** a good support bot knows its limits. Escalating late loses customers; escalating everything costs money.
- **How:** a `should_escalate(context) -> (bool, reason)` function in a new `retell/handoff.py`, combining retrieval score, the `escalate` tool call, a cheap sentiment signal, and a repeat counter. The escalation tool sends the reason and the last N messages to the existing `/escalate` workflow. Add the missing `escalations` table migration.
- **Test:** table-driven unit tests for each trigger. Eval cases marked `should_escalate` check precision and recall of handoffs.

### 6. Evals: 50 real support questions — **M**

- **What:** `evals/questions.jsonl` with fields `question, expected_answer (or key facts), should_escalate, should_refuse, expected_tool, sources`. A script `evals/agent_eval.py` scores **accuracy** (LLM-as-judge against key facts), **grounding** (answer supported by retrieved sources), **escalation** precision and recall, **refusal** correctness, **latency** p50/p95 and **cost** per answer. The scores go in the README.
- **Why:** "how do you know the bot is right?" is the most important interview question. A measured number beats any claim.
- **How:** reuse the `evals/intent_eval.py` pattern (cached, deterministic, holdout split). Questions should come from real sources: the company's FAQ, past tickets, or questions a real person wrote. Don't let the model write the test. Use a fixed judge prompt, and spot-check the judge by hand on 10 items.
- **Test:** unit tests for the scoring math (like `tests/test_intent_eval_metrics.py`), and a small `--smoke` mode for CI.
- **Blocked on:** OpenAI credits (also needed for the pending semantic intent baseline).

### 7. Tracing with Langfuse — **S–M**

- **What:** one trace per chat message or voice turn, with spans for history load, retrieval, each LLM call (prompt, tokens, latency, cost), tool calls and webhooks.
- **Why:** you can't debug or improve what you can't see. Traces also feed the eval set, since bad real conversations become new test cases.
- **How:** add `langfuse` to `requirements.txt`; wrap `generate_response`, `generate_response_streaming` and `get_embedding` in `llm.py` / `embeddings.py`; pass a trace ID from `chat()` / `llm_websocket()`. Env: `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY`, `LANGFUSE_HOST`. Make it a no-op when the keys are missing, so tests stay offline.
- **Test:** unit test with tracing disabled (no network) and with a fake client (asserts one generation span per LLM call with token counts).

### 8. Tests (pytest) for validation, intents, handlers — **S–M**

- **What:** move the 23 `unittest` tests to pytest (it runs them as they are), and add tests for validation and sanitizing, rate limiting, CORS and auth, and both handlers with the LLM and DB mocked. Add GitHub Actions to run them on every push.
- **Why:** every later change (RAG, tools, handoff) touches `server.py`. Tests make those changes safe.
- **How:** `requirements-dev.txt` (`pytest`, `pytest-asyncio`, `pytest-aiohttp`); `tests/conftest.py` with fakes for DB, LLM and webhooks, reusing the ones already in `tests/`; `.github/workflows/ci.yml`. "Summarisation" tests aren't needed: that module was removed.
- **Test:** CI is green; coverage report for `retell/`.

### 9. Dockerfile + docker-compose; shared state — **M**

- **What:** a `Dockerfile` (slim Python, non-root user, `python run.py`), plus `docker-compose.yml` with the app, Redis and optionally n8n. Move rate limits and active-conversation state to Redis (or Supabase). Make Supabase calls non-blocking.
- **Why:** findings 7 and 8. Two instances, or a restart, currently break rate limits and metrics, and one slow DB call stalls every conversation.
- **How:** a new `retell/state.py` backed by Redis (`INCR` + `EXPIRE` for rate limits; hashes with TTL for conversations). For Supabase, wrap calls with `asyncio.to_thread` (smallest change) or switch to supabase-py's async client. Call `end_conversation` on idle timeout or WebSocket close (fixes E1).
- **Test:** two app containers behind one Redis → the rate limit holds across both. A load test (e.g. `locust`) shows p95 latency before and after the non-blocking DB change.

### Not in your list, but worth adding

| Item | Why | Effort |
|---|---|---|
| Voice barge-in (E3) | Run streaming as a cancellable task; cancel it when a newer `response_id` arrives | M |
| Fix analytics (E1, E5) | Otherwise the dashboard numbers are fiction | S |
| One source of truth for intents (E6) | Generate keywords and examples from one per-domain file | S |
