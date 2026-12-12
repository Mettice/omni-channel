-- Every table belongs to the server; browsers get nothing.
-- Run in the Supabase SQL editor after 001 to 004. Safe to re-run.
--
-- Fixes two opposite problems in 001 to 004. Which one you have depends on whether the
-- project gives new tables API access by itself (Supabase is turning that off):
--   it does:  anyone with the public key can read and change customer conversations
--   it doesn't:  nobody can use the tables, not even our server
--
-- After this the server needs SUPABASE_SERVICE_ROLE_KEY. The public key opens nothing.
-- A new table needs the same three steps in its own migration: RLS on, revoke, grant.

alter table player_sessions enable row level security;
alter table call_mappings enable row level security;
alter table analytics_messages enable row level security;
alter table analytics_conversations enable row level security;
alter table analytics_intents enable row level security;
alter table analytics_daily_stats enable row level security;
alter table domain_configs enable row level security;
alter table kb_chunks enable row level security;
alter table tool_actions enable row level security;
-- Intentionally no policies: the service role bypasses RLS, everyone else is refused.

revoke all on player_sessions, call_mappings, analytics_messages, analytics_conversations,
  analytics_intents, analytics_daily_stats, domain_configs, kb_chunks, tool_actions
  from anon, authenticated;

-- Only what the server does with each table
grant select, insert on player_sessions, analytics_messages, analytics_conversations, analytics_intents
  to service_role;
grant select, insert, update on domain_configs, tool_actions to service_role;
grant select, insert, update, delete on call_mappings, kb_chunks to service_role;

-- Tables with a counting id: an insert also needs the counter
revoke all on sequence player_sessions_id_seq, analytics_messages_id_seq, analytics_conversations_id_seq,
  analytics_intents_id_seq, analytics_daily_stats_id_seq, domain_configs_id_seq, kb_chunks_id_seq
  from anon, authenticated;
grant usage on sequence player_sessions_id_seq, analytics_messages_id_seq, analytics_conversations_id_seq,
  analytics_intents_id_seq, domain_configs_id_seq, kb_chunks_id_seq
  to service_role;

-- 003 took the knowledge-base search away from everyone, so the server needs it back by name
grant execute on function match_kb_chunks(vector, text, text, int) to service_role;
revoke execute on function aggregate_daily_stats(date) from public, anon, authenticated;
