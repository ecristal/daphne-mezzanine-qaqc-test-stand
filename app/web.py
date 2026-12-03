from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Form, Request
from sqlalchemy import func, select
from sqlalchemy.orm import Session, joinedload, selectinload
from starlette.responses import RedirectResponse

from . import qa
from .auth import authorized_operator, require_operator
from .database import SITE_CODE, get_db
from .evidence import subject_files
from .forms import BoardForm, InspectionForm, LotForm, ReleaseForm
from .models import Board, Lot, OutboxEvent, QaRecord, QcAttempt, QcNcr, RemoteBoard, RemoteSyncState, VARIANTS
from .templating import SITE_TIMEZONE, render, require_csrf


router = APIRouter(dependencies=[Depends(require_operator)])
Db = Annotated[Session, Depends(get_db)]


def local_boards():
    return select(Board).join(Lot).where(Lot.site_code == SITE_CODE)


def board_table(query):
    return query.options(
        selectinload(Board.qa_records),
        joinedload(Board.lot).selectinload(Lot.qa_records),
        selectinload(Board.qc_attempts).selectinload(QcAttempt.ncr),
        selectinload(Board.qc_attempts).selectinload(QcAttempt.qa_release),
    )


def redirect(request, page, **values):
    return RedirectResponse(request.url_for(page, **values), status_code=303)


@router.get("/")
def dashboard(request: Request, db: Db):
    lots = select(Lot).where(Lot.site_code == SITE_CODE)
    boards = local_boards()
    rework = select(QcNcr.attempt_id).join(QcAttempt, QcAttempt.id == QcNcr.attempt_id).where(
        QcAttempt.qa_release_id == QaRecord.id, QcNcr.action == "rework",
    )
    releases = select(QaRecord.id).where(
        QaRecord.board_id == Board.id, QaRecord.stage == "release", ~rework.exists(),
    )
    outbox = select(OutboxEvent).where(OutboxEvent.site_code == SITE_CODE, OutboxEvent.sent_at.is_(None))

    def count(query):
        return db.scalar(select(func.count()).select_from(query.subquery()))

    return render(
        request, "dashboard.html", active="dashboard",
        lot_count=count(lots), board_count=count(boards),
        released_count=count(boards.where(releases.exists())), pending_count=count(outbox),
        recent=db.scalars(board_table(boards).order_by(Board.created_at.desc(), Board.serial).limit(8)).all(),
    )


@router.get("/qa/lots")
def lots(request: Request, db: Db, q: str = ""):
    q = q.strip()[:100]
    query = select(Lot).where(Lot.site_code == SITE_CODE).options(selectinload(Lot.qa_records))
    if q:
        query = query.where(Lot.reference.icontains(q, autoescape=True) | Lot.supplier.icontains(q, autoescape=True))
    return render(
        request, "lots.html", active="lots", q=q, today=datetime.now(SITE_TIMEZONE).date(),
        lots=db.scalars(query.order_by(Lot.received_on.desc(), Lot.reference)).all(),
    )


@router.post("/qa/lots")
def create_lot(request: Request, form: Annotated[LotForm, Form()], db: Db):
    require_csrf(request, form.csrf_token)
    operator = authorized_operator(request)
    lot = qa.register_lot(db, SITE_CODE, operator=operator, **form.model_dump(exclude={"csrf_token"}))
    lot_id = lot.id
    db.commit()
    return redirect(request, "lot_detail", lot_id=lot_id)


@router.get("/qa/lots/{lot_id}")
def lot_detail(lot_id: UUID, request: Request, db: Db):
    lot = qa.get_lot(db, SITE_CODE, lot_id)
    boards = db.scalars(board_table(local_boards().where(Board.lot_id == lot_id)).order_by(Board.serial)).all()
    attachments = subject_files(db, SITE_CODE, [("lot", lot.id), *(("qa_record", row.id) for row in lot.qa_records)])
    return render(
        request, "lot.html", active="lots", lot=lot, boards=boards,
        reception=qa.latest(lot, "reception"), attachments=attachments,
    )


@router.post("/qa/lots/{lot_id}/recepcion")
def receive_lot(lot_id: UUID, request: Request, form: Annotated[InspectionForm, Form()], db: Db):
    require_csrf(request, form.csrf_token)
    operator = authorized_operator(request)
    lot = qa.get_lot(db, SITE_CODE, lot_id, locked=True)
    qa.record_qa(db, lot, "reception", operator=operator, **form.model_dump(exclude={"csrf_token"}))
    db.commit()
    return redirect(request, "lot_detail", lot_id=lot_id)


@router.post("/qa/lots/{lot_id}/placas")
def create_board(lot_id: UUID, request: Request, form: Annotated[BoardForm, Form()], db: Db):
    require_csrf(request, form.csrf_token)
    operator = authorized_operator(request)
    lot = qa.get_lot(db, SITE_CODE, lot_id)
    board = qa.register_board(db, lot, operator=operator, **form.model_dump(exclude={"csrf_token"}))
    board_id = board.id
    db.commit()
    return redirect(request, "board_detail", board_id=board_id)


@router.get("/qa/boards")
def boards(request: Request, db: Db, q: str = "", variant: str = ""):
    q = q.strip()[:64]
    query = local_boards()
    remote = select(RemoteBoard).where(RemoteBoard.consumer_site == SITE_CODE)
    if q:
        query = query.where(Board.serial.icontains(q, autoescape=True))
        remote = remote.where(RemoteBoard.serial.icontains(q, autoescape=True))
    if variant in VARIANTS:
        query = query.where(Board.variant == variant)
        remote = remote.where(RemoteBoard.variant == variant)
    return render(
        request, "boards.html", active="boards", q=q, variant=variant,
        boards=db.scalars(board_table(query).order_by(Board.serial)).all(),
        remote_boards=db.scalars(remote.order_by(RemoteBoard.serial)).all(),
        remote_state=db.get(RemoteSyncState, SITE_CODE),
    )


@router.get("/qa/boards/{board_id}")
def board_detail(board_id: UUID, request: Request, db: Db):
    board = qa.get_board(db, SITE_CODE, board_id)
    reception = qa.reception_for_board(board)
    conflict = db.scalar(select(OutboxEvent.id).where(
        OutboxEvent.site_code == SITE_CODE, OutboxEvent.entity_type == "board",
        OutboxEvent.entity_id == board.id, OutboxEvent.central_status == "conflict",
    ).limit(1)) is not None
    attachments = subject_files(db, SITE_CODE, [("board", board.id), *(("qa_record", row.id) for row in board.qa_records)])
    return render(
        request, "board.html", active="boards", board=board,
        reception=reception, visual=qa.latest(board, "visual"),
        release=qa.latest(board, "release"), ready=qa.release_ready(board),
        can_inspect=qa.accepted(reception), conflict=conflict, attachments=attachments,
        qa_cycle=qa.board_cycle(board)[0],
    )


@router.post("/qa/boards/{board_id}/visual")
def inspect_board(board_id: UUID, request: Request, form: Annotated[InspectionForm, Form()], db: Db):
    require_csrf(request, form.csrf_token)
    operator = authorized_operator(request)
    board = qa.get_board(db, SITE_CODE, board_id, locked=True)
    qa.record_qa(db, board, "visual", operator=operator, **form.model_dump(exclude={"csrf_token"}))
    db.commit()
    return redirect(request, "board_detail", board_id=board_id)


@router.post("/qa/boards/{board_id}/liberacion")
def release_board(board_id: UUID, request: Request, form: Annotated[ReleaseForm, Form()], db: Db):
    require_csrf(request, form.csrf_token)
    operator = authorized_operator(request, release=True)
    board = qa.get_board(db, SITE_CODE, board_id, locked=True)
    qa.record_qa(db, board, "release", result="accepted", operator=operator, **form.model_dump(exclude={"csrf_token"}))
    db.commit()
    return redirect(request, "board_detail", board_id=board_id)
