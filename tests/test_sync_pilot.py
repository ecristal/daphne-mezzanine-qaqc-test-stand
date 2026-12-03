"""Integration checks using temporary PostgreSQL databases and real HTTP."""

from contextlib import contextmanager
from datetime import date
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import secrets
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from urllib.parse import urlencode
from uuid import uuid4

from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session

from app import qa
from app.auth import register_operator
from app.central import initialize_central
from app.database import create_database_engine
from app.evidence import EvidenceMetadata, blob_path
from app.migrate import migrate
from app.models import Board, EvidenceFile, Lot, OutboxEvent, QaRecord, RemoteBoard, RemoteSyncState, SerialConflict, SyncReceipt
from app.sync import CentralClient, SyncError, synchronize, transfer_evidence, transfer_events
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
def serve(application, env, port=None):
    port = port or available_port()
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


def create_board(engine, site, serial, *, release=False, variant="fd1-hd"):
    with Session(engine) as db, db.begin():
        lot = qa.register_lot(
            db, site, reference=f"L-{serial}", supplier="Proveedor de prueba",
            received_on=date(2026, 12, 3), quantity=1, operator="Operadora QA",
        )
        db.flush()
        board = qa.register_board(
            db, lot, serial=serial, revision="A", variant=variant, operator="Operadora QA",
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


class StationBrowser:
    def __init__(self, port):
        self.port = port
        self.cookies = {}
        self.csrf = ""

    def request(self, path, form=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            headers = {"Cookie": "; ".join(f"{key}={value}" for key, value in self.cookies.items())}
            body = None
            if form is not None:
                body = urlencode({"csrf_token": self.csrf, **form}, doseq=True)
                headers["Content-Type"] = "application/x-www-form-urlencoded"
            conn.request("GET" if body is None else "POST", path, body=body, headers=headers)
            response = conn.getresponse()
            for key, value in response.getheaders():
                if key.lower() == "set-cookie":
                    name, _, cookie = value.split(";", 1)[0].partition("=")
                    self.cookies[name] = cookie
            page = response.read().decode()
            token = re.search(r'name="csrf_token" value="([^"]+)"', page)
            if token:
                self.csrf = token[1]
            return response.status, page
        finally:
            conn.close()

    def login(self, username, password):
        self.request("/login")
        status, _ = self.request("/login", {"username": username, "password": password})
        if status != 303:
            raise RuntimeError(f"No se pudo iniciar sesión. HTTP {status}")

    def upload(self, path, filename, content):
        boundary = uuid4().hex
        prefix = (
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"csrf_token\"\r\n\r\n{self.csrf}\r\n"
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{filename}\"\r\n"
            "Content-Type: application/octet-stream\r\n\r\n"
        )
        return http_request(
            self.port, path, method="POST",
            body=prefix.encode() + content + f"\r\n--{boundary}--\r\n".encode(),
            headers={
                "Cookie": "; ".join(f"{key}={value}" for key, value in self.cookies.items()),
                "Content-Type": f"multipart/form-data; boundary={boundary}",
            },
        )


@contextmanager
def watch(engine, url, token, site, directory):
    token_file = Path(directory) / "station.token"
    token_file.write_text(token)
    token_file.chmod(0o600)
    env = {
        **os.environ, **database_env(engine), "MEZZ_SITE_CODE": site,
        "MEZZ_CENTRAL_URL": url, "MEZZ_SYNC_TOKEN_FILE": str(token_file),
    }
    with tempfile.TemporaryFile(mode="w+t") as log:
        process = subprocess.Popen(
            [sys.executable, "-m", "app.sync", "--watch", "--interval", "0.15"],
            env=env, stdout=log, stderr=log,
        )
        try:
            yield process
        finally:
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=5)
            if sys.exc_info()[0]:
                log.seek(0)
                print(log.read())


def wait_until(predicate):
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.1)
    raise AssertionError("El proceso de sincronización no alcanzó el estado esperado.")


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
            wrong_station = CentralClient(f"http://127.0.0.1:{port}", tokens[SITE_B], SITE_A)
            with self.assertRaisesRegex(SyncError, "403"):
                wrong_station.send(event)

            with Session(central) as db:
                self.assertEqual(db.get(Lot, lot_id).site_code, SITE_A)
                self.assertEqual(db.get(Board, board_id).lot_id, lot_id)
                self.assertEqual(db.scalar(select(func.count()).select_from(SyncReceipt)), 5)
                self.assertEqual(db.scalar(select(QaRecord.created_at).where(QaRecord.stage == "release")), qa_time)
            with Session(local) as db:
                self.assertEqual(db.scalar(select(func.count()).select_from(OutboxEvent).where(
                    OutboxEvent.sent_at.is_(None)
                )), 0)

    def test_outage_restart_read_only_and_conflict(self):
        password = secrets.token_urlsafe(24)
        with (
            temporary_database(self.base_url) as local_a,
            temporary_database(self.base_url) as local_b,
            temporary_database(self.base_url) as central,
            tempfile.TemporaryDirectory() as workdir,
            central_settings(central, workdir) as (env, tokens),
        ):
            migrate(local_a, SITE_A, "Sede A")
            migrate(local_b, SITE_B, "Sede B")
            lot_id, board_id = create_board(local_a, SITE_A, "DEMO-SHARED")
            _, contender = create_board(local_b, SITE_B, "DEMO-SHARED", release=True)

            for engine, site in [(local_a, SITE_A), (local_b, SITE_B)]:
                with Session(engine) as db, db.begin():
                    register_operator(db, site, "operacion", "Operadora", "operator", password)
                    register_operator(db, site, "revision", "Revisora", "reviewer", password)
                    register_operator(db, site, "consulta", "Consulta", "viewer", password)

            station_env = {**database_env(local_a), "MEZZ_SITE_CODE": SITE_A}
            with serve("app.application:create_app", station_env) as web_port:
                operator = StationBrowser(web_port)
                reviewer = StationBrowser(web_port)
                self.assertEqual(operator.request("/qa/boards")[0], 303)
                operator.login("operacion", password)
                reviewer.login("revision", password)
                inspection = {"result": "accepted", "evidence_ref": "CERT-TEST"}
                self.assertEqual(operator.request(f"/qa/lots/{lot_id}/recepcion", inspection)[0], 303)
                visual = {"result": "accepted", "evidence_ref": "FOTO-TEST"}
                self.assertEqual(operator.request(f"/qa/boards/{board_id}/visual", visual)[0], 303)
                release_path = f"/qa/boards/{board_id}/liberacion"
                self.assertEqual(operator.request(release_path, {})[0], 403)
                self.assertEqual(reviewer.request(release_path, {"operator": "Falsificado"})[0], 303)

            central_port = available_port()
            url = f"http://127.0.0.1:{central_port}"
            client_a = CentralClient(url, tokens[SITE_A])
            with self.assertRaisesRegex(SyncError, "no está disponible"):
                transfer_events(local_a, client_a, SITE_A)

            class LostConfirmation(CentralClient):
                def send(self, event):
                    super().send(event)
                    raise SyncError("Confirmación perdida en la prueba")

            with serve("app.central:create_app", env, central_port):
                with self.assertRaisesRegex(SyncError, "Confirmación perdida"):
                    transfer_events(local_a, LostConfirmation(url, tokens[SITE_A]), SITE_A)
            with Session(central) as db, Session(local_a) as source:
                self.assertEqual(db.scalar(select(func.count()).select_from(SyncReceipt)), 1)
                self.assertEqual(source.scalar(select(func.count()).select_from(OutboxEvent).where(
                    OutboxEvent.sent_at.is_(None)
                )), 5)

            def synchronized():
                with Session(local_a) as db:
                    return db.get(RemoteSyncState, SITE_A) is not None and not db.scalar(
                        select(OutboxEvent.id).where(OutboxEvent.sent_at.is_(None)).limit(1)
                    )

            with watch(local_a, url, tokens[SITE_A], SITE_A, workdir) as worker:
                self.assertFalse(synchronized())
                with serve("app.central:create_app", env, central_port):
                    wait_until(synchronized)
                    self.assertIsNone(worker.poll())
                    client_b = CentralClient(url, tokens[SITE_B])
                    self.assertEqual(synchronize(local_b, client_b, SITE_B), (5, 1))

            with Session(central) as db:
                self.assertEqual(db.scalar(select(Board.id)), board_id)
                self.assertEqual(db.get(SerialConflict, contender).assigned_board_id, board_id)
                history = db.scalars(select(SyncReceipt).where(SyncReceipt.entity_id == contender)).all()
                self.assertEqual({row.event_type for row in history}, {"board.registered", "qa.visual", "qa.release"})
                self.assertTrue(all(row.status == "conflict" for row in history))
                self.assertEqual(db.scalar(select(func.count()).select_from(SyncReceipt)), 10)
                self.assertEqual(db.scalar(select(QaRecord.operator).where(QaRecord.stage == "release")), "revision")

            with Session(local_b) as db:
                cached = db.get(RemoteBoard, (SITE_B, "DEMO-SHARED"))
                self.assertTrue(cached.released)
                self.assertEqual(cached.owner_code, SITE_A)
                self.assertEqual(db.scalar(select(func.count()).select_from(OutboxEvent).where(
                    OutboxEvent.central_status == "conflict"
                )), 3)
            with serve("app.application:create_app", {**database_env(local_b), "MEZZ_SITE_CODE": SITE_B}) as web_port:
                viewer = StationBrowser(web_port)
                viewer.login("consulta", password)
                status, page = viewer.request("/qa/boards")
                self.assertEqual(status, 200)
                self.assertIn("Última consulta", page)
                self.assertIn("Sede A", page)
                self.assertEqual(viewer.request(f"/qa/boards/{contender}/visual", visual)[0], 403)

    def test_evidence_interruption_checksum_and_replay(self):
        password = secrets.token_urlsafe(24)
        with (
            temporary_database(self.base_url) as local,
            temporary_database(self.base_url) as central,
            tempfile.TemporaryDirectory() as workdir,
            central_settings(central, workdir) as (env, tokens),
        ):
            local_files = Path(workdir) / "station-evidence"
            central_files = Path(workdir) / "central-evidence"
            migrate(local, SITE_A, "Sede A")
            lot_id, board_id = create_board(local, SITE_A, "DEMO-ATTACH", release=True)
            with Session(local) as db, db.begin():
                register_operator(db, SITE_A, "operacion", "Operadora", "operator", password)
                attempt_id = db.scalar(select(QaRecord.id).where(QaRecord.stage == "visual"))

            payloads = {
                "recepcion.txt": b"Documento ficticio del lote.\n",
                "foto-demo.bin": b"Archivo ficticio de la placa.\n",
                "onda-demo.csv": b"tiempo,amplitud\n0,0\n1,0.2\n" * 8000,
            }
            station_env = {
                **database_env(local), "MEZZ_SITE_CODE": SITE_A, "MEZZ_EVIDENCE_DIR": str(local_files),
            }
            with serve("app.application:create_app", station_env) as web_port:
                operator = StationBrowser(web_port)
                operator.login("operacion", password)
                for (kind, identifier), (name, data) in zip(
                    [("lot", lot_id), ("board", board_id), ("qa_record", attempt_id)], payloads.items(),
                ):
                    status, reply = operator.upload(f"/qa/evidence/{kind}/{identifier}", name, data)
                    self.assertEqual(status, 303, reply)
                status, page = operator.request(f"/qa/boards/{board_id}")
                self.assertEqual(status, 200)
                self.assertIn("onda-demo.csv", page)
                self.assertIn("Pendiente de copia", page)

            with Session(local) as db:
                records = [EvidenceMetadata.from_row(row) for row in db.scalars(select(EvidenceFile))]
                stream = next(row for row in records if row.subject_type == "qa_record")
                self.assertEqual(stream.subject_id, attempt_id)
                self.assertEqual(len(records), 3)

            with serve("app.central:create_app", {**env, "MEZZ_EVIDENCE_DIR": str(central_files)}) as port:
                url = f"http://127.0.0.1:{port}"
                client = CentralClient(url, tokens[SITE_A], SITE_A)
                self.assertEqual(synchronize(local, client, SITE_A), (5, 0))
                connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                try:
                    connection.putrequest("PUT", f"/sync/v1/evidence/{stream.id}")
                    connection.putheader("Authorization", f"Bearer {tokens[SITE_A]}")
                    connection.putheader("X-Mezz-Evidence", stream.header())
                    connection.putheader("Content-Length", str(stream.size_bytes))
                    connection.endheaders()
                    connection.send(payloads[stream.filename][:32_768])
                    wait_until(lambda: any(central_files.glob(".incoming-*")))
                finally:
                    connection.close()
                wait_until(lambda: not list(central_files.iterdir()))
                with Session(central) as db:
                    self.assertIsNone(db.get(EvidenceFile, stream.id))

                source = blob_path(local_files, stream.id)
                wrong = stream.model_copy(update={"sha256": "0" * 64})
                with self.assertRaisesRegex(SyncError, "422"):
                    client.send_evidence(wrong, source)
                unauthorized = CentralClient(url, tokens[SITE_B], SITE_B)
                with self.assertRaisesRegex(SyncError, "403"):
                    unauthorized.send_evidence(stream, source)
                first_ack = client.send_evidence(stream, source)
                self.assertEqual(client.send_evidence(stream, source), first_ack)
                self.assertEqual(transfer_evidence(local, client, SITE_A, local_files), 3)
                self.assertEqual(transfer_evidence(local, client, SITE_A, local_files), 0)

            with Session(central) as db:
                self.assertEqual(db.scalar(select(func.count()).select_from(EvidenceFile)), 3)
                self.assertEqual(db.get(EvidenceFile, stream.id).subject_id, attempt_id)
            with Session(local) as db:
                self.assertTrue(all(db.get(EvidenceFile, meta.id).confirmed_at for meta in records))
            self.assertEqual(len(list(central_files.iterdir())), 3)
            for meta in records:
                original = blob_path(local_files, meta.id).read_bytes()
                copied = blob_path(central_files, meta.id).read_bytes()
                self.assertEqual(copied, original)
                self.assertEqual(hashlib.sha256(copied).hexdigest(), meta.sha256)
