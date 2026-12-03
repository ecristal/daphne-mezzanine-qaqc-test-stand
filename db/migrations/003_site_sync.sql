ALTER TABLE sync_receipts ADD COLUMN status varchar(12) NOT NULL DEFAULT 'stored'
    CHECK (status IN ('stored', 'conflict'));

ALTER TABLE outbox_events ADD COLUMN central_status varchar(12)
    CHECK (central_status IN ('stored', 'conflict'));

CREATE TABLE serial_conflicts (
    contender_board_id uuid PRIMARY KEY,
    contender_lot_id uuid NOT NULL REFERENCES lots (id),
    assigned_board_id uuid NOT NULL REFERENCES boards (id),
    serial varchar(64) NOT NULL,
    detected_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE remote_boards (
    consumer_site varchar(32) NOT NULL REFERENCES sites (code),
    serial varchar(64) NOT NULL,
    owner_code varchar(32) NOT NULL,
    owner_name varchar(100) NOT NULL,
    variant varchar(16) NOT NULL,
    revision varchar(32) NOT NULL,
    reception varchar(12) NOT NULL,
    visual varchar(12) NOT NULL,
    released boolean NOT NULL,
    received_at timestamptz NOT NULL,
    PRIMARY KEY (consumer_site, serial)
);

CREATE TABLE remote_sync_state (
    consumer_site varchar(32) PRIMARY KEY REFERENCES sites (code),
    snapshot_at timestamptz NOT NULL,
    received_at timestamptz NOT NULL
);

CREATE TABLE operators (
    id uuid PRIMARY KEY,
    site_code varchar(32) NOT NULL REFERENCES sites (code),
    username varchar(32) NOT NULL,
    display_name varchar(80) NOT NULL,
    role varchar(12) NOT NULL CHECK (role IN ('viewer', 'operator', 'reviewer')),
    password_hash varchar(150) NOT NULL,
    CONSTRAINT uq_operator_site_username UNIQUE (site_code, username)
);

CREATE TABLE web_sessions (
    token_hash char(64) PRIMARY KEY,
    operator_id uuid NOT NULL REFERENCES operators (id),
    expires_at timestamptz NOT NULL
);
CREATE INDEX ix_web_sessions_expiry ON web_sessions (expires_at);
