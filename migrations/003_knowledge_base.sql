-- 003: knowledge base for retrieval (design 3, docs/DESIGN_3_RAG.md)
-- Run in the Supabase SQL editor. Safe to re-run (uses IF NOT EXISTS / OR REPLACE).
--
-- Access: RLS is ON with NO policies, so the anon key (used by browsers and by
-- the rest of the app today) can neither read nor write this table. Only the
-- server's service-role key (SUPABASE_SERVICE_ROLE_KEY, never sent to a browser)
-- can, because the service role bypasses RLS.

create extension if not exists vector;

create table if not exists kb_chunks (
  id               bigserial primary key,
  domain           text        not null,  -- 'fmcg', 'ecommerce', ...
  source           text        not null,  -- 'shipping.md#sea-freight': the citation
  title            text        not null,  -- 'Shipping and delivery › Sea freight'
  chunk_index      int         not null,  -- order within the file (informational)
  content          text        not null,  -- title + body: exactly what was embedded
  content_hash     text        not null,  -- sha256 of content: skip unchanged chunks
  embedding_model  text        not null,  -- e.g. 'local:BAAI/bge-small-en-v1.5'
  embedding        vector(384) not null,
  updated_at       timestamptz not null default now(),
  -- One row per chunk per model. Keyed on source, not chunk_index: inserting a
  -- section shifts later indexes, and that must not force re-embedding.
  unique (domain, embedding_model, source)
);

-- Approximate nearest-neighbour index for cosine distance (<=>).
create index if not exists kb_chunks_embedding_hnsw
  on kb_chunks using hnsw (embedding vector_cosine_ops);

alter table kb_chunks enable row level security;
-- Intentionally no policies: see the note at the top.

-- Top-k chunks for a query vector, within one domain and one embedding model.
-- Never compares vectors from different models (they live in different spaces).
create or replace function match_kb_chunks(
  query_embedding vector(384),
  p_domain        text,
  p_model         text,
  match_count     int default 4
)
returns table (source text, title text, content text, similarity float)
language sql stable
as $$
  select c.source, c.title, c.content, 1 - (c.embedding <=> query_embedding) as similarity
  from kb_chunks c
  where c.domain = p_domain
    and c.embedding_model = p_model
  order by c.embedding <=> query_embedding
  limit least(greatest(match_count, 1), 20);
$$;

-- Only the server may call it.
revoke execute on function match_kb_chunks(vector, text, text, int) from public, anon, authenticated;
