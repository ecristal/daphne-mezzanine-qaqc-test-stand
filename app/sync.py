"""Send the station's durable queue to the central service via loopback."""

import argparse
from dataclasses import dataclass, field
from datetime import datetime, timezone
import http.client
import os
from pathlib import Path
import time
from urllib.parse import urlsplit

from pydantic import TypeAdapter, ValidationError
from sqlalchemy import case, delete, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from .database import SITE_CODE, create_database_engine
from .evidence import EvidenceAck, EvidenceMetadata, blob_path, storage_root
from .models import EvidenceFile, OutboxEvent, RemoteBoard, RemoteSyncState
from .sync_contract import Acknowledgment, BoardSnapshot, Secret, SiteCode, SyncEvent


class SyncError(Exception):
    pass


@dataclass(frozen=True)
class CentralClient:
    url: str
    token: str = field(repr=False)
    site: str | None = None

    def __post_init__(self):
        endpoint = urlsplit(self.url)
        if (endpoint.scheme != "http" or endpoint.hostname not in {"127.0.0.1", "localhost"}
                or endpoint.username or endpoint.path not in ("", "/") or endpoint.query or endpoint.fragment):
            raise RuntimeError("La URL del central debe ser HTTP en la interfaz local del túnel.")
        TypeAdapter(Secret).validate_python(self.token)
        if self.site is not None:
            TypeAdapter(SiteCode).validate_python(self.site)

    def request(self, method, path, body=None, headers=None):
        endpoint = urlsplit(self.url)
        connection = http.client.HTTPConnection(endpoint.hostname, endpoint.port, timeout=5)
        try:
            site_header = {"X-Mezz-Site": self.site} if self.site else {}
            connection.request(method, path, body, {
                **(headers or {}), **site_header, "Authorization": f"Bearer {self.token}",
            })
            response = connection.getresponse()
            if response.status != 200:
                raise SyncError(f"El central devolvió HTTP {response.status} para {path}.")
            return response.read()
        except (OSError, http.client.HTTPException) as exc:
            raise SyncError("El central no está disponible por el túnel.") from exc
        finally:
            connection.close()

    def send(self, event):
        try:
            acknowledgment = Acknowledgment.model_validate_json(self.request(
                "POST", "/sync/v1/events", event.model_dump_json().encode("utf-8"),
                {"Content-Type": "application/json"},
            ))
        except ValidationError:
            raise SyncError("El central devolvió una confirmación inválida.") from None
        if acknowledgment.id != event.id:
            raise SyncError("La confirmación corresponde a otro evento.")
        return acknowledgment

    def snapshot(self):
        try:
            return BoardSnapshot.model_validate_json(self.request("GET", "/sync/v1/boards", headers={"X-Mezz-QC": "1"}))
        except ValidationError:
            raise SyncError("El central devolvió un listado inválido.") from None

    def send_evidence(self, metadata, path):
        try:
            with path.open("rb") as handle:
                if os.fstat(handle.fileno()).st_size != metadata.size_bytes:
                    raise SyncError("El tamaño del archivo local cambió después de la carga.")
                result = self.request("PUT", f"/sync/v1/evidence/{metadata.id}", handle, {
                    "Content-Type": "application/octet-stream", "Content-Length": str(metadata.size_bytes),
                    "X-Mezz-Evidence": metadata.header(),
                })
            acknowledgment = EvidenceAck.model_validate_json(result)
        except OSError:
            raise SyncError("No se pudo leer el archivo de evidencia local.") from None
        except ValidationError:
            raise SyncError("El central devolvió una confirmación de evidencia inválida.") from None
        if acknowledgment.id != metadata.id or acknowledgment.sha256 != metadata.sha256:
            raise SyncError("La confirmación no corresponde al archivo enviado.")
        return acknowledgment


def configured_client():
    try:
        return CentralClient(
            os.environ["MEZZ_CENTRAL_URL"], Path(os.environ["MEZZ_SYNC_TOKEN_FILE"]).read_text().strip(), SITE_CODE,
        )
    except (KeyError, OSError, ValidationError):
        raise RuntimeError("Define MEZZ_CENTRAL_URL y un MEZZ_SYNC_TOKEN_FILE válido.") from None


def transfer_events(engine, client, site=SITE_CODE):
    sent = 0
    while True:
        with Session(engine) as db:
            pending = db.scalars(select(OutboxEvent).where(
                OutboxEvent.site_code == site, OutboxEvent.sent_at.is_(None),
            ).order_by(
                OutboxEvent.created_at, case((OutboxEvent.entity_type == "lot", 0), else_=1),
                OutboxEvent.entity_id, OutboxEvent.sequence_no,
            ).limit(100)).all()
            events = [SyncEvent(
                id=row.id, entity_type=row.entity_type, entity_id=row.entity_id,
                sequence_no=row.sequence_no, event_type=row.event_type,
                recorded_at=row.created_at, payload=row.payload,
            ) for row in pending]
        if not events:
            return sent

        for event in events:
            acknowledgment = client.send(event)
            with engine.begin() as conn:
                result = conn.execute(update(OutboxEvent).where(
                    OutboxEvent.id == event.id, OutboxEvent.site_code == site, OutboxEvent.sent_at.is_(None),
                ).values(sent_at=datetime.now(timezone.utc), central_status=acknowledgment.status))
                sent += result.rowcount


def refresh_boards(engine, client, site=SITE_CODE):
    snapshot = client.snapshot()
    received_at = datetime.now(timezone.utc)
    with engine.begin() as conn:
        updated = conn.execute(insert(RemoteSyncState).values(
            consumer_site=site, snapshot_at=snapshot.snapshot_at, received_at=received_at,
        ).on_conflict_do_update(
            index_elements=[RemoteSyncState.consumer_site],
            set_={"snapshot_at": snapshot.snapshot_at, "received_at": received_at},
            where=RemoteSyncState.snapshot_at < snapshot.snapshot_at,
        ))
        if updated.rowcount:
            conn.execute(delete(RemoteBoard).where(RemoteBoard.consumer_site == site))
            if snapshot.boards:
                conn.execute(insert(RemoteBoard), [
                    {**board.model_dump(), "consumer_site": site, "received_at": received_at}
                    for board in snapshot.boards
                ])
    return len(snapshot.boards)


def synchronize(engine, client, site=SITE_CODE):
    sent = transfer_events(engine, client, site)
    remote = refresh_boards(engine, client, site)
    return sent, remote


def transfer_evidence(engine, client, site=SITE_CODE, root=None):
    root = storage_root() if root is None else root
    with Session(engine) as db:
        pending = [EvidenceMetadata.from_row(row) for row in db.scalars(select(EvidenceFile).where(
            EvidenceFile.site_code == site, EvidenceFile.confirmed_at.is_(None),
        ).order_by(EvidenceFile.created_at, EvidenceFile.id))]
    confirmed = 0
    for metadata in pending:
        acknowledgment = client.send_evidence(metadata, blob_path(root, metadata.id))
        with engine.begin() as conn:
            result = conn.execute(update(EvidenceFile).where(
                EvidenceFile.id == metadata.id, EvidenceFile.site_code == site, EvidenceFile.confirmed_at.is_(None),
            ).values(confirmed_at=acknowledgment.confirmed_at))
            confirmed += result.rowcount
    return confirmed


def main():
    parser = argparse.ArgumentParser(description="Sincronización de la sede")
    parser.add_argument("--watch", action="store_true", help="Reintentar automáticamente")
    parser.add_argument("--interval", type=float, default=5)
    options = parser.parse_args()
    if not 0.1 <= options.interval <= 300:
        parser.error("--interval debe estar entre 0.1 y 300 segundos")
    engine = create_database_engine()
    try:
        client = configured_client()
        last_issue = None
        last_remote = None
        while True:
            try:
                sent, remote = synchronize(engine, client)
                files = transfer_evidence(engine, client)
                if sent or files or last_issue or last_remote != remote or not options.watch:
                    print(f"Eventos confirmados: {sent} · Placas de otras sedes: {remote} · Archivos confirmados: {files}",
                          flush=True)
                last_issue, last_remote = None, remote
            except SyncError as exc:
                if not options.watch:
                    raise SystemExit(str(exc)) from None
                if str(exc) != last_issue:
                    print(f"{exc} Se reintentará.", flush=True)
                last_issue = str(exc)
            if not options.watch:
                return
            time.sleep(options.interval)
    except KeyboardInterrupt:
        return
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
