from sqlalchemy import (
    CheckConstraint, Date, DateTime, ForeignKey, Index, Integer, String, Text,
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
        Index("uq_qa_board_release", "board_id", unique=True, postgresql_where=text("stage = 'release'")),
    )

    id = mapped_column(Uuid, primary_key=True)
    lot_id = mapped_column(ForeignKey("lots.id"))
    board_id = mapped_column(ForeignKey("boards.id"))
    sequence_no = mapped_column(Integer, nullable=False)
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
