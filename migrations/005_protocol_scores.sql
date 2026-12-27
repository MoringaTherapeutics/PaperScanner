-- Protocol scoring, one row per study plus one row per step with the quote that earned the credit.
CREATE TABLE IF NOT EXISTS protocol_scores (
    study_id          text PRIMARY KEY REFERENCES studies(study_id),
    steps_score       numeric(3,1) NOT NULL CHECK (steps_score BETWEEN 0 AND 10),
    pitfall_intensity smallint NOT NULL CHECK (pitfall_intensity BETWEEN 0 AND 3),
    protocol_strength numeric(3,1) NOT NULL CHECK (protocol_strength BETWEEN 0 AND 10),
    pitfalls          text NOT NULL,
    score_rationale   text NOT NULL,
    steps_rationale   text NOT NULL,
    techniques_used   text NOT NULL,
    protocol_endpoints text NOT NULL,
    protocol_title    text NOT NULL,
    protocol_details  text NOT NULL,
    study_architecture text NOT NULL,
    rubric_version    text NOT NULL,
    scored_by         text NOT NULL,
    scored_at         timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS protocol_steps (
    study_id  text NOT NULL REFERENCES studies(study_id),
    step_id   integer NOT NULL,
    credit    text NOT NULL CHECK (credit IN ('full','partial','none','na')),
    quote     text,
    note      text,
    PRIMARY KEY (study_id, step_id),
    CHECK (credit NOT IN ('full','partial') OR quote IS NOT NULL)
);
ALTER TABLE protocol_scores ENABLE ROW LEVEL SECURITY;
ALTER TABLE protocol_steps ENABLE ROW LEVEL SECURITY;

INSERT INTO schema_migrations(version) VALUES ('005') ON CONFLICT DO NOTHING;
