"""Operator and reviewer entry points for the emulated QC workflow."""

from datetime import datetime, timezone
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Form, Request
from pydantic import Field
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload
from starlette.responses import RedirectResponse

from . import qa, qc
from .auth import authorized_operator, require_operator
from .database import SITE_CODE, get_db
from .evidence import storage_root, subject_files
from .forms import FormFields, ReleaseForm
from .models import Board, Lot, QcAttempt, QcRun
from .qc_contract import QcResolution, QcReviewed, Scenario
from .templating import render, require_csrf


router = APIRouter(prefix="/qc", dependencies=[Depends(require_operator)])
Db = Annotated[Session, Depends(get_db)]


class RunForm(FormFields):
    daphne: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9][A-Za-z0-9._/-]*$")
    boards: list[str] = Field(min_length=5, max_length=5)
    scenarios: list[Scenario] = Field(min_length=5, max_length=5)


class WarmForm(FormFields):
    voltage_5v: list[str] = Field(min_length=5, max_length=5)
    voltage_2v: list[str] = Field(min_length=5, max_length=5)


class ResolutionForm(FormFields):
    action: Literal["repeat", "rework", "reject"]
    notes: str = Field(min_length=1, max_length=2000)


def redirect(request, page, **values):
    return RedirectResponse(request.url_for(page, **values), status_code=303)


@router.get("")
def qc_overview(request: Request, db: Db):
    runs = db.scalars(select(QcRun).where(QcRun.site_code == SITE_CODE).options(
        selectinload(QcRun.attempts).selectinload(QcAttempt.ncr),
    ).order_by(QcRun.created_at.desc(), QcRun.id)).all()
    boards = []
    if request.state.actor.role != "viewer":
        local = db.scalars(select(Board).join(Lot).where(Lot.site_code == SITE_CODE).options(
            selectinload(Board.qa_records),
            selectinload(Board.qc_attempts).selectinload(QcAttempt.ncr),
            selectinload(Board.qc_attempts).selectinload(QcAttempt.qa_release),
        ).order_by(Board.serial))
        boards = [board for board in local if qc.can_start(board)]
    return render(request, "qc_overview.html", active="qc_overview", runs=runs, boards=boards, scenarios=qc.SCENARIOS)


@router.post("/runs")
def qc_create_run(request: Request, form: Annotated[RunForm, Form()], db: Db):
    require_csrf(request, form.csrf_token)
    operator = authorized_operator(request)
    try:
        assignments = [(afe, UUID(board), scenario) for afe, (board, scenario) in enumerate(
            zip(form.boards, form.scenarios)
        ) if board]
    except ValueError:
        raise qa.QaError("Selecciona placas registradas en esta sede.", 422) from None
    run_id = qc.start_run(db, SITE_CODE, operator, form.daphne, assignments)
    db.commit()
    return redirect(request, "qc_run_detail", run_id=run_id)


@router.get("/runs/{run_id}")
def qc_run_detail(run_id: UUID, request: Request, db: Db):
    run = qc.owned_run(db, SITE_CODE, run_id)
    warm_pending = [row for row in run.attempts if qc.state(row) == "warm_pending"]
    hpks = {row.afe: row for row in warm_pending if row.board.variant == "fd2-vd-hpk" and row.scenario != "warm_invalid"}
    return render(
        request, "qc_run.html", active="qc_overview", run=run, scenarios=qc.SCENARIOS, hpks=hpks,
        warm_pending=bool(warm_pending),
        sweep_pending=not warm_pending and any(qc.state(row) == "sweep_pending" for row in run.attempts),
    )


@router.post("/runs/{run_id}/caliente")
def qc_warm(run_id: UUID, request: Request, form: Annotated[WarmForm, Form()], db: Db):
    require_csrf(request, form.csrf_token)
    operator = authorized_operator(request)
    run = qc.owned_run(db, SITE_CODE, run_id, locked=True)
    manual = {}
    for row in run.attempts:
        if row.board.variant == "fd2-vd-hpk" and row.scenario != "warm_invalid" and qc.state(row) == "warm_pending":
            try:
                manual[row.afe] = (float(form.voltage_5v[row.afe]), float(form.voltage_2v[row.afe]))
            except ValueError:
                raise qa.QaError(f"Indica las dos tensiones manuales para {row.board.serial}.", 422) from None
    qc.run_stage(db, run, "warm", operator, manual, storage_root())
    db.commit()
    return redirect(request, "qc_run_detail", run_id=run_id)


@router.post("/runs/{run_id}/barrido")
def qc_sweep(run_id: UUID, request: Request, form: Annotated[FormFields, Form()], db: Db):
    require_csrf(request, form.csrf_token)
    operator = authorized_operator(request)
    run = qc.owned_run(db, SITE_CODE, run_id, locked=True)
    qc.run_stage(db, run, "sweep", operator, {}, storage_root())
    db.commit()
    return redirect(request, "qc_run_detail", run_id=run_id)


@router.get("/attempts/{attempt_id}")
def qc_attempt_detail(attempt_id: UUID, request: Request, db: Db):
    attempt = qc.owned_attempt(db, SITE_CODE, attempt_id)
    response = {
        (row["channel"], row["frequency_hz"]): row["value_mv"]
        for row in (attempt.sweep or {}).get("response", [])
    }
    return render(
        request, "qc_attempt.html", active="qc_overview", attempt=attempt, scenarios=qc.SCENARIOS,
        attachments=subject_files(db, SITE_CODE, [("qc_attempt", attempt.id)]), response=response,
    )


@router.post("/attempts/{attempt_id}/ncr")
def qc_resolve(attempt_id: UUID, request: Request, form: Annotated[ResolutionForm, Form()], db: Db):
    require_csrf(request, form.csrf_token)
    operator = authorized_operator(request, release=True)
    attempt = qc.owned_attempt(db, SITE_CODE, attempt_id, locked=True)
    payload = QcResolution(
        lot_id=attempt.board.lot_id, attempt_id=attempt.id, operator=operator, action=form.action, notes=form.notes,
    )
    qc.record_event(db, SITE_CODE, attempt.board, "qc.ncr", payload, datetime.now(timezone.utc))
    db.commit()
    return redirect(request, "qc_attempt_detail", attempt_id=attempt_id)


@router.post("/attempts/{attempt_id}/revision")
def qc_review(attempt_id: UUID, request: Request, form: Annotated[ReleaseForm, Form()], db: Db):
    require_csrf(request, form.csrf_token)
    operator = authorized_operator(request, release=True)
    attempt = qc.owned_attempt(db, SITE_CODE, attempt_id, locked=True)
    payload = QcReviewed(lot_id=attempt.board.lot_id, attempt_id=attempt.id, operator=operator, notes=form.notes)
    qc.record_event(db, SITE_CODE, attempt.board, "qc.review", payload, datetime.now(timezone.utc))
    db.commit()
    return redirect(request, "qc_attempt_detail", attempt_id=attempt_id)
