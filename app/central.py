"""Loopback HTTP service for the central QA/QC database."""

from contextlib import asynccontextmanager
from datetime import date
import os
from pathlib import Path
import secrets
from typing import Annotated
from uuid import UUID

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from pydantic import TypeAdapter, ValidationError
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .database import create_database_engine, get_db
from .migrate import migrate
from .models import Board, Lot, QaRecord, Site, SyncReceipt
from .sync_contract import Acknowledgment, SiteCode, SiteCredential, SyncEvent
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


def require_site(request: Request, authorization: Annotated[str, Header()] = ""):
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() == "bearer" and token.isascii() and 32 <= len(token) <= 128:
        for code, credential in request.app.state.credentials.items():
            if secrets.compare_digest(credential.token, token):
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
        return

    lot = owned_lot(db, site, UUID(values["lot_id"]))
    if event.event_type == "board.registered":
        db.add(Board(
            id=event.entity_id, lot_id=lot.id, serial=values["serial"], variant=values["variant"],
            revision=values["revision"], registered_by=values["operator"], created_at=event.recorded_at,
        ))
        return

    board_id = event.entity_id if event.entity_type == "board" else None
    if board_id:
        board = db.get(Board, board_id)
        if board is None:
            raise HTTPException(409, "Falta el alta de la placa en el central.")
        if board.lot_id != lot.id:
            raise HTTPException(403, "La placa no pertenece al lote indicado.")
    db.add(QaRecord(
        id=UUID(values["record_id"]), lot_id=None if board_id else lot.id, board_id=board_id,
        sequence_no=event.sequence_no, stage=event.event_type.split(".")[1],
        result=values["result"], operator=values["operator"], evidence_ref=values["evidence_ref"],
        notes=values["notes"], created_at=event.recorded_at,
    ))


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
        return Acknowledgment(id=previous.id, received_at=previous.received_at)

    sequence = db.scalar(select(func.max(SyncReceipt.sequence_no)).where(
        SyncReceipt.site_code == site, SyncReceipt.entity_type == event.entity_type,
        SyncReceipt.entity_id == event.entity_id,
    ))
    if event.sequence_no != (sequence or 0) + 1:
        raise HTTPException(409, "Falta el evento anterior de esta entidad o la secuencia ya está registrada.")

    project_event(db, site, event)
    receipt = SyncReceipt(
        id=event.id, site_code=site, entity_type=event.entity_type, entity_id=event.entity_id,
        sequence_no=event.sequence_no, event_type=event.event_type, payload=event.payload,
        client_recorded_at=event.recorded_at,
    )
    db.add(receipt)
    try:
        db.flush()
        acknowledgment = Acknowledgment(id=receipt.id, received_at=receipt.received_at)
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "El evento contraviene una restricción de integridad del central.") from None
    return acknowledgment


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
        return record_event(db, site, event)

    return app


if __name__ == "__main__":
    initialize_central()
