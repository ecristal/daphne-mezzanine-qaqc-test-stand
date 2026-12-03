"""QC acceptance tests across the station forms, durable queue and central."""

import csv
import hashlib
import json
import math
from pathlib import Path
import secrets
import tempfile
import unittest
from statistics import fmean

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import qc
from app.auth import register_operator
from app.database import create_database_engine
from app.evidence import blob_path
from app.migrate import migrate
from app.models import Board, EvidenceFile, OutboxEvent, QaRecord, QcAttempt, QcRun, RemoteBoard, SyncReceipt
from app.sync import CentralClient, SyncError, synchronize, transfer_events, transfer_evidence
from test_sync_pilot import (
    SITE_A, SITE_B, StationBrowser, available_port, central_settings, create_board,
    database_env, serve, temporary_database,
)


def register_accounts(engine, password):
    with Session(engine) as db, db.begin():
        register_operator(db, SITE_A, "operacion", "Operadora", "operator", password)
        register_operator(db, SITE_A, "revision", "Revisora", "reviewer", password)


def run_form(board_ids, scenarios=None):
    return {
        "daphne": "DAPHNE-DEMO",
        "boards": [*(str(board) for board in board_ids), *([""] * (5 - len(board_ids)))],
        "scenarios": scenarios or ["normal"] * 5,
    }


def warm_form(*, hpk=False):
    return {
        "voltage_5v": ["", "", "", "", "5.02" if hpk else ""],
        "voltage_2v": ["", "", "", "", "3.29" if hpk else ""],
    }


def last_run(engine, board_id):
    with Session(engine) as db:
        return db.scalar(select(QcAttempt.run_id).where(
            QcAttempt.board_id == board_id,
        ).order_by(QcAttempt.attempt_no.desc()).limit(1))


def attempts_for(engine, run_id):
    with Session(engine) as db:
        return db.scalars(select(QcAttempt).where(QcAttempt.run_id == run_id).order_by(QcAttempt.afe)).all()


def raw_counts(root, metadata):
    counts = {}
    with blob_path(root, metadata.id).open() as raw:
        header = raw.readline()
        assert header.startswith("serial,afe,channel,daphne_channel,frequency_hz,sample_rate_hz,trace,")
        for line in raw:
            serial, afe, channel, daphne_channel, freq, _, _, _ = line.split(",", maxsplit=7)
            assert int(afe) * 8 + int(channel) == int(daphne_channel)
            key = serial, int(daphne_channel), int(freq)
            counts[key] = counts.get(key, 0) + 1
    return counts


def first_point(root, metadata):
    with blob_path(root, metadata.id).open(newline="") as raw:
        rows = csv.reader(raw)
        next(rows)
        return [list(map(float, next(rows)[7:])) for _ in range(1000)]


class QcPilotTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        probe = create_database_engine()
        cls.base_url = probe.url
        probe.dispose()

    def submit(self, browser, path, form, expected=303):
        status, page = browser.request(path, form)
        self.assertEqual(status, expected, page)

    def test_five_boards_offline_and_sync(self):
        password = secrets.token_urlsafe(24)
        variants = ("fd1-hd", "fd2-vd-fbk", "fd1-hd", "fd2-vd-fbk", "fd2-vd-hpk")
        with (
            temporary_database(self.base_url) as local,
            temporary_database(self.base_url) as central,
            temporary_database(self.base_url) as other,
            tempfile.TemporaryDirectory() as workdir,
            central_settings(central, workdir) as (central_env, tokens),
        ):
            migrate(local, SITE_A, "Sede A")
            migrate(other, SITE_B, "Sede B")
            register_accounts(local, password)
            boards = [create_board(local, SITE_A, f"DEMO-QC-{index}", release=True, variant=variant)[1]
                      for index, variant in enumerate(variants)]
            _, unreleased = create_board(local, SITE_A, "DEMO-SIN-QA")
            local_files = Path(workdir) / "station"
            central_files = Path(workdir) / "central"
            central_env["MEZZ_EVIDENCE_DIR"] = str(central_files)
            port = available_port()
            client = CentralClient(f"http://127.0.0.1:{port}", tokens[SITE_A], SITE_A)
            with serve("app.central:create_app", central_env, port):
                self.assertEqual(transfer_events(local, client, SITE_A), 27)

            station_env = {
                **database_env(local), "MEZZ_SITE_CODE": SITE_A, "MEZZ_EVIDENCE_DIR": str(local_files),
            }
            with serve("app.application:create_app", station_env) as web_port:
                operator, reviewer = StationBrowser(web_port), StationBrowser(web_port)
                operator.login("operacion", password)
                reviewer.login("revision", password)
                status, page = operator.request("/qc")
                self.assertEqual(status, 200, page)
                self.assertIn("QC simulado", page)
                self.submit(operator, "/qc/runs", run_form([unreleased]), 409)
                self.submit(operator, "/qc/runs", run_form([boards[0], boards[0]]), 422)
                self.submit(operator, "/qc/runs", run_form(boards))
                run_id = last_run(local, boards[0])
                path = f"/qc/runs/{run_id}"
                self.submit(operator, f"{path}/barrido", {}, 409)
                self.submit(operator, f"{path}/caliente", warm_form(), 422)
                self.assertTrue(all(attempt.warm is None for attempt in attempts_for(local, run_id)))
                self.submit(operator, f"{path}/caliente", warm_form(hpk=True))
                self.submit(operator, f"{path}/barrido", {})
                self.submit(operator, f"{path}/barrido", {}, 409)
                for attempt in attempts_for(local, run_id):
                    self.assertEqual(attempt.warm["outcome"], "pass")
                    self.assertEqual(attempt.sweep["outcome"], "pass")
                    self.assertEqual(len(attempt.sweep["response"]), 24)
                    detail = f"/qc/attempts/{attempt.id}"
                    status, page = reviewer.request(detail)
                    self.assertEqual(status, 200, page)
                    self.assertIn("Amplitud pico", page)
                    if attempt.afe == 4:
                        self.assertIn("No aplica", page)
                        self.assertEqual([row["voltage_v"] for row in attempt.warm["power"]], [5.02, 3.29])
                        self.assertTrue(all(row["current_ma"] is None for row in attempt.warm["power"]))
                    else:
                        self.assertTrue(all(row["readings"] == 50 for row in attempt.warm["power"]))
                    self.submit(operator, detail + "/revision", {}, 403)
                    self.submit(reviewer, detail + "/revision", {"notes": "Curvas verificadas"})
                    self.submit(reviewer, detail + "/revision", {}, 409)

            with Session(local) as db:
                files = db.scalars(select(EvidenceFile)).all()
                self.assertEqual(len(files), 15)
                self.assertEqual(len({file.id for file in files}), 15)
                expected_board_ids = {row.board_id for row in db.scalars(select(QcAttempt))}
                self.assertEqual(expected_board_ids, set(boards))
                mapped = {}
                for file in files:
                    if file.filename.endswith("ondas.csv"):
                        for key, quantity in raw_counts(local_files, file).items():
                            self.assertNotIn(key, mapped)
                            mapped[key] = quantity
                self.assertEqual(len(mapped), 160)
                for afe in range(5):
                    serial = f"DEMO-QC-{afe}"
                    for channel in range(afe * 8, afe * 8 + 8):
                        self.assertTrue(all(mapped[(serial, channel, hz)] == 1000 for hz in (0, 250, 500, 1000)))
                first = db.scalar(select(QcAttempt).where(QcAttempt.afe == 0))
                raw = {row.filename: row for row in files if row.subject_id == first.id}
                noise = first_point(local_files, raw["qc-warm-ondas.csv"])
                rms = fmean(math.sqrt(fmean(sample * sample for sample in trace)) for trace in noise)
                self.assertAlmostEqual(first.warm["rms"][0]["value_mv"], rms, places=6)
                waves = first_point(local_files, raw["qc-sweep-ondas.csv"])
                average = [fmean(samples) for samples in zip(*waves)]
                self.assertAlmostEqual(first.sweep["response"][0]["value_mv"], (max(average) - min(average)) / 2, delta=1e-6)
                pending = db.scalar(select(func.count()).select_from(OutboxEvent).where(OutboxEvent.sent_at.is_(None)))
                self.assertEqual(pending, 20)
            with self.assertRaises(SyncError):
                transfer_events(local, client, SITE_A)

            class LostConfirmation(CentralClient):
                def send(self, event):
                    super().send(event)
                    raise SyncError("Confirmación perdida en la prueba")

            with serve("app.central:create_app", central_env, port):
                with self.assertRaisesRegex(SyncError, "Confirmación perdida"):
                    transfer_events(local, LostConfirmation(client.url, tokens[SITE_A], SITE_A), SITE_A)
                self.assertEqual(transfer_events(local, client, SITE_A), 20)
                self.assertEqual(transfer_events(local, client, SITE_A), 0)
                self.assertEqual(transfer_evidence(local, client, SITE_A, local_files), 15)
                other_client = CentralClient(client.url, tokens[SITE_B], SITE_B)
                self.assertEqual(synchronize(other, other_client, SITE_B), (0, 6))
                legacy = json.loads(other_client.request("GET", "/sync/v1/boards"))
                self.assertTrue(all("qc_status" not in row for row in legacy["boards"]))
            with Session(local) as db, Session(central) as dest, Session(other) as mirror:
                self.assertEqual(dest.scalar(select(func.count()).select_from(QcRun)), 1)
                self.assertEqual(dest.scalar(select(func.count()).select_from(SyncReceipt)), 47)
                self.assertEqual(dest.scalar(select(func.count()).select_from(EvidenceFile)), 15)
                self.assertTrue(all(qc.state(row) == "accepted" for row in dest.scalars(select(QcAttempt))))
                for file in db.scalars(select(EvidenceFile)):
                    self.assertTrue(file.confirmed_at)
                    original = blob_path(local_files, file.id).read_bytes()
                    copied = blob_path(central_files, file.id).read_bytes()
                    self.assertEqual(original, copied)
                    self.assertEqual(hashlib.sha256(copied).hexdigest(), file.sha256)
                self.assertEqual(mirror.get(RemoteBoard, (SITE_B, "DEMO-QC-4")).qc_status, "accepted")

    def test_ncr_repeat_rework_and_follow_up(self):
        password = secrets.token_urlsafe(24)
        with (
            temporary_database(self.base_url) as local,
            temporary_database(self.base_url) as central,
            tempfile.TemporaryDirectory() as workdir,
            central_settings(central, workdir) as (central_env, tokens),
        ):
            migrate(local, SITE_A, "Sede A")
            register_accounts(local, password)
            lot_id, board_id = create_board(local, SITE_A, "DEMO-RETRABAJO", release=True)
            local_files = Path(workdir) / "station"
            with serve("app.application:create_app", {
                **database_env(local), "MEZZ_SITE_CODE": SITE_A, "MEZZ_EVIDENCE_DIR": str(local_files),
            }) as web_port:
                reviewer = StationBrowser(web_port)
                reviewer.login("revision", password)
                warm_fail = ["warm_fail", "normal", "normal", "normal", "normal"]
                self.submit(reviewer, "/qc/runs", run_form([board_id], warm_fail))
                run_id = last_run(local, board_id)
                self.submit(reviewer, f"/qc/runs/{run_id}/caliente", warm_form())
                first = attempts_for(local, run_id)[0]
                first_detail = f"/qc/attempts/{first.id}"
                self.submit(reviewer, f"/qc/runs/{run_id}/barrido", {}, 409)
                self.submit(reviewer, first_detail + "/revision", {}, 409)
                self.submit(reviewer, "/qc/runs", run_form([board_id]), 409)
                self.submit(reviewer, first_detail + "/ncr", {"action": "repeat", "notes": "Repetir tras revisar ruido"})
                self.submit(reviewer, first_detail + "/ncr", {"action": "reject", "notes": "Duplicado"}, 409)

                sweep_invalid = ["sweep_invalid", "normal", "normal", "normal", "normal"]
                self.submit(reviewer, "/qc/runs", run_form([board_id], sweep_invalid))
                run_id = last_run(local, board_id)
                self.submit(reviewer, f"/qc/runs/{run_id}/caliente", warm_form())
                self.submit(reviewer, f"/qc/runs/{run_id}/barrido", {})
                second = attempts_for(local, run_id)[0]
                self.submit(reviewer, f"/qc/attempts/{second.id}/ncr", {"action": "rework", "notes": "Repetir QA/QC"})
                self.submit(reviewer, "/qc/runs", run_form([board_id]), 409)

                inspection = {"result": "accepted", "evidence_ref": "RETRABAJO-2"}
                self.submit(reviewer, f"/qa/boards/{board_id}/visual", inspection, 409)
                self.submit(reviewer, f"/qa/lots/{lot_id}/recepcion", inspection)
                self.submit(reviewer, f"/qa/boards/{board_id}/visual", inspection)
                self.submit(reviewer, f"/qa/boards/{board_id}/liberacion", {})
                self.submit(reviewer, "/qc/runs", run_form([board_id]))
                run_id = last_run(local, board_id)
                third = attempts_for(local, run_id)[0]
                self.submit(reviewer, f"/qc/runs/{run_id}/caliente", warm_form())
                self.submit(reviewer, f"/qc/runs/{run_id}/barrido", {})
                self.submit(reviewer, f"/qc/attempts/{third.id}/revision", {})
                self.assertEqual([first.attempt_no, second.attempt_no, third.attempt_no], [1, 2, 3])
                self.assertEqual(first.warm["outcome"], "fail")
                self.assertEqual(second.sweep["outcome"], "invalid")

            with serve("app.central:create_app", {**central_env, "MEZZ_EVIDENCE_DIR": str(Path(workdir) / "central")}) as port:
                client = CentralClient(f"http://127.0.0.1:{port}", tokens[SITE_A], SITE_A)
                self.assertEqual(transfer_events(local, client, SITE_A), 19)
                self.assertEqual(transfer_evidence(local, client, SITE_A, local_files), 7)
            with Session(central) as db:
                self.assertEqual(qc.state(db.get(QcAttempt, first.id)), "repeat")
                self.assertEqual(qc.state(db.get(QcAttempt, second.id)), "rework")
                self.assertEqual(qc.state(db.get(QcAttempt, third.id)), "accepted")
                self.assertEqual(db.get(QaRecord, db.get(QcAttempt, third.id).qa_release_id).cycle, 2)
