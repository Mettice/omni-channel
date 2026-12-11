# Design 3: knowledge retrieval (RAG) with pgvector

Status: **proposed, not built.** Plan item 3. Line numbers refer to commit `f3e2c06`.

## 1. The problem

The bot can only repeat its system prompt (finding 1).
- The fmcg prompt is 1,348 characters (`config.py`, `get_system_prompt`). It lists *topics* (shipping, distributors, pricing) but no *facts*: no delivery times, minimum orders or return rules.
- So a question like "how long does sea freight to Lagos take?" gets an invented answer, or a vague one.
- Nothing tells us whether an answer was supported by anything.

**Goal:** answer from the company's own documents, cite them, and say *"I don't know — let me connect you to a person"* when the documents don't cover the question.

## 2. Decisions at a glance

| Decision | Choice | Why |
|---|---|---|
| Vector store | **pgvector in your Supabase** | No new service; vectors sit next to the data; one SQL function does the search |
| Embedding model | **Swappable.** Local `BAAI/bge-small-en-v1.5` via `fastembed` for dev, tests and evals; OpenAI `text-embedding-3-small` in production | Free and offline while OpenAI has no credit; no PyTorch (`fastembed` uses ONNX) |
| Vector size | **384** for both | bge-small is 384 natively; OpenAI's 3-small can be shortened to 384 with its `dimensions` setting. One column and one index fit both |
| Chunking | By markdown heading, about 300–500 tokens, small overlap | Sections are natural answer units; the heading path goes into each chunk for context |
| Search | Vector top-k = 4, with a minimum similarity | Simple first version. Keyword/hybrid search comes later **only if** the eval shows misses (step 3-7) |
| "I don't know" | Two gates: retrieval score, then the prompt rule | Cheap, predictable, and testable without an LLM |
| Knowledge base | ~10 sample markdown docs for the fmcg demo company, **marked as sample content** | The company is fictional, so there are no real docs. You review them |

## 3. How a question flows

```mermaid
sequenceDiagram
  participant B as Browser
  participant S as Server (chat)
  participant E as Embedder
  participant P as Supabase (pgvector)
  participant L as LLM
  B->>S: POST /chat {message} + session token
  par in parallel
    S->>P: load history (last 10)
  and
    S->>E: embed(search query)
    E-->>S: 384 numbers
    S->>P: match_kb_chunks(vector, domain, k=4)
    P-->>S: chunks + similarity
  end
  alt best similarity < threshold
    S->>L: system rules (no sources: greet, else don't-know sentence) + history + message
    L-->>S: greeting, or "I don't know — let me connect you to a person."
    S-->>B: {response, sources:[], grounded:false}
  else relevant chunks found
    S->>L: system rules + numbered sources + history + message
    L-->>S: answer with [1], [2]
    S-->>B: {response, sources:[{n, title, source}], grounded:true}
  end
```

- **Search query:** the latest user message plus the previous user message. This handles follow-ups like "and how long does *that* take?" cheaply. Asking an LLM to rewrite the query is better, but it adds a call; do that only if the eval shows follow-ups failing.
- **Gate 1 (retrieval):** chunks below `KB_MIN_SIMILARITY` (0.53, low on purpose) are kept **out of the prompt**. *Changed in step 3-5:* the LLM is still called, with no sources and a rule: greet if it's small talk, otherwise use the don't-know sentence. The 3-4 eval showed greetings score 0.53-0.56, the same as off-topic questions, so skipping the LLM would have handed "good morning" to a human. Cost: off-topic messages now use an LLM call. If retrieval fails (database down), the same no-sources path runs, so an outage means "I don't know", never guesses.
- **Gate 2 (prompt):** chunks may be related but not answer the exact question. The prompt says: answer **only** from the sources, cite them as `[n]`, otherwise use the exact don't-know sentence. `grounded` is true only if the reply cites at least one source and isn't the don't-know sentence; an uncited answer broke the rule and counts as not grounded.
- **Escalation:** this design only *flags* `grounded=false`. Plan item 5 (handoff) turns it into an escalation.
- **Voice:** the same retrieval runs, but citations aren't read aloud. The prompt asks for "according to our shipping policy…" wording, and the socket is wrapped so any `[n]` the LLM still writes is removed from the stream, even when it arrives split across chunks (`[`, `1`, `]`). The saved reply is the spoken text. *Measured in step 3-6:* retrieval adds a median 123 ms per turn (p90 179 ms): embedding the query takes 5 ms, the rest is the Supabase round trip. The model (1.6 s to load) is warmed up at server start, so the first caller doesn't pay for it. Starting retrieval early on Retell's `update_only` transcript events could hide that delay; not done, because 0.1-0.2 s is small next to the LLM's first token.

## 4. Data model: `migrations/003_knowledge_base.sql`

```sql
create extension if not exists vector;

create table kb_chunks (
  id               bigserial primary key,
  domain           text not null,            -- 'fmcg', 'ecommerce', ...
  source           text not null,            -- 'shipping.md#sea-freight' (for citations)
  title            text not null,            -- 'Shipping › Sea freight'
  chunk_index      int  not null,
  content          text not null,
  content_hash     text not null,            -- skip re-embedding unchanged chunks
  embedding_model  text not null,            -- never compare vectors across models
  embedding        vector(384) not null,
  created_at       timestamptz default now(),
  unique (domain, embedding_model, source)   -- changed in step 3-3, see below
);

create index on kb_chunks using hnsw (embedding vector_cosine_ops);

create function match_kb_chunks(query_embedding vector(384), p_domain text,
                                p_model text, match_count int)
returns table (source text, title text, content text, similarity float)
language sql stable as $$
  select source, title, content, 1 - (embedding <=> query_embedding)
  from kb_chunks
  where domain = p_domain and embedding_model = p_model
  order by embedding <=> query_embedding
  limit match_count;
$$;

alter table kb_chunks enable row level security;   -- no public policies: server-only
```

- **`embedding_model` column:** vectors from different models live in different spaces, so comparing them gives nonsense. Switching models means re-ingesting, and the filter makes mixing impossible.
- **HNSW index:** an approximate nearest-neighbour index. Fast, with very slightly imperfect recall. At about 100 chunks a plain scan would be fine too, but this is the setup that scales.
- **RLS on with no policies:** only the server's **service-role** key (`SUPABASE_SERVICE_ROLE_KEY`) can read or write the table; the anon key the rest of the app uses can't. This also starts fixing the "no RLS" finding for new tables.
- **Changed in step 3-3:** the unique key is `(domain, embedding_model, source)`, not `chunk_index`. Inserting a section shifts every later index, which would have re-embedded unchanged chunks. The real migration is [`migrations/003_knowledge_base.sql`](../migrations/003_knowledge_base.sql).

## 5. Code layout

| File | What |
|---|---|
| `docs/kb/fmcg/*.md` (new) | Sample knowledge base: shipping, distributor program, products, ordering, returns, sustainability, contact. Each file starts with "Sample content for the demo company" |
| `retell/kb/chunker.py` (new) | `chunk_markdown(text, source) -> list[Chunk]`. Pure function, no I/O |
| `retell/kb/embedder.py` (new) | `Embedder` interface with `LocalEmbedder` (fastembed), `OpenAIEmbedder` (`dimensions=384`) and `FakeEmbedder` (deterministic, for tests). Chosen by `KB_EMBEDDER=local\|openai` |
| `retell/kb/retriever.py` (new) | `retrieve(query, domain, k) -> list[Passage]`; calls the SQL function through `asyncio.to_thread`, so the sync Supabase client doesn't block the server (finding 8) |
| `retell/kb/prompting.py` (new) | Builds the numbered sources block plus rules; detects the don't-know sentence; strips citations for voice |
| `scripts/ingest_kb.py` (new) | Reads `docs/kb/<domain>/`, chunks, embeds, upserts. Skips unchanged chunks (hash) and deletes chunks of removed docs. Safe to re-run |
| `retell/server.py` | `chat()` and the voice handler call the retriever; chat returns `sources` and `grounded` |
| `demo.html`, `widget.js` | Show sources under the answer |
| `evals/retrieval_eval.py` (new) | hit@k and MRR on `evals/kb/fmcg_questions.jsonl`; threshold sweep |

## 6. How we'll know it works (evals before tuning)

I'll write the eval questions **before** tuning anything, with a held-out split, the same method that worked for intents.

- **`evals/kb/fmcg_questions.jsonl`**, about 40 questions:
  - **answerable:** with the source section that answers them;
  - **unanswerable:** plausible questions the KB doesn't cover, such as "do you ship to Antarctica?" or a CEO's salary;
  - **follow-ups:** they depend on the previous turn.
- **Retrieval metrics:** hit@4 (is the right section in the top 4?), MRR (how high it ranks), and for unanswerable questions the share correctly falling below the threshold.
- **`KB_MIN_SIMILARITY`** is picked from a threshold sweep on the tuning split, then reported on the held-out split. Never hand-picked.
- **This runs fully offline** with the local embedder (once its model is downloaded). Answer quality (grounding, citation correctness) needs an LLM, so it belongs to plan item 6.

### Results (step 3-4, local bge-small, run `python evals/retrieval_eval.py`)

| | hit@1 | hit@4 | MRR |
|---|---|---|---|
| Tune (19 answerable) | 0.89 | 1.00 | 0.95 |
| Holdout (10 answerable) | 0.90 | 1.00 | 0.93 |

- **Retrieval is good:** the right section is always in the top 4.
- **bge query prefix:** tied on MRR. Kept, because without it one follow-up missed when the previous message wasn't added (small sample: 3 follow-ups).
- **Previous user message in follow-ups:** kept; it's cheap and never hurt.
- **The similarity gate alone can't separate answerable from unanswerable.** Answerable questions score 0.54-0.78, unanswerable ones 0.51-0.64. Hard negatives ("tour of the Hamburg warehouse", 0.618; "jollof rice recipe", 0.635) score higher than real questions ("the juice tastes strange", 0.540). Best tune accuracy is 0.85 at 0.595, a single point with no margin. Holdout scored 1.00 at that value, but one unanswerable question sat 0.004 below it: that's luck, not a result.
- **Consequence for step 3-5:** the score gate is a cheap filter for clearly off-topic questions; the prompt rule ("answer only from the sources, else say you don't know") has to do the real work. A reranker (cross-encoder) would give better-separated scores, if the answer eval shows it's needed.

## 7. Trade-offs to defend

| Choice | Gain | Cost |
|---|---|---|
| Retrieval gate skips the LLM | Cheap, no hallucination, testable | A badly tuned threshold refuses answerable questions: that's what the sweep is for |
| Local embeddings in dev | Free, offline, deterministic evals | Production uses a different model, so **the threshold must be re-tuned for OpenAI** before going live |
| 384 dimensions | One schema for both models | Slightly lower quality than OpenAI's full 1536 (small for short support docs; measurable later) |
| Vector-only search first | Simple | Can miss exact terms (SKUs, product codes). Hybrid (Postgres full-text + RRF) is step 3-7, if the eval shows it |
| Previous-message query | No extra LLM call | Weaker than LLM query rewriting on long follow-ups |
| Retrieved text in the prompt | Grounded answers | Docs could carry prompt injection. Our own KB is low risk, but sources are wrapped in clear delimiters and treated as data |

## 8. Build order (one commit each, tests first)

| Step | What | Needs from you | Effort |
|---|---|---|---|
| 3-1 | Sample KB docs + chunker + tests | Review the sample docs | S |
| 3-2 | Embedder interface: fake + local + OpenAI | OK to add `fastembed` and download the bge-small model (~130 MB, once, from Hugging Face) | S |
| 3-3 | Migration 003 + ingest script | Run the migration in Supabase (or tell me to, through the Supabase connector) | S |
| 3-4 | Retriever + eval questions + retrieval eval + threshold sweep | — | M |
| 3-5 | Chat: sources in prompt, citations, don't-know gate, `sources` in response | — | M |
| 3-6 | Voice: same retrieval, citations stripped, retrieval in parallel with history | — | S |
| 3-7 | *Only if eval shows misses:* hybrid search | — | M |

Steps 3-1 to 3-4 need no OpenAI credit. Steps 3-5 and 3-6 are unit-tested with fakes. **A real answer check needs an LLM**, so that waits for credit (or a stub for the demo).

## 9. Not in scope

- Uploading documents through the admin page (ingestion is a script for now).
- PDFs and web crawling: markdown only.
- Per-tenant knowledge beyond the `domain` column.
- Answer-quality evals (LLM-as-judge): plan item 6.

## Before building: rotate the Supabase key

The Supabase anon key is still in git history (audit, item 1). This design adds a new table, so rotate the key first.
