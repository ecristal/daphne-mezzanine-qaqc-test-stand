"""Local evidence storage and verified transfer metadata."""

import base64
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import os
from pathlib import Path
import tempfile
from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, Field, field_validator
from sqlalchemy import select, tuple_

from .database import SITE_CODE
from .models import Board, EvidenceFile, Lot, QaRecord, QcAttempt, SerialConflict, SyncReceipt
from .qa import QaError
from .sync_contract import Message


Subject = Literal["lot", "board", "qa_record", "qc_attempt"]
MAX_BYTES = 64 * 1024 * 1024
CHUNK_SIZE = 64 * 1024


class EvidenceMetadata(Message):
    id: UUID
    subject_type: Subject
    subject_id: UUID
    filename: str = Field(min_length=1, max_length=200)
    size_bytes: int = Field(ge=1, le=MAX_BYTES)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    created_at: AwareDatetime

    @field_validator("filename")
    @classmethod
    def safe_filename(cls, value):
        if value in (".", "..") or any(char in "/\\" or not char.isprintable() for char in value):
            raise ValueError("Nombre de archivo inválido")
        return value

    def header(self):
        return base64.urlsafe_b64encode(self.model_dump_json().encode("utf-8")).decode("ascii")

    @classmethod
    def from_header(cls, value):
        if len(value) > 4096:
            raise ValueError("Metadatos de evidencia demasiado largos")
        return cls.model_validate_json(base64.b64decode(value, altchars=b"-_", validate=True))

    @classmethod
    def from_row(cls, row):
        return cls(
            id=row.id, subject_id=row.subject_id, subject_type=row.subject_type,
            filename=row.filename, size_bytes=row.size_bytes, sha256=row.sha256, created_at=row.created_at,
        )


class EvidenceAck(Message):
    id: UUID
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    confirmed_at: AwareDatetime


def storage_root(central=False):
    pilot = Path(os.environ.get("MEZZ_PILOT_HOME", Path.home() / ".local/share/daphne-mezzanine-qaqc"))
    default = pilot / "evidence" / ("central" if central else SITE_CODE)
    return Path(os.environ.get("MEZZ_EVIDENCE_DIR", default))


def blob_path(root, identifier):
    return root / str(identifier)


class StagingFile:
    def __init__(self, handle):
        self.handle = handle
        self.path = Path(handle.name)
        self.size = 0
        self.digest = hashlib.sha256()

    def write(self, data):
        self.size += len(data)
        if self.size > MAX_BYTES:
            raise QaError("El archivo excede el límite de 64 MiB.", 413)
        self.digest.update(data)
        self.handle.write(data)

    def store(self, destination):
        self.handle.flush()
        os.fsync(self.handle.fileno())
        self.handle.close()
        self.path.replace(destination)


@contextmanager
def staged_file(root):
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=root, prefix=".incoming-", delete=False) as handle:
        staged = StagingFile(handle)
        try:
            yield staged
        finally:
            staged.path.unlink(missing_ok=True)


def subject_page(db, site, subject_type, subject_id, *, central=False):
    board_id = subject_id if subject_type == "board" else None
    lot_id = subject_id if subject_type == "lot" else None
    if subject_type == "qa_record":
        record = db.get(QaRecord, subject_id)
        if record:
            board_id, lot_id = record.board_id, record.lot_id
        elif central:
            receipt = db.scalar(select(SyncReceipt).where(
                SyncReceipt.site_code == site, SyncReceipt.status == "conflict",
                SyncReceipt.payload["record_id"].astext == str(subject_id),
            ))
            if receipt:
                board_id = receipt.entity_id
    if subject_type == "qc_attempt":
        attempt = db.get(QcAttempt, subject_id)
        if attempt:
            board_id = attempt.board_id
        elif central:
            receipt = db.scalar(select(SyncReceipt).where(
                SyncReceipt.site_code == site, SyncReceipt.status == "conflict",
                SyncReceipt.event_type == "qc.started", SyncReceipt.payload["attempt_id"].astext == str(subject_id),
            ))
            if receipt:
                board_id = receipt.entity_id
    if board_id:
        board = db.get(Board, board_id)
        if board:
            lot_id = board.lot_id
        elif central:
            conflict = db.get(SerialConflict, board_id)
            if conflict:
                lot_id = conflict.contender_lot_id
    lot = db.get(Lot, lot_id) if lot_id else None
    if not lot:
        raise QaError("El registro de origen todavía no está disponible.", 409 if central else 404)
    if lot.site_code != site:
        raise QaError("El registro de origen pertenece a otra sede.", 403 if central else 404)
    if subject_type == "qc_attempt":
        return "qc_attempt_detail", {"attempt_id": subject_id}
    return ("board_detail", {"board_id": board_id}) if board_id else ("lot_detail", {"lot_id": lot_id})


def save_blob(db, site, metadata, staged, root, *, central=False):
    if staged.size != metadata.size_bytes or staged.digest.hexdigest() != metadata.sha256:
        raise QaError("El tamaño o la suma SHA-256 del archivo no coinciden.", 422)
    existing = db.get(EvidenceFile, metadata.id)
    path = blob_path(root, metadata.id)
    if existing:
        if existing.site_code != site or EvidenceMetadata.from_row(existing) != metadata:
            raise QaError("El identificador ya corresponde a otra evidencia.", 409)
        # A verified retry can also restore a missing or damaged file.
        with_hash = None
        if path.is_file():
            with path.open("rb") as handle:
                with_hash = hashlib.file_digest(handle, "sha256").hexdigest()
        if with_hash != metadata.sha256:
            staged.store(path)
        return existing
    row = EvidenceFile(
        **metadata.model_dump(), site_code=site,
        confirmed_at=datetime.now(timezone.utc) if central else None,
    )
    db.add(row)
    db.flush()
    staged.store(path)
    return row


def subject_files(db, site, subjects):
    result = {}
    for row in db.scalars(select(EvidenceFile).where(
        EvidenceFile.site_code == site, tuple_(EvidenceFile.subject_type, EvidenceFile.subject_id).in_(subjects),
    ).order_by(EvidenceFile.created_at, EvidenceFile.filename)):
        result.setdefault((row.subject_type, row.subject_id), []).append(row)
    return result
