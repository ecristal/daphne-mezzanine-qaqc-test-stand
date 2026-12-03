import hashlib
import io
from contextlib import nullcontext, redirect_stderr
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from scripts import bench_diagnostic as bench


class BenchDiagnosticTest(unittest.TestCase):
    def test_connected_trigger_out_blocks_generator_programming(self):
        argv = [
            "configure-generator", "--apply", "--generator-ip", "generator.example",
            "--generator-serial", "serial", "--output", "new-diagnostic",
        ]
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as exc:
            bench.parse_args(argv)
        self.assertEqual(exc.exception.code, 2)

    def test_invalid_generator_states_stop_capture(self):
        args = SimpleNamespace(action="capture", generator_ip="generator.example", generator_serial="serial")
        for unsafe in ("1", "UNKNOWN", ""):
            with self.subTest(state=unsafe):
                instrument = SimpleNamespace(ask={
                    "*IDN?": "TEKTRONIX,AFG3252,serial,firmware",
                    "OUTPut1:STATe?": unsafe,
                    "OUTPut2:STATe?": "0",
                    "OUTPut:TRIGger:MODE?": "TRIG",
                }.__getitem__)
                with (
                    patch.object(bench, "open_generator", return_value=nullcontext(instrument)),
                    patch.object(bench, "daphne_action") as daphne,
                    self.assertRaises(bench.BenchError),
                ):
                    bench.run_diagnostic(args, {})
                daphne.assert_not_called()

    def test_rechecks_outputs_when_daphne_fails(self):
        args = SimpleNamespace(action="capture", generator_ip="generator.example", generator_serial="serial")
        output_replies = iter(("0", "0", "0", "0"))

        def ask(command):
            if command in bench.OUTPUT_QUERIES:
                return next(output_replies)
            if command == "*IDN?":
                return "TEKTRONIX,AFG3252,serial,firmware"
            return "TRIG"

        report = {}
        with (
            patch.object(bench, "open_generator", return_value=nullcontext(SimpleNamespace(ask=ask))),
            patch.object(bench, "daphne_action", side_effect=bench.BenchError("capture failed")),
            self.assertRaisesRegex(bench.BenchError, "capture failed"),
        ):
            bench.run_diagnostic(args, report)
        self.assertEqual(report["outputs_after"], {"CH1": "0", "CH2": "0"})
        self.assertIsNone(next(output_replies, None))

    def test_nominal_profile_only_writes_parameters(self):
        class Instrument:
            parameters = {}

            def write(self, command):
                field, value = command.split()
                self.parameters[field] = value

            def ask(self, query):
                if query == "SYSTem:ERRor:NEXT?":
                    return '0,"No error"'
                return self.parameters[query.removesuffix("?")]

        instrument = Instrument()
        bench.configure_generator(instrument, {})
        self.assertNotIn("OUTPut1:STATe", instrument.parameters)
        self.assertNotIn("OUTPut2:STATe", instrument.parameters)
        self.assertEqual(instrument.parameters["OUTPut2:POLarity"], "INVerted")

    def test_capture_manifest_rejects_truncated_file(self):
        with tempfile.TemporaryDirectory() as output:
            data = bytes(range(64))
            raw_file = Path(output) / "channel_4.dat"
            raw_file.write_bytes(data)
            self.assertEqual(bench.capture_file(raw_file, 4, 64)["sha256"], hashlib.sha256(data).hexdigest())
            raw_file.write_bytes(data[:-2])
            with self.assertRaisesRegex(bench.BenchError, "size"):
                bench.capture_file(raw_file, 4, 64)

    def test_spybuffer_capture_verifies_software_trigger_and_samples(self):
        with tempfile.TemporaryDirectory() as output:
            path = Path(output)
            data = bytes(range(32))
            (path / "channel_4.dat").write_bytes(data)
            settings = SimpleNamespace(channels=[4], samples=16, waveforms=1, output_dir=path)
            result = {
                "ok": True,
                "trigger_source_configuration": {"readback": {"source": "software"}},
                "chunks": [{"waveform_start": 0, "data_words": 16, "waveform_count": 1, "is_final": True}],
                "files": [{"channel": 4, "sha256": hashlib.sha256(data).hexdigest()}],
            }
            bench.verify_spybuffer_capture(result, settings)
            result["chunks"][0]["data_words"] = 15
            with self.assertRaisesRegex(bench.BenchError, "sample count"):
                bench.verify_spybuffer_capture(result, settings)
            result["trigger_source_configuration"]["readback"]["source"] = "external"
            with self.assertRaisesRegex(bench.BenchError, "software trigger"):
                bench.verify_spybuffer_capture(result, settings)

    def test_hdmezz_power_test_requests_shutdown_after_failed_prepare(self):
        dm = SimpleNamespace(
            selected_location_from_values=lambda afe, slot: SimpleNamespace(afe_block=afe),
            hdmezz_requested_block_config=lambda: {},
            compare_hdmezz_block_config=lambda actual, expected: {"ok": True},
        )
        client = Mock()
        client.read_hdmezz_status.side_effect = [
            {"ok": True, "latest": {"power5V": False, "powerCE": False, "alert_5V": False, "alert_CE": False}},
            {"ok": False, "message": "alert on CE"},
            {"ok": True},
        ]
        report = {}
        with (
            patch.dict(sys.modules, {"app.services.daphne.hdmezz": dm}),
            self.assertRaisesRegex(bench.BenchError, "alert on CE"),
        ):
            bench.hdmezz_diagnostic(client, 4, report, power_test=True)
        actions = [call.kwargs["action"] for call in client.read_hdmezz_status.call_args_list]
        self.assertEqual(actions, ["read", "prepare_on", "power_off"])
        self.assertTrue(report["hdmezz_after"]["ok"])


if __name__ == "__main__":
    unittest.main()
