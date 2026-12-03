from sqlalchemy import (
    BigInteger, Boolean, CHAR, CheckConstraint, Date, DateTime, ForeignKey, Index, Integer, String, Text,
    UniqueConstraint, Uuid, func, text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, mapped_column, relationship


VARIANTS = {
    "fd1-hd": "FD1-HD",
    "fd2-vd-fbk": "FD2-VD FBK",
    "fd2-vd-hpk": "FD2-VD HPK",
}


class Base(DeclarativeBase):
    pass


class Site(Base):
    __tablename__ = "sites"

    code = mapped_column(String(32), primary_key=True)
    name = mapped_column(String(100), nullable=False)


class Lot(Base):
    __tablename__ = "lots"
    __table_args__ = (
        UniqueConstraint("site_code", "reference", name="uq_lot_site_reference"),
        CheckConstraint("quantity BETWEEN 1 AND 100000", name="ck_lot_quantity"),
    )

    id = mapped_column(Uuid, primary_key=True)
    site_code = mapped_column(ForeignKey("sites.code"), nullable=False)
    reference = mapped_column(String(64), nullable=False)
    supplier = mapped_column(String(100), nullable=False)
    received_on = mapped_column(Date, nullable=False)
    quantity = mapped_column(Integer, nullable=False)
    registered_by = mapped_column(String(80), nullable=False)
    created_at = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())

    boards = relationship("Board", back_populates="lot", order_by="Board.serial")
    qa_records = relationship("QaRecord", order_by="QaRecord.sequence_no.desc()")


class Board(Base):
    __tablename__ = "boards"
    __table_args__ = (
        UniqueConstraint("serial", name="uq_board_serial"),
        CheckConstraint(
            "variant IN ('fd1-hd', 'fd2-vd-fbk', 'fd2-vd-hpk')",
            name="ck_board_variant",
        ),
        Index("ix_boards_lot", "lot_id"),
    )

    id = mapped_column(Uuid, primary_key=True)
    lot_id = mapped_column(ForeignKey("lots.id"), nullable=False)
    serial = mapped_column(String(64), nullable=False)
    revision = mapped_column(String(32), nullable=False)
    variant = mapped_column(String(16), nullable=False)
    registered_by = mapped_column(String(80), nullable=False)
    created_at = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())

    lot = relationship("Lot", back_populates="boards")
    qa_records = relationship("QaRecord", order_by="QaRecord.sequence_no.desc()")
    qc_attempts = relationship("QcAttempt", back_populates="board", order_by="QcAttempt.attempt_no.desc()")


class QaRecord(Base):
    __tablename__ = "qa_records"
    __table_args__ = (
        UniqueConstraint("lot_id", "sequence_no", name="uq_qa_lot_sequence"),
        UniqueConstraint("board_id", "sequence_no", name="uq_qa_board_sequence"),
        CheckConstraint(
            "(stage = 'reception' AND lot_id IS NOT NULL AND board_id IS NULL) OR "
            "(stage IN ('visual', 'release') AND board_id IS NOT NULL AND lot_id IS NULL)",
            name="ck_qa_subject",
        ),
        CheckConstraint("sequence_no >= 2", name="ck_qa_sequence"),
        CheckConstraint(
            "result IN ('accepted', 'observed') AND (stage <> 'release' OR result = 'accepted')",
            name="ck_qa_result",
        ),
        CheckConstraint(
            "result <> 'observed' OR length(trim(notes)) > 0",
            name="ck_qa_observation_note",
        ),
        CheckConstraint(
            "stage = 'release' OR result <> 'accepted' OR "
            "(evidence_ref IS NOT NULL AND length(trim(evidence_ref)) > 0)",
            name="ck_qa_acceptance_evidence",
        ),
        CheckConstraint("cycle >= 1 AND (board_id IS NOT NULL OR cycle = 1)"),
        Index("uq_qa_board_release", "board_id", "cycle", unique=True, postgresql_where=text("stage = 'release'")),
    )

    id = mapped_column(Uuid, primary_key=True)
    lot_id = mapped_column(ForeignKey("lots.id"))
    board_id = mapped_column(ForeignKey("boards.id"))
    sequence_no = mapped_column(Integer, nullable=False)
    cycle = mapped_column(Integer, nullable=False, server_default="1")
    stage = mapped_column(String(12), nullable=False)
    result = mapped_column(String(12), nullable=False)
    operator = mapped_column(String(80), nullable=False)
    evidence_ref = mapped_column(String(200))
    notes = mapped_column(Text, nullable=False)
    created_at = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class OutboxEvent(Base):
    __tablename__ = "outbox_events"
    __table_args__ = (
        UniqueConstraint("entity_type", "entity_id", "sequence_no", name="uq_outbox_entity_sequence"),
        CheckConstraint("entity_type IN ('lot', 'board')", name="ck_outbox_entity"),
        CheckConstraint("sequence_no >= 1", name="ck_outbox_sequence"),
        Index("ix_outbox_pending", "site_code", "created_at", postgresql_where=text("sent_at IS NULL")),
    )

    id = mapped_column(Uuid, primary_key=True)
    site_code = mapped_column(ForeignKey("sites.code"), nullable=False)
    entity_type = mapped_column(String(12), nullable=False)
    entity_id = mapped_column(Uuid, nullable=False)
    sequence_no = mapped_column(Integer, nullable=False)
    event_type = mapped_column(String(32), nullable=False)
    payload = mapped_column(JSONB, nullable=False)
    created_at = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    sent_at = mapped_column(DateTime(timezone=True))
    central_status = mapped_column(String(12))


class SyncReceipt(Base):
    __tablename__ = "sync_receipts"
    __table_args__ = (
        UniqueConstraint("site_code", "entity_type", "entity_id", "sequence_no", name="uq_receipt_entity_sequence"),
        CheckConstraint("entity_type IN ('lot', 'board')", name="ck_receipt_entity_type"),
        CheckConstraint("sequence_no >= 1", name="ck_receipt_sequence"),
    )

    id = mapped_column(Uuid, primary_key=True)
    site_code = mapped_column(ForeignKey("sites.code"), nullable=False)
    entity_type = mapped_column(String(12), nullable=False)
    entity_id = mapped_column(Uuid, nullable=False)
    sequence_no = mapped_column(Integer, nullable=False)
    event_type = mapped_column(String(32), nullable=False)
    client_recorded_at = mapped_column(DateTime(timezone=True), nullable=False)
    received_at = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    payload = mapped_column(JSONB, nullable=False)
    status = mapped_column(String(12), nullable=False, server_default="stored")


class SerialConflict(Base):
    __tablename__ = "serial_conflicts"

    contender_board_id = mapped_column(Uuid, primary_key=True)
    contender_lot_id = mapped_column(ForeignKey("lots.id"), nullable=False)
    assigned_board_id = mapped_column(ForeignKey("boards.id"), nullable=False)
    serial = mapped_column(String(64), nullable=False)
    detected_at = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class RemoteBoard(Base):
    __tablename__ = "remote_boards"

    consumer_site = mapped_column(ForeignKey("sites.code"), primary_key=True)
    serial = mapped_column(String(64), primary_key=True)
    owner_code = mapped_column(String(32), nullable=False)
    owner_name = mapped_column(String(100), nullable=False)
    variant = mapped_column(String(16), nullable=False)
    revision = mapped_column(String(32), nullable=False)
    reception = mapped_column(String(12), nullable=False)
    visual = mapped_column(String(12), nullable=False)
    released = mapped_column(Boolean, nullable=False)
    received_at = mapped_column(DateTime(timezone=True), nullable=False)
    qc_status = mapped_column(String(16))


class RemoteSyncState(Base):
    __tablename__ = "remote_sync_state"

    consumer_site = mapped_column(ForeignKey("sites.code"), primary_key=True)
    snapshot_at = mapped_column(DateTime(timezone=True), nullable=False)
    received_at = mapped_column(DateTime(timezone=True), nullable=False)


class OperatorAccount(Base):
    __tablename__ = "operators"
    __table_args__ = (
        UniqueConstraint("site_code", "username", name="uq_operator_site_username"),
        CheckConstraint("role IN ('viewer', 'operator', 'reviewer')"),
    )

    id = mapped_column(Uuid, primary_key=True)
    site_code = mapped_column(ForeignKey("sites.code"), nullable=False)
    username = mapped_column(String(32), nullable=False)
    display_name = mapped_column(String(80), nullable=False)
    role = mapped_column(String(12), nullable=False)
    password_hash = mapped_column(String(150), nullable=False)


class WebSession(Base):
    __tablename__ = "web_sessions"
    __table_args__ = (Index("ix_web_sessions_expiry", "expires_at"),)

    token_hash = mapped_column(CHAR(64), primary_key=True)
    operator_id = mapped_column(ForeignKey("operators.id"), nullable=False)
    expires_at = mapped_column(DateTime(timezone=True), nullable=False)


class EvidenceFile(Base):
    __tablename__ = "evidence_files"
    __table_args__ = (
        CheckConstraint("subject_type IN ('lot', 'board', 'qa_record', 'qc_attempt')"),
        CheckConstraint("size_bytes BETWEEN 1 AND 67108864"),
        CheckConstraint("sha256 ~ '^[0-9a-f]{64}$'"),
        Index("ix_evidence_subject", "site_code", "subject_type", "subject_id"),
        Index("ix_evidence_pending", "site_code", "created_at", postgresql_where=text("confirmed_at IS NULL")),
    )

    id = mapped_column(Uuid, primary_key=True)
    site_code = mapped_column(ForeignKey("sites.code"), nullable=False)
    subject_type = mapped_column(String(12), nullable=False)
    subject_id = mapped_column(Uuid, nullable=False)
    filename = mapped_column(String(200), nullable=False)
    size_bytes = mapped_column(BigInteger, nullable=False)
    sha256 = mapped_column(String(64), nullable=False)
    created_at = mapped_column(DateTime(timezone=True), nullable=False)
    confirmed_at = mapped_column(DateTime(timezone=True))


class QcRun(Base):
    __tablename__ = "qc_runs"
    __table_args__ = (Index("ix_qc_runs_site", "site_code", "created_at"),)

    id = mapped_column(Uuid, primary_key=True)
    site_code = mapped_column(ForeignKey("sites.code"), nullable=False)
    daphne = mapped_column(String(64), nullable=False)
    generator = mapped_column(String(64), nullable=False)
    profile = mapped_column(JSONB, nullable=False)
    operator = mapped_column(String(80), nullable=False)
    created_at = mapped_column(DateTime(timezone=True), nullable=False)

    attempts = relationship("QcAttempt", back_populates="run", order_by="QcAttempt.afe")


class QcAttempt(Base):
    __tablename__ = "qc_attempts"
    __table_args__ = (
        CheckConstraint("attempt_no >= 1"),
        CheckConstraint("afe BETWEEN 0 AND 4"),
        CheckConstraint("scenario IN ('normal', 'warm_fail', 'warm_invalid', 'sweep_fail', 'sweep_invalid')"),
        UniqueConstraint("run_id", "afe", name="uq_qc_run_afe"),
        UniqueConstraint("run_id", "board_id", name="uq_qc_run_board"),
        UniqueConstraint("board_id", "attempt_no", name="uq_qc_board_attempt"),
    )

    id = mapped_column(Uuid, primary_key=True)
    run_id = mapped_column(ForeignKey("qc_runs.id"), nullable=False)
    board_id = mapped_column(ForeignKey("boards.id"), nullable=False)
    qa_release_id = mapped_column(ForeignKey("qa_records.id"), nullable=False)
    attempt_no = mapped_column(Integer, nullable=False)
    afe = mapped_column(Integer, nullable=False)
    scenario = mapped_column(String(16), nullable=False)
    warm = mapped_column(JSONB(none_as_null=True))
    sweep = mapped_column(JSONB(none_as_null=True))
    reviewed_at = mapped_column(DateTime(timezone=True))
    reviewer = mapped_column(String(80))
    review_notes = mapped_column(Text)

    run = relationship("QcRun", back_populates="attempts")
    board = relationship("Board", back_populates="qc_attempts")
    qa_release = relationship("QaRecord")
    ncr = relationship("QcNcr", uselist=False)


class QcNcr(Base):
    __tablename__ = "qc_ncrs"
    __table_args__ = (
        CheckConstraint("stage IN ('warm', 'sweep')"),
        CheckConstraint("kind IN ('fail', 'invalid')"),
        CheckConstraint("action IN ('repeat', 'rework', 'reject')"),
    )

    attempt_id = mapped_column(ForeignKey("qc_attempts.id"), primary_key=True)
    stage = mapped_column(String(8), nullable=False)
    kind = mapped_column(String(8), nullable=False)
    reason = mapped_column(Text, nullable=False)
    opened_at = mapped_column(DateTime(timezone=True), nullable=False)
    action = mapped_column(String(8))
    resolved_by = mapped_column(String(80))
    resolved_at = mapped_column(DateTime(timezone=True))
    resolution = mapped_column(Text)
