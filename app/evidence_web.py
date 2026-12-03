from datetime import datetime, timezone
from typing import Annotated
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from pydantic import ValidationError
from sqlalchemy.orm import Session
from starlette.responses import FileResponse, RedirectResponse

from .auth import authorized_operator, require_operator
from .database import SITE_CODE, get_db
from .evidence import CHUNK_SIZE, EvidenceMetadata, Subject, blob_path, save_blob, staged_file, storage_root, subject_page
from .models import EvidenceFile
from .qa import QaError
from .templating import require_csrf


router = APIRouter(dependencies=[Depends(require_operator)])
Db = Annotated[Session, Depends(get_db)]


@router.post("/qa/evidence/{subject_type}/{subject_id}")
def upload_evidence(
    subject_type: Subject,
    subject_id: UUID,
    request: Request,
    file: Annotated[UploadFile, File()],
    csrf_token: Annotated[str, Form(max_length=128)],
    db: Db,
):
    require_csrf(request, csrf_token)
    authorized_operator(request)
    page, parameters = subject_page(db, SITE_CODE, subject_type, subject_id)
    root = storage_root()
    with staged_file(root) as staged:
        while chunk := file.file.read(CHUNK_SIZE):
            staged.write(chunk)
        try:
            metadata = EvidenceMetadata(
                id=uuid4(), subject_type=subject_type, subject_id=subject_id,
                filename=file.filename or "", size_bytes=staged.size,
                sha256=staged.digest.hexdigest(), created_at=datetime.now(timezone.utc),
            )
        except ValidationError:
            raise QaError("Adjunta un archivo con contenido y un nombre válido.", 422) from None
        save_blob(db, SITE_CODE, metadata, staged, root)
        db.commit()
    return RedirectResponse(request.url_for(page, **parameters), status_code=303)


@router.get("/qa/evidence/{file_id}")
def download_evidence(file_id: UUID, db: Db):
    evidence = db.get(EvidenceFile, file_id)
    path = blob_path(storage_root(), file_id)
    if not evidence or evidence.site_code != SITE_CODE or not path.is_file():
        raise QaError("No se encontró el archivo en esta sede.", 404)
    return FileResponse(path, filename=evidence.filename, media_type="application/octet-stream")
