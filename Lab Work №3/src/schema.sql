CREATE TABLE IF NOT EXISTS rule_set (
    version TEXT PRIMARY KEY NOT NULL,
    thresholds TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS analysis (
    id TEXT PRIMARY KEY NOT NULL,
    owner_hash TEXT NOT NULL,
    expires_at BIGINT NOT NULL,
    rule_version TEXT NOT NULL REFERENCES rule_set(version),
    header TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS frame (
    analysis_id TEXT NOT NULL REFERENCES analysis(id) ON DELETE CASCADE,
    id TEXT NOT NULL,
    prediction TEXT NOT NULL,
    PRIMARY KEY (analysis_id, id)
);

CREATE TABLE IF NOT EXISTS description (
    analysis_id TEXT NOT NULL REFERENCES analysis(id) ON DELETE CASCADE,
    id TEXT NOT NULL,
    details TEXT NOT NULL,
    PRIMARY KEY (analysis_id, id)
);

CREATE TABLE IF NOT EXISTS report_revision (
    analysis_id TEXT NOT NULL REFERENCES analysis(id) ON DELETE CASCADE,
    number INTEGER NOT NULL CHECK (number >= 1),
    body TEXT NOT NULL,
    PRIMARY KEY (analysis_id, number)
);

CREATE TABLE IF NOT EXISTS recheck_job (
    id TEXT PRIMARY KEY NOT NULL,
    analysis_id TEXT NOT NULL REFERENCES analysis(id) ON DELETE CASCADE,
    base_revision INTEGER NOT NULL,
    result_revision INTEGER,
    state TEXT NOT NULL CHECK (state IN ('queued', 'running', 'done', 'failed')),
    attempt INTEGER NOT NULL DEFAULT 0,
    created_at BIGINT NOT NULL,
    started_at BIGINT,
    error TEXT,
    FOREIGN KEY (analysis_id, base_revision) REFERENCES report_revision(analysis_id, number),
    FOREIGN KEY (analysis_id, result_revision) REFERENCES report_revision(analysis_id, number),
    UNIQUE (analysis_id, id),
    UNIQUE (analysis_id, result_revision),
    CHECK ((state = 'done') = (result_revision IS NOT NULL)),
    CHECK ((state = 'failed') = (error IS NOT NULL)),
    CHECK (result_revision IS NULL OR result_revision = base_revision + 1)
);

CREATE UNIQUE INDEX IF NOT EXISTS one_active_recheck
ON recheck_job (analysis_id, base_revision) WHERE state IN ('queued', 'running');

CREATE TABLE IF NOT EXISTS binding (
    analysis_id TEXT NOT NULL,
    job_id TEXT NOT NULL,
    description_id TEXT NOT NULL,
    frame_id TEXT NOT NULL,
    confirmed_by TEXT NOT NULL,
    confirmed_at BIGINT NOT NULL,
    PRIMARY KEY (job_id, description_id, frame_id),
    FOREIGN KEY (analysis_id, job_id) REFERENCES recheck_job(analysis_id, id) ON DELETE CASCADE,
    FOREIGN KEY (analysis_id, description_id) REFERENCES description(analysis_id, id) ON DELETE CASCADE,
    FOREIGN KEY (analysis_id, frame_id) REFERENCES frame(analysis_id, id) ON DELETE CASCADE
);

-- Обновление прежней схемы ЛР сохраняет привязки и опубликованные редакции.
DO $$
BEGIN
    LOCK TABLE binding IN SHARE ROW EXCLUSIVE MODE;
    IF EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = 'binding'::regclass
               AND conname = 'binding_pkey' AND pg_get_constraintdef(oid) = 'PRIMARY KEY (job_id, description_id)') THEN
        ALTER TABLE binding DROP CONSTRAINT binding_pkey,
            ADD PRIMARY KEY (job_id, description_id, frame_id);
    END IF;
END $$;
