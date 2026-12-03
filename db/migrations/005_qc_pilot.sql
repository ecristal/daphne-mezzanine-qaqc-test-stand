ALTER TABLE qa_records ADD COLUMN cycle integer NOT NULL DEFAULT 1
    CHECK (cycle >= 1 AND (board_id IS NOT NULL OR cycle = 1));
DROP INDEX uq_qa_board_release;
CREATE UNIQUE INDEX uq_qa_board_release ON qa_records (board_id, cycle) WHERE stage = 'release';

CREATE TABLE qc_runs (
    id uuid PRIMARY KEY,
    site_code varchar(32) NOT NULL REFERENCES sites (code),
    daphne varchar(64) NOT NULL,
    generator varchar(64) NOT NULL,
    profile jsonb NOT NULL,
    operator varchar(80) NOT NULL,
    created_at timestamptz NOT NULL
);
CREATE INDEX ix_qc_runs_site ON qc_runs (site_code, created_at);

CREATE TABLE qc_attempts (
    id uuid PRIMARY KEY,
    run_id uuid NOT NULL REFERENCES qc_runs (id),
    board_id uuid NOT NULL REFERENCES boards (id),
    qa_release_id uuid NOT NULL REFERENCES qa_records (id),
    attempt_no integer NOT NULL CHECK (attempt_no >= 1),
    afe integer NOT NULL CHECK (afe BETWEEN 0 AND 4),
    scenario varchar(16) NOT NULL
        CHECK (scenario IN ('normal', 'warm_fail', 'warm_invalid', 'sweep_fail', 'sweep_invalid')),
    warm jsonb,
    sweep jsonb,
    reviewed_at timestamptz,
    reviewer varchar(80),
    review_notes text,
    CONSTRAINT uq_qc_run_afe UNIQUE (run_id, afe),
    CONSTRAINT uq_qc_run_board UNIQUE (run_id, board_id),
    CONSTRAINT uq_qc_board_attempt UNIQUE (board_id, attempt_no)
);

CREATE TABLE qc_ncrs (
    attempt_id uuid PRIMARY KEY REFERENCES qc_attempts (id),
    stage varchar(8) NOT NULL CHECK (stage IN ('warm', 'sweep')),
    kind varchar(8) NOT NULL CHECK (kind IN ('fail', 'invalid')),
    reason text NOT NULL,
    opened_at timestamptz NOT NULL,
    action varchar(8) CHECK (action IN ('repeat', 'rework', 'reject')),
    resolved_by varchar(80),
    resolved_at timestamptz,
    resolution text
);

ALTER TABLE evidence_files DROP CONSTRAINT evidence_files_subject_type_check;
ALTER TABLE evidence_files ADD CONSTRAINT evidence_files_subject_type_check
    CHECK (subject_type IN ('lot', 'board', 'qa_record', 'qc_attempt'));

ALTER TABLE remote_boards ADD COLUMN qc_status varchar(16);
