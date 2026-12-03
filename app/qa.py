"""QA rules and transactional recording for the local station."""

from datetime import datetime, timezone
from uuid import uuid4

from sqlalchemy import func, select

from .models import Board, Lot, OutboxEvent, QaRecord


class QaError(Exception):
    def __init__(self, message, status_code=409):
        super().__init__(message)
        self.status_code = status_code


def get_lot(db, site, lot_id, *, locked=False):
    query = select(Lot).where(Lot.id == lot_id, Lot.site_code == site)
    lot = db.scalar(query.with_for_update() if locked else query)
    if lot is None:
        raise QaError("No se encontró el lote en esta sede.", 404)
    return lot


def get_board(db, site, board_id, *, locked=False):
    board = db.scalar(select(Board).join(Lot).where(Board.id == board_id, Lot.site_code == site))
    if board is None:
        raise QaError("No se encontró la placa en esta sede.", 404)
    if locked:
        lock_boards(db, [board])
    return board


def lock_boards(db, boards):
    # All writers take lots first, followed by boards in a stable order.
    db.execute(select(Lot.id).where(
        Lot.id.in_({board.lot_id for board in boards}),
    ).order_by(Lot.id).with_for_update()).all()
    for board in sorted(boards, key=lambda row: row.id):
        db.refresh(board, with_for_update=True)


def board_cycle(board):
    if board.qc_attempts:
        previous = board.qc_attempts[0]
        if previous.ncr and previous.ncr.action == "rework":
            return previous.qa_release.cycle + 1, previous.ncr.resolved_at
    return (board.qa_records[0].cycle if board.qa_records else 1), None


def latest(subject, stage):
    cycle = 1 if stage == "reception" else board_cycle(subject)[0]
    return next((record for record in subject.qa_records if record.stage == stage and record.cycle == cycle), None)


def accepted(record):
    return record is not None and record.result == "accepted"


def reception_for_board(board):
    reception = latest(board.lot, "reception")
    _, rework_at = board_cycle(board)
    if rework_at and reception and reception.created_at < rework_at:
        return None
    return reception


def release_ready(board):
    return (
        latest(board, "release") is None
        and accepted(reception_for_board(board))
        and accepted(latest(board, "visual"))
    )


def board_status(board):
    if latest(board, "release"):
        return "released", "Liberada a QC"
    if release_ready(board):
        return "ready", "Lista para liberar"
    if any(record and record.result == "observed" for record in (
        latest(board, "visual"), reception_for_board(board),
    )):
        return "observed", "Con observaciones"
    return "pending", "QA pendiente"


def next_sequence(db, entity_type, entity_id):
    previous = db.scalar(select(func.max(OutboxEvent.sequence_no)).where(
        OutboxEvent.entity_type == entity_type, OutboxEvent.entity_id == entity_id,
    ))
    return (previous or 0) + 1


def enqueue(db, site, entity_type, entity_id, sequence_no, event_type, payload, *, at=None):
    db.add(OutboxEvent(
        id=uuid4(), site_code=site, entity_type=entity_type, entity_id=entity_id,
        sequence_no=sequence_no, event_type=event_type, payload=payload, created_at=at,
    ))


def register_lot(db, site, *, reference, supplier, received_on, quantity, operator):
    lot = Lot(
        id=uuid4(), site_code=site, reference=reference.upper(), supplier=supplier,
        received_on=received_on, quantity=quantity, registered_by=operator,
    )
    db.add(lot)
    enqueue(db, site, "lot", lot.id, 1, "lot.registered", {
        "reference": lot.reference, "supplier": supplier, "received_on": received_on.isoformat(),
        "quantity": quantity, "operator": operator,
    })
    return lot


def register_board(db, lot, *, serial, revision, variant, operator):
    board = Board(
        id=uuid4(), lot=lot, serial=serial.upper(), revision=revision.upper(),
        variant=variant, registered_by=operator,
    )
    db.add(board)
    enqueue(db, lot.site_code, "board", board.id, 1, "board.registered", {
        "lot_id": str(lot.id), "serial": board.serial, "revision": board.revision,
        "variant": variant, "operator": operator,
    })
    return board


def record_qa(db, subject, stage, *, result, operator, notes="", evidence_ref=""):
    if result == "observed" and not notes:
        raise QaError("Describe la observación antes de guardar el resultado.", 422)
    if stage != "release" and result == "accepted" and not evidence_ref:
        raise QaError("Indica la referencia de la evidencia para aprobar esta etapa.", 422)

    is_lot = stage == "reception"
    if not is_lot and latest(subject, "release"):
        raise QaError("La placa ya tiene una liberación registrada.")
    if stage == "visual" and not accepted(reception_for_board(subject)):
        raise QaError("Aprueba la recepción del lote antes de registrar la inspección visual.")
    if stage == "release" and not release_ready(subject):
        raise QaError("La liberación requiere recepción e inspección visual aprobadas.")

    entity_type = "lot" if is_lot else "board"
    sequence = next_sequence(db, entity_type, subject.id)
    lot = subject if is_lot else subject.lot
    cycle = 1 if is_lot else board_cycle(subject)[0]
    at = datetime.now(timezone.utc)
    record = QaRecord(
        id=uuid4(), lot_id=subject.id if is_lot else None,
        board_id=None if is_lot else subject.id,
        sequence_no=sequence, cycle=cycle, stage=stage, result=result, operator=operator,
        notes=notes, evidence_ref=evidence_ref or None, created_at=at,
    )
    payload = {
        "record_id": str(record.id), "lot_id": str(lot.id), "result": result,
        "operator": operator, "evidence_ref": record.evidence_ref, "notes": notes,
    }
    if cycle > 1:
        payload["cycle"] = cycle
    enqueue(db, lot.site_code, entity_type, subject.id, sequence, f"qa.{stage}", payload, at=at)
    # Subsequent actions in the same transaction must see this record.
    subject.qa_records.insert(0, record)
    return record
