"""Send the station's durable queue to the central service via loopback."""

from dataclasses import dataclass, field
from datetime import datetime, timezone
import http.client
import os
from pathlib import Path
from urllib.parse import urlsplit

from pydantic import TypeAdapter, ValidationError
from sqlalchemy import case, select, update
from sqlalchemy.orm import Session

from .database import SITE_CODE, create_database_engine
from .models import OutboxEvent
from .sync_contract import Acknowledgment, Secret, SyncEvent


class SyncError(Exception):
    pass


@dataclass(frozen=True)
class CentralClient:
    url: str
    token: str = field(repr=False)

    def __post_init__(self):
        endpoint = urlsplit(self.url)
        if (endpoint.scheme != "http" or endpoint.hostname not in {"127.0.0.1", "localhost"}
                or endpoint.username or endpoint.path not in ("", "/") or endpoint.query or endpoint.fragment):
            raise RuntimeError("La URL del central debe ser HTTP en la interfaz local del túnel.")
        TypeAdapter(Secret).validate_python(self.token)

    def request(self, method, path, body=None, headers=None):
        endpoint = urlsplit(self.url)
        connection = http.client.HTTPConnection(endpoint.hostname, endpoint.port, timeout=5)
        try:
            connection.request(method, path, body, {
                **(headers or {}), "Authorization": f"Bearer {self.token}",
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


def configured_client():
    try:
        return CentralClient(os.environ["MEZZ_CENTRAL_URL"], Path(os.environ["MEZZ_SYNC_TOKEN_FILE"]).read_text().strip())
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
            client.send(event)
            with engine.begin() as conn:
                result = conn.execute(update(OutboxEvent).where(
                    OutboxEvent.id == event.id, OutboxEvent.site_code == site, OutboxEvent.sent_at.is_(None),
                ).values(sent_at=datetime.now(timezone.utc)))
                sent += result.rowcount


def main():
    engine = create_database_engine()
    try:
        print(f"Eventos confirmados: {transfer_events(engine, configured_client())}")
    except SyncError as exc:
        raise SystemExit(str(exc)) from None
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
