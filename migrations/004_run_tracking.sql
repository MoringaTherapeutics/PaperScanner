-- Run tracking: every run leaves a record from its first second, not only when it finishes.
ALTER TABLE execution_log ADD COLUMN IF NOT EXISTS status text;
ALTER TABLE execution_log ADD COLUMN IF NOT EXISTS stage text;
ALTER TABLE execution_log ADD COLUMN IF NOT EXISTS heartbeat_at timestamptz;
ALTER TABLE execution_log ADD COLUMN IF NOT EXISTS trigger text;
ALTER TABLE execution_log ADD COLUMN IF NOT EXISTS run_url text;
UPDATE execution_log SET status = CASE WHEN errors IS NULL THEN 'completed' ELSE 'completed_with_errors' END
WHERE status IS NULL AND finished_at IS NOT NULL;

CREATE TABLE IF NOT EXISTS run_events (
    event_id  bigserial PRIMARY KEY,
    exec_id   bigint NOT NULL REFERENCES execution_log(exec_id),
    at        timestamptz NOT NULL DEFAULT now(),
    level     text NOT NULL CHECK (level IN ('info','warning','error')),
    stage     text,
    ref_id    text,                                   -- publication_id or search run_id
    message   text NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_run_events_exec ON run_events(exec_id, event_id);
ALTER TABLE run_events ENABLE ROW LEVEL SECURITY;     -- the scanner connects as owner; the public API gets nothing

-- Two steps on purpose: rows saved before this migration keep NULL instead of a made-up time.
ALTER TABLE studies ADD COLUMN IF NOT EXISTS created_at timestamptz;
ALTER TABLE studies ALTER COLUMN created_at SET DEFAULT now();
ALTER TABLE extracts ADD COLUMN IF NOT EXISTS created_at timestamptz;
ALTER TABLE extracts ALTER COLUMN created_at SET DEFAULT now();
ALTER TABLE measurements ADD COLUMN IF NOT EXISTS created_at timestamptz;
ALTER TABLE measurements ALTER COLUMN created_at SET DEFAULT now();

INSERT INTO schema_migrations(version) VALUES ('004') ON CONFLICT DO NOTHING;
