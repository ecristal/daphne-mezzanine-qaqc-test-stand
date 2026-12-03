CREATE TABLE evidence_files (
    id uuid PRIMARY KEY,
    site_code varchar(32) NOT NULL REFERENCES sites (code),
    subject_type varchar(12) NOT NULL CHECK (subject_type IN ('lot', 'board', 'qa_record')),
    subject_id uuid NOT NULL,
    filename varchar(200) NOT NULL,
    size_bytes bigint NOT NULL CHECK (size_bytes BETWEEN 1 AND 67108864),
    sha256 varchar(64) NOT NULL CHECK (sha256 ~ '^[0-9a-f]{64}$'),
    created_at timestamptz NOT NULL,
    confirmed_at timestamptz
);
CREATE INDEX ix_evidence_subject ON evidence_files (site_code, subject_type, subject_id);
CREATE INDEX ix_evidence_pending ON evidence_files (site_code, created_at) WHERE confirmed_at IS NULL;
