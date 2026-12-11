-- Design 4, step 3: actions the bot takes through tools.
-- One table, three jobs:
--   1. pending confirmations ("Shall I send this quote request?")
--   2. duplicate protection (unique idempotency_key)
--   3. an audit log of every write action, per customer
-- Server-only: RLS on with no policies, so only the service-role key can use it.

create table if not exists tool_actions (
  id               uuid primary key default gen_random_uuid(),
  customer_id      text not null,
  tool             text not null,
  args             jsonb not null,
  args_hash        text not null,          -- sha256 of the canonical JSON args
  status           text not null check (status in ('pending', 'running', 'done', 'failed', 'expired')),
  idempotency_key  text not null unique,   -- the same key never runs twice
  turn_id          text not null,          -- the chat message that proposed or ran it
  result           jsonb,
  created_at       timestamptz not null default now(),
  expires_at       timestamptz             -- pending proposals only
);

-- "Is there a waiting proposal for this customer, tool and arguments?"
create index if not exists tool_actions_pending
  on tool_actions (customer_id, tool, args_hash)
  where status = 'pending';

-- "What did the bot do for this customer?"
create index if not exists tool_actions_customer
  on tool_actions (customer_id, created_at desc);

alter table tool_actions enable row level security;  -- no policies: service-role key only
