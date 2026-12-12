-- Design 8: real tools with Supabase (TOOL_BACKEND=supabase).
-- Run in the Supabase SQL editor. Safe to re-run.
--
--   shipments      what track_shipment reads
--   products       the codes a quote may contain
--   team_requests  quotes and tickets: the team's work list. Staff change `status` here.
--                  (tool_actions is the audit log of what the bot did; nobody edits that.)
--
-- Server-only: RLS on with no policies, and only the service-role key gets access.
-- The grants are needed: since 2026-10-30 Supabase gives new tables no API access by itself.

create table if not exists shipments (
  reference   text primary key,               -- 'SHP-48213'
  mode        text not null check (mode in ('sea', 'land')),
  route       text not null,
  status      text not null,
  last_event  text not null,
  eta         date,                           -- null once delivered
  updated_at  timestamptz not null default now()
);

create table if not exists products (
  code    text primary key,                   -- 'OIL-SF-5L'
  name    text not null,
  active  boolean not null default true       -- false: no new quotes
);

create table if not exists team_requests (
  reference        text primary key,          -- what the customer is told: 'Q-3F9A21', 'T-3F9A21'
  idempotency_key  text not null unique,      -- the same request is saved once
  kind             text not null check (kind in ('quote', 'ticket')),
  domain           text not null,
  customer_id      text not null,
  details          jsonb not null,
  contact          text not null default '',  -- '' = the customer gave none
  status           text not null default 'new' check (status in ('new', 'in_progress', 'closed')),
  alerted_at       timestamptz,               -- null = nobody was told yet
  created_at       timestamptz not null default now()
);

-- "What still has to be handled, oldest first?"
create index if not exists team_requests_open
  on team_requests (created_at) where status <> 'closed';

alter table shipments enable row level security;
alter table products enable row level security;
alter table team_requests enable row level security;

revoke all on shipments, products, team_requests from anon, authenticated;
grant select on shipments, products to service_role;
grant select, insert, update on team_requests to service_role;
