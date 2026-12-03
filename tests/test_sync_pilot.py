"""Integration checks using temporary PostgreSQL databases and real HTTP."""

from contextlib import contextmanager
from datetime import date
import http.client
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session

from app import qa
from app.central import initialize_central
from app.database import create_database_engine
from app.migrate import migrate
from app.models import Board, Lot, OutboxEvent, QaRecord, SyncReceipt
from app.sync import CentralClient, SyncError, transfer_events
from app.sync_contract import SyncEvent


SITE_A = "PILOTO-A"
SITE_B = "PILOTO-B"


@contextmanager
def temporary_database(base_url):
    name = f"mezz_verify_{uuid4().hex}"
    admin = create_engine(base_url.set(database="postgres"), isolation_level="AUTOCOMMIT")
    engine = create_engine(base_url.set(database=name))
    with admin.connect() as conn:
        conn.exec_driver_sql(f"CREATE DATABASE {name}")
    try:
        yield engine
    finally:
        engine.dispose()
        with admin.connect() as conn:
            conn.exec_driver_sql(f"DROP DATABASE {name}")
        admin.dispose()


def available_port():
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        return reservation.getsockname()[1]


@contextmanager
def serve(application, env):
    port = available_port()
    with tempfile.TemporaryFile(mode="w+t") as log:
        process = subprocess.Popen([
            sys.executable, "-m", "uvicorn", application, "--factory", "--host", "127.0.0.1",
            "--port", str(port), "--log-level", "warning",
        ], env={**os.environ, **env}, stdout=log, stderr=log)
        try:
            deadline = time.monotonic() + 10
            while process.poll() is None and time.monotonic() < deadline:
                try:
                    status, _ = http_request(port, "/healthz")
                    if status == 200:
                        break
                except OSError:
                    pass
                time.sleep(0.1)
            else:
                log.seek(0)
                raise RuntimeError(f"No se pudo arrancar {application}: {log.read()}")
            yield port
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()


def http_request(port, path, *, method="GET", body=None, headers=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request(method, path, body=body, headers=headers or {})
        response = conn.getresponse()
        return response.status, response.read()
    finally:
        conn.close()


def database_env(engine):
    return {"MEZZ_DATABASE_URL": engine.url.render_as_string(hide_password=False)}


@contextmanager
def central_settings(engine, directory):
    credentials = {
        SITE_A: {"name": "Sede A", "token": secrets.token_urlsafe(32)},
        SITE_B: {"name": "Sede B", "token": secrets.token_urlsafe(32)},
    }
    config = Path(directory) / "sites.json"
    config.write_text(json.dumps(credentials))
    config.chmod(0o600)
    env = {**database_env(engine), "MEZZ_SYNC_SITES_FILE": str(config)}
    with patch.dict(os.environ, env):
        initialize_central()
        initialize_central()
    yield env, {key: value["token"] for key, value in credentials.items()}


def create_board(engine, site, serial, *, release=False):
    with Session(engine) as db, db.begin():
        lot = qa.register_lot(
            db, site, reference=f"L-{serial}", supplier="Proveedor de prueba",
            received_on=date(2026, 12, 3), quantity=1, operator="Operadora QA",
        )
        db.flush()
        board = qa.register_board(
            db, lot, serial=serial, revision="A", variant="fd1-hd", operator="Operadora QA",
        )
        db.flush()
        if release:
            qa.record_qa(db, lot, "reception", result="accepted", operator="Operadora QA", evidence_ref="CERT-TEST")
            qa.record_qa(db, board, "visual", result="accepted", operator="Operadora QA", evidence_ref="PHOTO-TEST")
            qa.record_qa(db, board, "release", result="accepted", operator="Revisora QA")
        return lot.id, board.id


def as_message(row):
    return SyncEvent(
        id=row.id, entity_type=row.entity_type, entity_id=row.entity_id,
        sequence_no=row.sequence_no, event_type=row.event_type,
        recorded_at=row.created_at, payload=row.payload,
    )


class SyncPilotTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        probe = create_database_engine()
        cls.base_url = probe.url
        probe.dispose()

    def test_receipt_replay_and_ownership(self):
        with (
            temporary_database(self.base_url) as local,
            temporary_database(self.base_url) as central,
            tempfile.TemporaryDirectory() as workdir,
            central_settings(central, workdir) as (env, tokens),
            serve("app.central:create_app", env) as port,
        ):
            migrate(local, SITE_A, "Sede A")
            lot_id, board_id = create_board(local, SITE_A, "DEMO-SYNC-A", release=True)
            with Session(local) as db:
                entry = db.scalar(select(OutboxEvent).where(OutboxEvent.event_type == "board.registered"))
                event = as_message(entry)
                qa_time = db.scalar(select(QaRecord.created_at).where(QaRecord.stage == "release"))
                self.assertEqual(db.scalar(select(func.count()).select_from(OutboxEvent)), 5)

            client = CentralClient(f"http://127.0.0.1:{port}", tokens[SITE_A])
            self.assertEqual(transfer_events(local, client, SITE_A), 5)
            self.assertEqual(transfer_events(local, client, SITE_A), 0)
            result = client.send(event)
            self.assertEqual(client.send(event), result)
            changed = event.model_copy(update={"payload": {**event.payload, "revision": "B"}})
            with self.assertRaisesRegex(SyncError, "409"):
                client.send(changed)

            client_b = CentralClient(f"http://127.0.0.1:{port}", tokens[SITE_B])
            cross_site = event.model_copy(update={"id": uuid4(), "entity_id": uuid4()})
            with self.assertRaisesRegex(SyncError, "403"):
                client_b.send(cross_site)
            stranger = CentralClient(f"http://127.0.0.1:{port}", secrets.token_urlsafe(32))
            with self.assertRaisesRegex(SyncError, "401"):
                stranger.send(event)

            with Session(central) as db:
                self.assertEqual(db.get(Lot, lot_id).site_code, SITE_A)
                self.assertEqual(db.get(Board, board_id).lot_id, lot_id)
                self.assertEqual(db.scalar(select(func.count()).select_from(SyncReceipt)), 5)
                self.assertEqual(db.scalar(select(QaRecord.created_at).where(QaRecord.stage == "release")), qa_time)
            with Session(local) as db:
                self.assertEqual(db.scalar(select(func.count()).select_from(OutboxEvent).where(
                    OutboxEvent.sent_at.is_(None)
                )), 0)
