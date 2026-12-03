"""QC transitions shared by the station and its central projection."""

from datetime import datetime, timezone
import math
from uuid import uuid4, uuid5

from sqlalchemy import select

from . import qa, qc_emulator
from .evidence import EvidenceMetadata, save_blob, staged_file
from .models import Board, Lot, QcAttempt, QcNcr, QcRun
from .qc_contract import (
    PROFILE, RAILS, PilotProfile, QcResolution, QcReviewed, QcStarted, QcSweep, QcWarm,
    RecordedSweep, RecordedWarm,
)


STATES = {
    "warm_pending": "Caliente pendiente",
    "sweep_pending": "Barrido pendiente",
    "review_pending": "Revisión pendiente",
    "ncr_open": "NCR abierto",
    "repeat": "Repetición autorizada",
    "rework": "Retrabajo autorizado",
    "reject": "Rechazada",
    "accepted": "Aceptada en simulación",
}

SCENARIOS = {
    "normal": "Mediciones conformes",
    "warm_fail": "Ruido alto en caliente",
    "warm_invalid": "Captura caliente incompleta",
    "sweep_fail": "Respuesta baja en el barrido",
    "sweep_invalid": "Disparo de barrido ausente",
}


def state(attempt):
    if attempt.ncr:
        return attempt.ncr.action or "ncr_open"
    if attempt.reviewed_at:
        return "accepted"
    if attempt.sweep:
        return "review_pending"
    return "sweep_pending" if attempt.warm else "warm_pending"


def can_start(board):
    if not qa.latest(board, "release"):
        return False
    return not board.qc_attempts or state(board.qc_attempts[0]) in ("repeat", "rework")


def owned_run(db, site, run_id, *, locked=False):
    query = select(QcRun).where(QcRun.id == run_id, QcRun.site_code == site)
    run = db.scalar(query.with_for_update() if locked else query)
    if run is None:
        raise qa.QaError("No se encontró la corrida en esta sede.", 404)
    return run


def owned_attempt(db, site, attempt_id, *, locked=False):
    query = select(QcAttempt).join(QcAttempt.run).where(QcAttempt.id == attempt_id, QcRun.site_code == site)
    attempt = db.scalar(query)
    if attempt is None:
        raise qa.QaError("No se encontró el intento en esta sede.", 404)
    if locked:
        owned_run(db, site, attempt.run_id, locked=True)
        qa.lock_boards(db, [attempt.board])
        db.refresh(attempt)
    return attempt


def _start_attempt(db, site, board, payload, at):
    release = qa.latest(board, "release")
    if not can_start(board) or release.id != payload.qa_release_id:
        raise qa.QaError("La placa requiere una liberación vigente y una disposición que permita otro intento.")
    number = board.qc_attempts[0].attempt_no + 1 if board.qc_attempts else 1
    if payload.attempt_no != number:
        raise qa.QaError("El número de intento no corresponde al historial de la placa.")

    snapshot = {
        "site_code": site, "daphne": payload.daphne, "generator": payload.generator,
        "profile": payload.profile.model_dump(mode="json"), "operator": payload.operator, "created_at": at,
    }
    run = db.get(QcRun, payload.run_id)
    if run is None:
        run = QcRun(id=payload.run_id, **snapshot)
        db.add(run)
    elif any(getattr(run, field) != value for field, value in snapshot.items()):
        raise qa.QaError("La configuración de la corrida difiere del registro original.")
    if any(row.afe == payload.afe or row.board_id == board.id for row in run.attempts):
        raise qa.QaError("La placa o el AFE ya están asignados en la corrida.")

    attempt = QcAttempt(
        id=payload.attempt_id, run=run, qa_release=release,
        attempt_no=number, afe=payload.afe, scenario=payload.scenario,
    )
    board.qc_attempts.insert(0, attempt)
    return attempt


def _check_measurement(attempt, payload, profile):
    result = payload.result
    if isinstance(payload, QcWarm):
        if result.outcome == "invalid":
            valid = not result.power and not result.rms
            fails = False
        else:
            is_hpk = attempt.board.variant == "fd2-vd-hpk"
            valid = (
                len(result.rms) == 8 and {row.channel for row in result.rms} == set(range(8))
                and len(result.power) == 2 and {row.rail for row in result.power} == set(RAILS)
                and all((row.current_ma is None and row.readings == 1) if is_hpk
                        else (row.current_ma is not None and row.readings == profile.current_readings)
                        for row in result.power)
            )
            fails = bool(qc_emulator.warm_failures(profile, result.power, result.rms))
    else:
        if result.outcome == "invalid":
            valid = not result.response
            fails = False
        else:
            expected = {(channel, frequency) for channel in range(8) for frequency in profile.frequencies_hz}
            actual = {(row.channel, row.frequency_hz) for row in result.response}
            valid = len(result.response) == len(expected) and actual == expected
            fails = bool(qc_emulator.sweep_failures(profile, result.response))
    if not valid or (result.outcome != "invalid" and (result.outcome == "fail") != fails):
        raise qa.QaError("La cobertura o el resultado no coincide con el perfil QC emulado.", 422)


def _measure(attempt, payload, at):
    warm = isinstance(payload, QcWarm)
    stage = "warm" if warm else "sweep"
    if state(attempt) != f"{stage}_pending":
        raise qa.QaError("La etapa no está pendiente para este intento.")
    profile = PilotProfile.model_validate(attempt.run.profile)
    _check_measurement(attempt, payload, profile)
    schema = RecordedWarm if warm else RecordedSweep
    recorded = schema(**payload.result.model_dump(), operator=payload.operator, at=at)
    setattr(attempt, stage, recorded.model_dump(mode="json"))
    if recorded.outcome != "pass":
        attempt.ncr = QcNcr(stage=stage, kind=recorded.outcome, reason=recorded.reason, opened_at=at)


def apply_event(db, site, board, payload, at):
    if isinstance(payload, QcStarted):
        return _start_attempt(db, site, board, payload, at)

    attempt = db.get(QcAttempt, payload.attempt_id)
    if not attempt or attempt.board_id != board.id:
        raise qa.QaError("El intento QC no corresponde a esta placa.")
    if isinstance(payload, (QcWarm, QcSweep)):
        _measure(attempt, payload, at)
    elif isinstance(payload, QcResolution):
        if state(attempt) != "ncr_open":
            raise qa.QaError("El intento debe tener un NCR abierto.")
        if not payload.notes.strip():
            raise qa.QaError("La disposición requiere un motivo.", 422)
        attempt.ncr.action = payload.action
        attempt.ncr.resolved_by = payload.operator
        attempt.ncr.resolved_at = at
        attempt.ncr.resolution = payload.notes
    elif isinstance(payload, QcReviewed):
        if state(attempt) != "review_pending":
            raise qa.QaError("La revisión requiere las dos etapas conformes del mismo intento.")
        attempt.reviewer = payload.operator
        attempt.reviewed_at = at
        attempt.review_notes = payload.notes
    return attempt


def record_event(db, site, board, event_type, payload, at):
    sequence = qa.next_sequence(db, "board", board.id)
    attempt = apply_event(db, site, board, payload, at)
    qa.enqueue(db, site, "board", board.id, sequence, event_type, payload.model_dump(mode="json"), at=at)
    return attempt


def start_run(db, site, operator, daphne, assignments):
    ids = {board_id for _, board_id, _ in assignments}
    if not 1 <= len(ids) == len(assignments) <= 5:
        raise qa.QaError("Selecciona de una a cinco placas distintas para la corrida.", 422)
    boards = {board.id: board for board in db.scalars(select(Board).join(Lot).where(
        Board.id.in_(ids), Lot.site_code == site,
    ))}
    if boards.keys() != ids:
        raise qa.QaError("Hay placas que no pertenecen a esta sede.", 404)
    qa.lock_boards(db, list(boards.values()))
    run_id = uuid4()
    at = datetime.now(timezone.utc)
    for afe, board_id, scenario in assignments:
        board = boards[board_id]
        release = qa.latest(board, "release")
        if not can_start(board):
            raise qa.QaError(f"{board.serial} no está disponible para un nuevo intento de QC.")
        payload = QcStarted(
            lot_id=board.lot_id, attempt_id=uuid4(), run_id=run_id, qa_release_id=release.id,
            attempt_no=(board.qc_attempts[0].attempt_no + 1 if board.qc_attempts else 1),
            afe=afe, daphne=daphne, profile=PROFILE, scenario=scenario, operator=operator,
        )
        record_event(db, site, board, "qc.started", payload, at)
    return run_id


def _save_file(db, attempt, staged, root, filename, at):
    if staged.size:
        metadata = EvidenceMetadata(
            id=uuid5(attempt.id, filename), subject_type="qc_attempt", subject_id=attempt.id,
            filename=filename, size_bytes=staged.size, sha256=staged.digest.hexdigest(), created_at=at,
        )
        save_blob(db, attempt.run.site_code, metadata, staged, root)


def run_stage(db, run, stage, operator, manual, root):
    attempts = [attempt for attempt in run.attempts if state(attempt) == f"{stage}_pending"]
    if not attempts or (stage == "sweep" and any(state(row) == "warm_pending" for row in run.attempts)):
        raise qa.QaError("Completa la etapa anterior de la corrida antes de continuar.")
    qa.lock_boards(db, [attempt.board for attempt in attempts])
    profile = PilotProfile.model_validate(run.profile)
    if stage == "warm":
        for attempt in attempts:
            if attempt.board.variant == "fd2-vd-hpk" and attempt.scenario != "warm_invalid":
                voltages = manual.get(attempt.afe) or ()
                if len(voltages) != 2 or not all(math.isfinite(value) and 0 <= value <= 20 for value in voltages):
                    raise qa.QaError(f"Registra las dos tensiones manuales de {attempt.board.serial} entre 0 y 20 V.", 422)

    for attempt in attempts:
        with staged_file(root) as staged:
            if stage == "warm":
                result, power = qc_emulator.warm_test(attempt, profile, manual.get(attempt.afe), staged.write)
                event_class = QcWarm
            else:
                result = qc_emulator.sweep_test(attempt, profile, staged.write)
                power = None
                event_class = QcSweep
            at = datetime.now(timezone.utc)
            payload = event_class(
                lot_id=attempt.board.lot_id, attempt_id=attempt.id, operator=operator, result=result,
            )
            record_event(db, run.site_code, attempt.board, f"qc.{stage}", payload, at)
            _save_file(db, attempt, staged, root, f"qc-{stage}-ondas.csv", at)
            if power:
                with staged_file(root) as supply:
                    supply.write(power)
                    _save_file(db, attempt, supply, root, "qc-warm-alimentacion.csv", at)
