CREATE TABLE sites (
    code varchar(32) PRIMARY KEY,
    name varchar(100) NOT NULL
);

CREATE TABLE lots (
    id uuid PRIMARY KEY,
    site_code varchar(32) NOT NULL REFERENCES sites (code),
    reference varchar(64) NOT NULL,
    supplier varchar(100) NOT NULL,
    received_on date NOT NULL,
    quantity integer NOT NULL,
    registered_by varchar(80) NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT uq_lot_site_reference UNIQUE (site_code, reference),
    CONSTRAINT ck_lot_quantity CHECK (quantity BETWEEN 1 AND 100000)
);

CREATE TABLE boards (
    id uuid PRIMARY KEY,
    lot_id uuid NOT NULL REFERENCES lots (id),
    serial varchar(64) NOT NULL,
    revision varchar(32) NOT NULL,
    variant varchar(16) NOT NULL,
    registered_by varchar(80) NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT uq_board_serial UNIQUE (serial),
    CONSTRAINT ck_board_variant CHECK (variant IN ('fd1-hd', 'fd2-vd-fbk', 'fd2-vd-hpk'))
);
CREATE INDEX ix_boards_lot ON boards (lot_id);

CREATE TABLE qa_records (
    id uuid PRIMARY KEY,
    lot_id uuid REFERENCES lots (id),
    board_id uuid REFERENCES boards (id),
    sequence_no integer NOT NULL,
    stage varchar(12) NOT NULL,
    result varchar(12) NOT NULL,
    operator varchar(80) NOT NULL,
    evidence_ref varchar(200),
    notes text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT uq_qa_lot_sequence UNIQUE (lot_id, sequence_no),
    CONSTRAINT uq_qa_board_sequence UNIQUE (board_id, sequence_no),
    CONSTRAINT ck_qa_subject CHECK (
        (stage = 'reception' AND lot_id IS NOT NULL AND board_id IS NULL)
        OR (stage IN ('visual', 'release') AND board_id IS NOT NULL AND lot_id IS NULL)
    ),
    CONSTRAINT ck_qa_sequence CHECK (sequence_no >= 2),
    CONSTRAINT ck_qa_result CHECK (
        result IN ('accepted', 'observed') AND (stage <> 'release' OR result = 'accepted')
    ),
    CONSTRAINT ck_qa_observation_note CHECK (result <> 'observed' OR length(trim(notes)) > 0),
    CONSTRAINT ck_qa_acceptance_evidence CHECK (
        stage = 'release' OR result <> 'accepted'
        OR (evidence_ref IS NOT NULL AND length(trim(evidence_ref)) > 0)
    )
);
CREATE UNIQUE INDEX uq_qa_board_release ON qa_records (board_id) WHERE stage = 'release';

CREATE TABLE outbox_events (
    id uuid PRIMARY KEY,
    site_code varchar(32) NOT NULL REFERENCES sites (code),
    entity_type varchar(12) NOT NULL,
    entity_id uuid NOT NULL,
    sequence_no integer NOT NULL,
    event_type varchar(32) NOT NULL,
    payload jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    sent_at timestamptz,
    CONSTRAINT uq_outbox_entity_sequence UNIQUE (entity_type, entity_id, sequence_no),
    CONSTRAINT ck_outbox_entity CHECK (entity_type IN ('lot', 'board')),
    CONSTRAINT ck_outbox_sequence CHECK (sequence_no >= 1)
);
CREATE INDEX ix_outbox_pending ON outbox_events (site_code, created_at) WHERE sent_at IS NULL;

