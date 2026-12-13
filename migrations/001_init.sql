-- SchoolSync schema registry: every table the service owns. raw_records is created by seed/load_seed.py
-- and is never touched by migrations.

-- Calendar-safe date builder. Returns NULL for anything that is not a real date, so casting never raises.
CREATE FUNCTION ss_try_date(y integer, m integer, d integer) RETURNS date
LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $$
    SELECT CASE
        WHEN y BETWEEN 1 AND 9999 AND m BETWEEN 1 AND 12 AND d >= 1
             AND d <= CASE m
                 WHEN 2 THEN 28 + CASE WHEN (y % 4 = 0 AND y % 100 <> 0) OR y % 400 = 0 THEN 1 ELSE 0 END
                 WHEN 4 THEN 30 WHEN 6 THEN 30 WHEN 9 THEN 30 WHEN 11 THEN 30
                 ELSE 31 END
        THEN make_date(y, m, d)
    END
$$;

-- English month abbreviation to number (case-insensitive). NULL when unknown.
CREATE FUNCTION ss_month_num(abbr text) RETURNS integer
LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $$
    SELECT CASE lower(abbr)
        WHEN 'jan' THEN 1 WHEN 'feb' THEN 2 WHEN 'mar' THEN 3 WHEN 'apr' THEN 4
        WHEN 'may' THEN 5 WHEN 'jun' THEN 6 WHEN 'jul' THEN 7 WHEN 'aug' THEN 8
        WHEN 'sep' THEN 9 WHEN 'oct' THEN 10 WHEN 'nov' THEN 11 WHEN 'dec' THEN 12
    END
$$;

-- Every suggestion we were sent, with the result of its latest check.
CREATE TABLE suggestions (
    id          uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id   text        NOT NULL,
    dataset     text        NOT NULL,
    columns     jsonb       NOT NULL,
    decision    text        NOT NULL CHECK (decision IN ('approved', 'needs_review', 'rejected')),
    version     integer,
    change_type text,
    checks      jsonb       NOT NULL,
    approved_by text,
    created_at  timestamptz NOT NULL DEFAULT now(),
    updated_at  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX suggestions_tenant_idx ON suggestions (tenant_id, id);

-- Saved table designs. A version is never edited or deleted: a change makes a new version.
CREATE TABLE dataset_versions (
    id          bigserial   PRIMARY KEY,
    tenant_id   text        NOT NULL,
    dataset     text        NOT NULL,
    version     integer     NOT NULL CHECK (version >= 1),
    change_type text        NOT NULL,
    columns     jsonb       NOT NULL,
    created_at  timestamptz NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, dataset, version)
);

CREATE FUNCTION ss_versions_are_immutable() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'dataset_versions rows are immutable (version % of %/%)', OLD.version, OLD.tenant_id, OLD.dataset;
END
$$;
CREATE TRIGGER dataset_versions_immutable
    BEFORE UPDATE OR DELETE ON dataset_versions
    FOR EACH ROW EXECUTE FUNCTION ss_versions_are_immutable();

-- One row per build request. It doubles as the job the API reports on and as the owner of a clean table.
CREATE TABLE build_jobs (
    seq           bigserial   PRIMARY KEY,
    job_id        uuid        NOT NULL UNIQUE DEFAULT gen_random_uuid(),
    tenant_id     text        NOT NULL,
    dataset       text        NOT NULL,
    version_id    bigint      NOT NULL REFERENCES dataset_versions (id),
    version       integer     NOT NULL,
    status        text        NOT NULL CHECK (status IN ('queued', 'running', 'succeeded', 'failed')),
    rows_received bigint,
    rows_loaded   bigint,
    rows_rejected bigint,
    error         text,
    clean_table   text,
    created_at    timestamptz NOT NULL DEFAULT now(),
    started_at    timestamptz,
    finished_at   timestamptz
);
CREATE INDEX build_jobs_queue_idx ON build_jobs (created_at) WHERE status = 'queued';
CREATE INDEX build_jobs_version_idx ON build_jobs (version_id);

-- The complete build readers see for each version. It is swapped in one statement when a build finishes.
CREATE TABLE version_builds (
    version_id bigint PRIMARY KEY REFERENCES dataset_versions (id),
    job_seq    bigint NOT NULL REFERENCES build_jobs (seq)
);

-- Values a build could not load. column_key is '' for duplicate_id so the paging order is total.
CREATE TABLE rejected_values (
    job_seq     bigint  NOT NULL REFERENCES build_jobs (seq),
    raw_id      bigint  NOT NULL,
    source_file text    NOT NULL COLLATE "C",
    source_row  integer NOT NULL,
    column_key  text    NOT NULL COLLATE "C",
    column_name text,
    value       text,
    reason      text    NOT NULL CHECK (reason IN ('cannot_convert', 'empty_not_allowed', 'duplicate_id')),
    PRIMARY KEY (job_seq, raw_id, column_key, reason)
);
CREATE INDEX rejected_values_order_idx ON rejected_values (job_seq, source_file, source_row, column_key, raw_id);
