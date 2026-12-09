-- Searches from the Claude connector (services/mcp) in the question log.
--
-- Claude writes those answers itself, so a row from the connector holds the
-- question, the market and the documents found, with an empty answer:
--   channel  = 'claude' (the web chat's rows are 'web')
--   coverage = 'searched' when passages were found, 'no_hits' when none were.
-- Still anonymous: nothing identifies who asked.
--
-- Files in this directory only run on a fresh Postgres volume, so apply this to
-- an existing database by hand:
--   docker compose exec -T postgres psql -U postgres -d postgres \
--     < db/migrations/07-search-log.sql

ALTER TABLE answer_log ADD COLUMN IF NOT EXISTS channel TEXT NOT NULL DEFAULT 'web'
    CHECK (channel IN ('web', 'claude'));

ALTER TABLE answer_log DROP CONSTRAINT IF EXISTS answer_log_coverage_check;
ALTER TABLE answer_log ADD CONSTRAINT answer_log_coverage_check
    CHECK (coverage IN ('answered', 'partial', 'not_covered', 'no_hits', 'searched'));
