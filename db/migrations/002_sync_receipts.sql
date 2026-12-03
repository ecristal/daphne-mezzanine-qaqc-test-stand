CREATE TABLE sync_receipts (
    id uuid PRIMARY KEY,
    site_code varchar(32) NOT NULL REFERENCES sites (code),
    entity_type varchar(12) NOT NULL,
    entity_id uuid NOT NULL,
    sequence_no integer NOT NULL,
    event_type varchar(32) NOT NULL,
    client_recorded_at timestamptz NOT NULL,
    received_at timestamptz NOT NULL DEFAULT now(),
    payload jsonb NOT NULL,
    CONSTRAINT uq_receipt_entity_sequence UNIQUE (site_code, entity_type, entity_id, sequence_no),
    CONSTRAINT ck_receipt_entity_type CHECK (entity_type IN ('lot', 'board')),
    CONSTRAINT ck_receipt_sequence CHECK (sequence_no >= 1)
);
