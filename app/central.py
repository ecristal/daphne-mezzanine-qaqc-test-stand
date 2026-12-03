"""Loopback HTTP service for the central QA/QC database."""

from contextlib import asynccontextmanager
from datetime import date, datetime, timezone
import os
from pathlib import Path
import secrets
from typing import Annotated
from uuid import UUID

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from pydantic import TypeAdapter, ValidationError
from sqlalchemy import func, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload, selectinload
from starlette.concurrency import run_in_threadpool
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.requests import ClientDisconnect

from . import qa, qc
from .database import create_database_engine, get_db
from .evidence import EvidenceAck, EvidenceMetadata, save_blob, staged_file, storage_root, subject_page
from .migrate import migrate
from .models import Board, Lot, QaRecord, QcAttempt, SerialConflict, Site, SyncReceipt
from .sync_contract import Acknowledgment, BoardSnapshot, BoardSummary, EVENTS, SiteCode, SiteCredential, SyncEvent
from .version import VERSION


CENTRAL_LOCK = 1338987002
Db = Annotated[Session, Depends(get_db)]


def load_credentials():
    pathname = os.environ.get("MEZZ_SYNC_SITES_FILE")
    if not pathname:
        raise RuntimeError("Define MEZZ_SYNC_SITES_FILE para configurar las sedes del central.")
    try:
        sites = TypeAdapter(dict[SiteCode, SiteCredential]).validate_json(Path(pathname).read_bytes())
    except (OSError, ValidationError):
        raise RuntimeError("El archivo de credenciales de las sedes es inválido.") from None
    if not sites or len({site.token for site in sites.values()}) != len(sites):
        raise RuntimeError("Configura una credencial única por sede.")
    return sites


def initialize_central():
    credentials = load_credentials()
    engine = create_database_engine()
    try:
        migrate(engine, "CENTRAL-PILOTO", "Central del piloto")
        with engine.begin() as conn:
            conn.execute(insert(Site).values([
                {"code": code, "name": site.name} for code, site in credentials.items()
            ]).on_conflict_do_nothing(index_elements=[Site.code]))
    finally:
        engine.dispose()


def require_site(
    request: Request,
    authorization: Annotated[str, Header()] = "",
    x_mezz_site: Annotated[str, Header()] = "",
):
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() == "bearer" and token.isascii() and 32 <= len(token) <= 128:
        for code, credential in request.app.state.credentials.items():
            if secrets.compare_digest(credential.token, token):
                if x_mezz_site and x_mezz_site != code:
                    raise HTTPException(403, "La credencial no corresponde a la sede configurada.")
                return code
    raise HTTPException(401, "Credencial de sede inválida.", headers={"WWW-Authenticate": "Bearer"})


AuthenticatedSite = Annotated[str, Depends(require_site)]


def owned_lot(db, site, lot_id):
    lot = db.get(Lot, lot_id)
    if lot is None:
        raise HTTPException(409, "Falta el alta del lote en el central.")
    if lot.site_code != site:
        raise HTTPException(403, "El lote pertenece a otra sede.")
    return lot


def project_event(db, site, event):
    values = event.payload
    if event.event_type == "lot.registered":
        db.add(Lot(
            id=event.entity_id, site_code=site, reference=values["reference"],
            supplier=values["supplier"], received_on=date.fromisoformat(values["received_on"]),
            quantity=values["quantity"], registered_by=values["operator"], created_at=event.recorded_at,
        ))
        return "stored"

    lot = owned_lot(db, site, UUID(values["lot_id"]))
    if event.event_type == "board.registered":
        if db.get(Board, event.entity_id) or db.get(SerialConflict, event.entity_id):
            raise HTTPException(409, "El identificador de placa ya está en uso.")
        assigned = db.scalar(select(Board).where(Board.serial == values["serial"]))
        if assigned:
            if assigned.lot.site_code == site:
                raise HTTPException(409, "El número de serie ya pertenece a un lote de esta sede.")
            db.add(SerialConflict(
                contender_board_id=event.entity_id, contender_lot_id=lot.id,
                assigned_board_id=assigned.id, serial=assigned.serial,
            ))
            return "conflict"
        db.add(Board(
            id=event.entity_id, lot_id=lot.id, serial=values["serial"], variant=values["variant"],
            revision=values["revision"], registered_by=values["operator"], created_at=event.recorded_at,
        ))
        return "stored"

    board_id = event.entity_id if event.entity_type == "board" else None
    if board_id:
        board = db.get(Board, board_id)
        if board is None:
            conflict = db.get(SerialConflict, board_id)
            if conflict is None:
                raise HTTPException(409, "Falta el alta de la placa en el central.")
            if conflict.contender_lot_id != lot.id:
                raise HTTPException(403, "La incidencia pertenece a otro lote.")
            return "conflict"
        if board.lot_id != lot.id:
            raise HTTPException(403, "La placa no pertenece al lote indicado.")
        if event.event_type.startswith("qc."):
            payload = EVENTS[event.event_type][1].model_validate(values)
            qc.apply_event(db, site, board, payload, event.recorded_at)
            return "stored"
        cycle, rework_at = qa.board_cycle(board)
        if values.get("cycle", 1) != cycle:
            raise HTTPException(409, "El registro QA no corresponde al ciclo vigente de la placa.")
        if rework_at:
            approval = qa.release_ready(board) if event.event_type == "qa.release" else qa.accepted(qa.reception_for_board(board))
            if not approval:
                raise HTTPException(409, "Faltan aprobaciones para el nuevo ciclo de QA.")
    db.add(QaRecord(
        id=UUID(values["record_id"]), lot_id=None if board_id else lot.id, board_id=board_id,
        sequence_no=event.sequence_no, cycle=values.get("cycle", 1), stage=event.event_type.split(".")[1],
        result=values["result"], operator=values["operator"], evidence_ref=values["evidence_ref"],
        notes=values["notes"], created_at=event.recorded_at,
    ))
    return "stored"


def record_event(db, site, event):
    # The low-volume pilot serializes intake to keep receipts and serial ownership atomic.
    db.execute(select(func.pg_advisory_xact_lock(CENTRAL_LOCK)))
    previous = db.get(SyncReceipt, event.id)
    if previous:
        incoming = (site, event.entity_type, event.entity_id, event.sequence_no,
                    event.event_type, event.recorded_at, event.payload)
        stored = (previous.site_code, previous.entity_type, previous.entity_id, previous.sequence_no,
                  previous.event_type, previous.client_recorded_at, previous.payload)
        if stored != incoming:
            raise HTTPException(409, "El identificador corresponde a un evento diferente.")
        return Acknowledgment(id=previous.id, received_at=previous.received_at, status=previous.status)

    sequence = db.scalar(select(func.max(SyncReceipt.sequence_no)).where(
        SyncReceipt.site_code == site, SyncReceipt.entity_type == event.entity_type,
        SyncReceipt.entity_id == event.entity_id,
    ))
    if event.sequence_no != (sequence or 0) + 1:
        raise HTTPException(409, "Falta el evento anterior de esta entidad o la secuencia ya está registrada.")

    status = project_event(db, site, event)
    receipt = SyncReceipt(
        id=event.id, site_code=site, entity_type=event.entity_type, entity_id=event.entity_id,
        sequence_no=event.sequence_no, event_type=event.event_type, payload=event.payload,
        client_recorded_at=event.recorded_at, status=status,
    )
    db.add(receipt)
    try:
        db.flush()
        acknowledgment = Acknowledgment(id=receipt.id, received_at=receipt.received_at, status=receipt.status)
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "El evento contraviene una restricción de integridad del central.") from None
    return acknowledgment


def snapshot_boards(db, site, *, include_qc=False):
    db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
    snapshot_at = datetime.now(timezone.utc)
    query = select(Board, Site).join(Board.lot).join(Site, Lot.site_code == Site.code).where(
        Site.code != site
    ).options(
        selectinload(Board.qa_records), joinedload(Board.lot).selectinload(Lot.qa_records),
        selectinload(Board.qc_attempts).selectinload(QcAttempt.ncr),
        selectinload(Board.qc_attempts).selectinload(QcAttempt.qa_release),
    ).order_by(Board.serial)
    result = []
    for board, owner in db.execute(query):
        reception = qa.reception_for_board(board)
        visual = qa.latest(board, "visual")
        result.append(BoardSummary(
            serial=board.serial, owner_code=owner.code, owner_name=owner.name,
            variant=board.variant, revision=board.revision,
            reception=reception.result if reception else "pending",
            visual=visual.result if visual else "pending",
            released=qa.latest(board, "release") is not None,
            qc_status=qc.state(board.qc_attempts[0]) if include_qc and board.qc_attempts else None,
        ))
    return BoardSnapshot(snapshot_at=snapshot_at, boards=result)


def confirm_evidence(db, site, metadata, staged, root):
    db.execute(select(func.pg_advisory_xact_lock(CENTRAL_LOCK)))
    subject_page(db, site, metadata.subject_type, metadata.subject_id, central=True)
    row = save_blob(db, site, metadata, staged, root, central=True)
    ack = EvidenceAck(id=row.id, sha256=row.sha256, confirmed_at=row.confirmed_at)
    db.commit()
    return ack


@asynccontextmanager
async def lifespan(app):
    app.state.credentials = load_credentials()
    engine = create_database_engine()
    try:
        with Session(engine) as db:
            db.execute(select(SyncReceipt.id).limit(1))
            registered = set(db.scalars(select(Site.code)))
            if not app.state.credentials.keys() <= registered:
                raise RuntimeError("Registra las sedes con python -m app.central antes de arrancar.")
        app.state.engine = engine
        yield
    finally:
        engine.dispose()


def create_app():
    app = FastAPI(title="Central DAPHNE QA/QC", version=VERSION, lifespan=lifespan)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])

    @app.get("/healthz")
    def health(db: Db):
        db.execute(select(1))
        return {"status": "ok"}

    @app.post("/sync/v1/events", response_model=Acknowledgment)
    def receive_event(event: SyncEvent, db: Db, site: AuthenticatedSite):
        try:
            return record_event(db, site, event)
        except qa.QaError as exc:
            raise HTTPException(exc.status_code, str(exc)) from None

    @app.get("/sync/v1/boards", response_model=BoardSnapshot, response_model_exclude_none=True)
    def boards(db: Db, site: AuthenticatedSite, x_mezz_qc: Annotated[str, Header()] = ""):
        return snapshot_boards(db, site, include_qc=x_mezz_qc == "1")

    @app.put("/sync/v1/evidence/{file_id}", response_model=EvidenceAck)
    async def upload_evidence(file_id: UUID, request: Request, db: Db, site: AuthenticatedSite):
        try:
            metadata = EvidenceMetadata.from_header(request.headers.get("X-Mezz-Evidence", ""))
            length = int(request.headers.get("Content-Length", "0"))
        except (ValueError, ValidationError):
            raise HTTPException(422, "Metadatos de evidencia inválidos.") from None
        if metadata.id != file_id or metadata.size_bytes != length:
            raise HTTPException(422, "El identificador o el tamaño no coinciden con la evidencia.")
        root = storage_root(central=True)
        try:
            with staged_file(root) as staged:
                async for chunk in request.stream():
                    staged.write(chunk)
                return await run_in_threadpool(confirm_evidence, db, site, metadata, staged, root)
        except ClientDisconnect:
            raise HTTPException(400, "La carga se interrumpió.") from None
        except qa.QaError as exc:
            raise HTTPException(exc.status_code, str(exc)) from None

    return app


if __name__ == "__main__":
    initialize_central()
