# Learning Guide

What to understand from this repo, how to answer questions about it, and the stories to tell.
Read with `docs/ARCHITECTURE.md` (how it works) and `docs/UPGRADE_PLAN.md` (what's missing).

## Part 1: 10 concepts

### 1. WebSockets for voice
HTTP is one request, one response. A voice call needs a connection that stays open both ways: Retell keeps sending transcript events, and the server keeps sending reply tokens. That's a WebSocket (`/llm-websocket/<secret>/{call_id}`). The cost: each open call holds a connection and some memory, and the server must handle events arriving while it's still busy (barge-in, pings).

### 2. Streaming responses
With `stream=True`, OpenAI sends the reply token by token (as server-sent events). The server forwards each token to Retell straight away (`llm.py:100`), so the caller hears speech after the *first* tokens, not after the whole answer. Time-to-first-token is what callers feel. Chat doesn't stream here, which is simpler but makes it feel slower.

### 3. Token budgeting and context windows
Every LLM call has a budget: system prompt + history + message + reply. This repo caps history at 10 messages (a sliding window) and replies at 150 tokens. The other options are rolling summaries, retrieval over past messages, and structured memory (saved facts). More context means more cost and latency, and sometimes *worse* answers, because the model gets distracted.

### 4. Hybrid intent detection
**Keywords** are fast, free and explainable, but brittle: they miss paraphrases and fire on look-alike words. **Embeddings** catch meaning ("call off my purchase" = cancel) but cost an API call and need thresholds. Hybrid uses both. Measure each on a labeled set; never guess thresholds.

### 5. Embeddings and cosine similarity
An embedding turns text into a vector, so similar meanings land close together. Cosine similarity (−1 to 1) measures the angle between two vectors. Here, each intent's example phrases are averaged into a "centroid" and compared with the message. A threshold turns that score into yes/no, and that choice trades precision against recall.

### 6. Webhook reliability
A webhook is an HTTP POST to another system (n8n). It can time out, fail, or be delivered twice. Production needs: retries with backoff, a queue so failures aren't lost, **idempotency keys** so repeats are harmless, and checking the response. This repo does none of these yet (fire-and-forget, 5 s timeout).

### 7. Rate limiting
Limits requests per client per time window, to protect cost and uptime. This repo uses an in-memory sliding window keyed by IP. That has three weaknesses: it resets on restart, it isn't shared across instances, and the IP comes from a header the client can fake. The fix is Redis (`INCR` + `EXPIRE`), keyed on the real IP or user ID.

### 8. Multi-tenancy
Serving many companies ("tenants") from one system. Here, one server equals one domain, chosen by the `DOMAIN` env var. True multi-tenancy needs a tenant ID on every request and DB row, isolation (RLS), per-tenant config and keys, and no hidden globals (see the `domain` argument bug fixed in `d583c41`).

### 9. Async I/O and blocking calls
aiohttp runs many requests on one thread by switching tasks whenever one waits on I/O. A *synchronous* call, like supabase-py's `.execute()` here, blocks that thread, so every conversation on that process waits. Fix it with an async client, or `asyncio.to_thread`. Also, `asyncio.create_task` without error handling can fail silently.

### 10. Evals and holdout sets
An eval is a labeled dataset plus a scoring script. Report precision, recall and *false-trigger rate* (wrong actions cost real money). Tune on one set and confirm on a **holdout** you didn't tune on. If only the tuning set improves, you've overfit. See `evals/intent_eval.py`.

## Part 2: 15 interview questions

**1. Walk me through what happens when a user sends a chat message.**
Rate limit → validate and sanitize → load the last 10 messages from Supabase → save the new message → call gpt-4o with system prompt + history + message → save the reply → return it. Intent detection runs in a background task and may fire n8n webhooks. I can point to each step in `server.py:395`.

**2. How do you know the bot is right?**
For intents, I measure it: a labeled eval with a holdout set (precision, recall, false-trigger rate). For answers, honestly, I can't yet, because there's no retrieval and no answer eval. The plan: ground answers in retrieved documents with citations, and score accuracy, grounding and escalation on 50 real questions, with an LLM judge that I spot-check by hand.

**3. How would you scale this to 10,000 concurrent chats?**
First fix the blockers: synchronous DB calls (→ async), in-memory state (→ Redis), and a single process (→ several stateless instances behind a load balancer). The real limit is the LLM provider's tokens per minute, so: request quotas, a cheaper model for simple turns, caching for FAQs, and queues for webhooks. Load-test and watch p95 latency and error rate.

**4. What happens if n8n is down?**
Today: the webhook times out after 5 seconds, it's logged, and the action is lost. The user isn't told, and the bot may already have promised it. Fix: put actions on a durable queue with retries and idempotency keys, make actions tool calls so the model sees the failure ("I couldn't book that, let me get a person"), and alert on failures.

**5. What happens if OpenAI is down or out of credit?**
Chat returns a 500. Voice streams a fixed apology. Semantic intents fail and fall back to keywords (and no longer get stuck off, since the cache fix). Better: a fallback model or provider, a timeout budget, and a graceful message that offers a human, never the raw provider error.

**6. Why keyword *and* embedding intent detection?**
They fail differently. Keywords give 0.88 precision but only 0.38 recall on my ecommerce set: they miss paraphrases. Embeddings should catch paraphrases but need tuned thresholds and an API call. Hybrid covers both, and keywords keep working when the API is down. I'd verify the gain with the eval once semantic runs.

**7. How did you pick the similarity thresholds?**
They were hand-picked (0.74–0.80), and I'd say so. I built a threshold sweep into the eval that shows precision and recall at every value. I'd tune on one split and report on a holdout, because tuning and reporting on the same data inflates the score.

**8. What's the difference between your intents and an agent?**
Today it's a router: a classifier picks an action, the code fires it, and the model never sees the result. An agent lets the model choose tools, see their results, and decide the next step. The upgrade is OpenAI tool calling with confirmation for risky actions.

**9. How do you stop the bot doing something harmful, like cancelling the wrong order?**
Fewer false triggers (measured: 57% → 14% on the fmcg holdout). Confirmation before irreversible actions. Idempotency keys so retries don't double-act. And least privilege: tools can only touch the current customer's data.

**10. How do you handle a long conversation?**
A sliding window of 10 messages. I found the summarization code could never trigger (10 messages ≈ 3,250 tokens against a 4,000-token, 20-message trigger), so I removed it. For long memory I'd store a rolling summary and update it in the background, so it never adds latency.

**11. What's your biggest security concern?**
Identity. The client picks its own `customer_id`, so anyone can read or write another customer's history through the bot. The voice socket has no auth either. Fix: a server-issued signed session token, RLS in Supabase, no internal errors returned to clients, and a CORS allow-list.

**12. How do you make voice feel fast?**
Stream tokens, keep replies short (150 tokens, 2–3 sentences), and avoid blocking calls before the first token. Say a filler line while a tool runs. Handle barge-in by cancelling the old stream when a newer `response_id` arrives, which this code doesn't do yet.

**13. How would you add knowledge from company documents?**
RAG: chunk the docs, embed them, and store them in pgvector. At question time, retrieve the top-k passages, put them in the prompt with numbered sources, and tell the model to answer only from them and cite. If the best score is below a threshold, say "I don't know" and hand off. Measure hit rate@k and grounding.

**14. How do you debug a bad answer in production?**
Today, from logs only, which is weak. With tracing (Langfuse), each turn is a trace: the exact prompt, retrieved passages, tool calls, tokens, latency and cost. Find the bad trace, see which step failed, and add it to the eval set so it can't regress.

**15. What would you do differently if you started again?**
Write the eval set first. Keep one source of truth for intents. Use tool calling from day one. Make identity and tenant ID explicit on every request. Don't ship features without a test that proves they run. Dead summarization and an empty analytics table both shipped because nothing checked them.

## Part 3: 3 STAR stories

### Story 1: Cutting wrong actions with an eval and a holdout set

- **Situation:** the support bot fired n8n webhooks (escalation, cancel) from keyword matches. Nobody had measured how often it was wrong.
- **Task:** measure intent quality and reduce wrong actions without losing real ones.
- **Action:** I built a labeled eval set with traps ("Is the *human* hair wig in stock?", "our relation*ship*"), plus a **holdout set written before any changes**. I grouped the errors by type and wrote general rules: request wording instead of bare words, word-start instead of substring matching. I measured each rule separately, and rejected one that improved only the tuning set and cost a true positive.
- **Result:** on the default fmcg domain's holdout, false triggers fell **57% → 14%** and precision rose **0.65 → 0.83**. Escalation precision went to 1.00 with no lost requests. The eval runs offline in seconds and guards future changes.

### Story 2: Finding bugs by checking what actually runs

- **Situation:** the README listed working features: conversation summarization, intent webhooks, analytics.
- **Task:** verify the system before building on it.
- **Action:** instead of trusting the docs, I logged the exact prompt sent to the LLM and checked trigger conditions. I found the user's message was sent **twice** every turn. Summarization **could never run** (a 10-message cap vs a 20-message trigger). And webhooks re-ran keyword matching for each detected intent: semantic-only intents never fired, and keyword ones fired several times.
- **Result:** three small fixes, each with a test written to fail first. Dead code (176 lines) was removed, and the README was corrected to describe what's real. Lesson: verify behavior at the boundary (prompt, HTTP call), not in the docs.

### Story 3: Silent failures that hide in "working" systems

- **Situation:** the bot appeared to work, but parts of it quietly ran in a degraded state.
- **Task:** find failures that don't show up as errors.
- **Action:** I found three silent fallbacks. (1) A domain without embedding examples quietly borrowed another domain's intents, so it could call webhooks that didn't exist. (2) One failed embeddings call was cached forever, turning semantic detection off until restart. (3) Analytics reported "webhook triggered" whenever a URL was *configured*, not when the call *succeeded*. I made each one fail safe: skip rather than borrow, don't cache errors, record the real result. Each had a test.
- **Result:** the system now does less when something's wrong, but correctly, and the logs and metrics tell the truth. Lesson: fall back only when the fallback is still correct; otherwise fail visibly.
