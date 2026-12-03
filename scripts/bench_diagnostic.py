#!/usr/bin/env python3
"""Commission the UNIMIB instruments and capture a diagnostic without injection."""

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import signal
import sys
from types import SimpleNamespace
import uuid


OUTPUT_QUERIES = ("OUTPut1:STATe?", "OUTPut2:STATe?")
DAPHNE_IP = "193.206.157.36"
DAPHNE_PORT = 40001
DAPHNE_ROUTE = "mezz/0"
DAPHNE_READ_ACTIONS = ("inspect-daphne", "inspect-hdmezz")
MUTATING_ACTIONS = ("configure-generator", "configure-daphne", "capture", "test-hdmezz")


class BenchError(RuntimeError):
    pass


@contextmanager
def bench_lock():
    import fcntl

    directory = Path.home() / ".local/state/daphne-mezzanine-qaqc"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (directory / "bench.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise BenchError("Another diagnostic is using the local instrument bench.") from exc
        yield


def generator_identity(instrument, serial=None):
    identity = instrument.ask("*IDN?").strip()
    fields = [field.strip() for field in identity.split(",", 3)]
    if (
        len(fields) != 4
        or fields[:2] != ["TEKTRONIX", "AFG3252"]
        or not fields[2]
        or (serial is not None and fields[2] != serial)
    ):
        raise BenchError(f"Unexpected generator identity {identity!r}")
    return identity


def generator_outputs(instrument):
    return {
        f"CH{channel}": instrument.ask(query).strip().upper()
        for channel, query in enumerate(OUTPUT_QUERIES, start=1)
    }


def require_outputs_off(states):
    if any(state not in ("0", "OFF") for state in states.values()):
        raise BenchError(f"Expected both generator outputs OFF. Read back {states!r}")


@contextmanager
def open_generator(address, *, exclusive):
    import vxi11

    instrument = vxi11.Instrument(address)
    instrument.timeout = 3000
    try:
        if exclusive:
            instrument.lock()
        yield instrument
    finally:
        instrument.close()


def configure_generator(instrument, report):
    readback = report["generator_configuration"] = {}
    for channel, polarity, short in ((1, "NORMal", "NORM"), (2, "INVerted", "INV")):
        source = f"SOURce{channel}"
        output = f"OUTPut{channel}"
        # DMEM v0.40.0 nominal differential profile. These are parameter writes.
        settings = (
            (f"{source}:BURSt:STATe", "OFF", ("0", "OFF")),
            (f"{source}:FREQuency:MODE", "CW", ("CW", "FIX", "FIXED")),
            (f"{output}:IMPedance", "50", 1e-6),
            (f"{source}:FUNCtion:SHAPe", "EDECay", ("EDEC", "EDECAY")),
            (f"{source}:FREQuency:FIXed", "15000", 0.02),
            (f"{source}:VOLTage:UNIT", "VPP", ("VPP",)),
            (f"{source}:VOLTage:LEVel:IMMediate:AMPLitude", "0.075", 1e-6),
            (f"{source}:VOLTage:LEVel:IMMediate:OFFSet", "0", 1e-6),
            (f"{source}:PHASe:ADJust", "0", 1e-3),
            (f"{output}:POLarity", polarity, (polarity.upper(), short)),
        )
        values = readback[f"CH{channel}"] = {}
        for command, expected, tolerance in settings:
            instrument.write(f"{command} {expected}")
            actual = instrument.ask(f"{command}?").strip().upper()
            values[command] = {"requested": expected, "readback": actual}
            if isinstance(tolerance, tuple):
                matches = actual in tolerance
            else:
                try:
                    matches = math.isclose(float(actual), float(expected), rel_tol=0, abs_tol=tolerance)
                except ValueError:
                    matches = False
            if not matches:
                raise BenchError(f"{command} readback {actual!r} differed from {expected!r}")
    error = instrument.ask("SYSTem:ERRor:NEXT?").strip()
    report["scpi_error"] = error
    if error.split(",", 1)[0].strip() not in ("0", "+0"):
        raise BenchError(f"The generator reported a SCPI error {error!r}")


def require_ok(result, description):
    if result.get("ok") is not True:
        raise BenchError(f"{description}: {result.get('message', 'failure')}")


def capture_file(path, channel, expected_size):
    size = path.stat().st_size
    if size != expected_size:
        raise BenchError(f"Unexpected size for {path.name}: {size} bytes, expected {expected_size}.")
    with path.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    return {"channel": channel, "filename": path.name, "size_bytes": size, "sha256": digest}


def verify_spybuffer_capture(result, settings):
    require_ok(result, "DAPHNE SpyBuffer capture")
    if result["trigger_source_configuration"]["readback"]["source"] != "software":
        raise BenchError("DAPHNE did not verify the software trigger.")

    chunks = result["chunks"]
    written = 0
    for chunk in chunks:
        count = chunk["waveform_count"]
        if (
            chunk["waveform_start"] != written
            or chunk["data_words"] != count * settings.samples * len(settings.channels)
        ):
            raise BenchError("Unexpected waveforms, channels or sample count in a SpyBuffer chunk.")
        written += count
    if not chunks or written != settings.waveforms or not chunks[-1]["is_final"]:
        raise BenchError("DAPHNE returned an incomplete capture.")

    if [row["channel"] for row in result["files"]] != settings.channels:
        raise BenchError("DAPHNE returned a different set of channels.")
    for row in result["files"]:
        channel = row["channel"]
        actual = capture_file(
            settings.output_dir / f"channel_{channel}.dat", channel, settings.waveforms * settings.samples * 2,
        )
        if row["sha256"] != actual["sha256"]:
            raise BenchError(f"SHA-256 mismatch for {actual['filename']}.")


def hdmezz_snapshot(client, location, action, samples):
    snapshot = client.read_hdmezz_status(location, action=action, sample_count=samples, sample_interval_ms=300)
    snapshot.pop("location", None)
    snapshot.pop("coverage", None)
    snapshot["afe_block"] = location.afe_block
    return snapshot


def hdmezz_diagnostic(client, afe, report, *, power_test):
    from app.services.daphne.hdmezz import (
        compare_hdmezz_block_config, hdmezz_requested_block_config, selected_location_from_values,
    )

    # DMEM requires a location object, but the monitor RPC uses only the AFE.
    location = selected_location_from_values(afe, 1)
    snapshot = report["hdmezz"] = hdmezz_snapshot(client, location, "read", 1 if power_test else 10)
    nominal = hdmezz_requested_block_config()
    comparison = report["hdmezz_nominal_comparison"] = compare_hdmezz_block_config(
        snapshot.get("block_config"), nominal,
    )
    require_ok(snapshot, "HD mezzanine telemetry and configuration readback")
    if not power_test:
        return

    require_ok(comparison, "HD mezzanine nominal limits before the power test")
    latest = snapshot["latest"]
    if any(latest.get(field) is not False for field in ("power5V", "powerCE", "alert_5V", "alert_CE")):
        raise BenchError("HD mezzanine power test requires both rails OFF and both alerts clear.")

    try:
        powered = report["hdmezz_powered"] = hdmezz_snapshot(client, location, "prepare_on", 10)
        alerts = [
            rail for rail in ("5V", "CE")
            if any(sample.get(f"alert_{rail}") for sample in powered.get("samples", []))
        ]
        if alerts:
            raise BenchError(f"HD mezzanine reported a latched alert for {', '.join(alerts)} during the power test.")
        require_ok(powered, "HD mezzanine configuration and powered telemetry")
    finally:
        shutdown = report["hdmezz_after"] = hdmezz_snapshot(client, location, "power_off", 3)
        require_ok(shutdown, "HD mezzanine power-off readback")
        comparison_after = report["hdmezz_nominal_comparison_after"] = compare_hdmezz_block_config(
            shutdown.get("block_config"), nominal,
        )
        require_ok(comparison_after, "HD mezzanine nominal limits after the power test")


def daphne_action(args, report):
    root = args.dmem_root.resolve()
    if not (root / "app/services/daphne/client.py").is_file():
        raise BenchError(f"DMEM DAPHNE client unavailable in {root}")
    sys.path.insert(0, str(root))
    from app.services.daphne import (
        DAPHNE_QC_NOMINAL_PROFILE, DaphneAcquisitionSettings, DaphneEndpoint, DaphneFeProfile,
        DaphneZmqClient, acquire_waveform_dataset_v2,
        selected_location_from_values,
    )
    from app.services.daphne.trigger_source import configure_trigger_source_v2, read_trigger_source_v2

    endpoint = DaphneEndpoint(
        ip_address=DAPHNE_IP, port=DAPHNE_PORT, route=DAPHNE_ROUTE,
        timeout_ms=5000 if args.action in DAPHNE_READ_ACTIONS else 30000,
        identity=f"mezz-{uuid.uuid4().hex[:16]}",
    )
    client = DaphneZmqClient(endpoint)
    report["daphne_register"] = client.read_test_register()
    require_ok(report["daphne_register"], "DAPHNE test register")

    previous_trigger = report["trigger_before"] = read_trigger_source_v2(client.rpc)
    report["daphne_backend"] = "spybuffer"
    if args.action in ("inspect-hdmezz", "test-hdmezz"):
        hdmezz_diagnostic(client, args.afe, report, power_test=args.action == "test-hdmezz")
        return
    if args.action == "configure-daphne":
        report["daphne_frontend_before"] = client.read_frontend_state()
        require_ok(report["daphne_frontend_before"], "DAPHNE front-end readback before configuration")
        profile = DaphneFeProfile.from_orm(SimpleNamespace(**DAPHNE_QC_NOMINAL_PROFILE))
        report["daphne_configuration"] = client.configure_frontend(profile)
        require_ok(report["daphne_configuration"], "DAPHNE front-end configuration")
        report["daphne_frontend"] = client.read_frontend_state(profile)
        require_ok(report["daphne_frontend"], "DAPHNE front-end readback")
        require_ok(report["daphne_frontend"]["comparison"], "DAPHNE nominal profile comparison")
        return

    report["daphne_frontend"] = client.read_frontend_state()
    require_ok(report["daphne_frontend"], "DAPHNE front-end readback")
    if args.action == "inspect-daphne":
        return
    settings = DaphneAcquisitionSettings(
        location=selected_location_from_values(args.afe, args.slot),
        output_dir=args.output, waveforms=args.waveforms, samples=args.samples,
        chunk_size=min(5, args.waveforms), active_channels=tuple(args.channels) if args.channels else None,
        trigger_source="software",
    )
    report["sample_format"] = {"dtype": "uint16", "byte_order": sys.byteorder, "unit": "ADC count"}
    try:
        capture = report["capture"] = acquire_waveform_dataset_v2(endpoint=endpoint, settings=settings)
        verify_spybuffer_capture(capture, settings)
    finally:
        if previous_trigger["source"] != "software":
            report["trigger_restored"] = configure_trigger_source_v2(client.rpc, previous_trigger["source"])


def run_diagnostic(args, report):
    if args.action in DAPHNE_READ_ACTIONS:
        daphne_action(args, report)
        return
    exclusive = args.action in MUTATING_ACTIONS
    with open_generator(args.generator_ip, exclusive=exclusive) as instrument:
        report["generator_identity"] = generator_identity(instrument, args.generator_serial)
        report["outputs_before"] = generator_outputs(instrument)
        report["trigger_out_mode"] = instrument.ask("OUTPut:TRIGger:MODE?").strip()
        if not exclusive:
            return
        require_outputs_off(report["outputs_before"])
        try:
            if args.action == "configure-generator":
                configure_generator(instrument, report)
            else:
                daphne_action(args, report)
        finally:
            report["outputs_after"] = generator_outputs(instrument)
            require_outputs_off(report["outputs_after"])


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=(*DAPHNE_READ_ACTIONS, "inspect-generator", *MUTATING_ACTIONS))
    parser.add_argument("--generator-ip")
    parser.add_argument("--generator-serial")
    parser.add_argument("--dmem-root", type=Path)
    parser.add_argument("--apply", action="store_true", help="Authorize hardware configuration or capture")
    parser.add_argument(
        "--trigger-out-disconnected", action="store_true",
        help="Confirm the physical Trigger Out cable is disconnected",
    )
    parser.add_argument("--output", type=Path, help="New directory for the diagnostic report and raw data")
    parser.add_argument("--afe", type=int, choices=range(5))
    parser.add_argument("--slot", type=int, choices=(1, 2))
    parser.add_argument("--channels", type=int, nargs="+", metavar="CH")
    parser.add_argument("--waveforms", type=int, choices=range(1, 1001), metavar="1..1000", default=8)
    parser.add_argument("--samples", type=int, choices=range(16, 2049), metavar="16..2048", default=1024)
    args = parser.parse_args(argv)
    if args.action in MUTATING_ACTIONS and not all((args.apply, args.generator_serial, args.output)):
        parser.error("Hardware operations require --apply, --generator-serial and --output.")
    if args.action == "configure-generator" and not args.trigger_out_disconnected:
        parser.error("Generator configuration requires --trigger-out-disconnected.")
    if args.action not in DAPHNE_READ_ACTIONS and not args.generator_ip:
        parser.error("--generator-ip is required for generator access.")
    if args.action not in ("inspect-generator", "configure-generator") and not args.dmem_root:
        parser.error("--dmem-root is required for DAPHNE access.")
    if args.action in ("inspect-hdmezz", "test-hdmezz") and args.afe is None:
        parser.error("HD mezzanine operations require --afe.")
    if args.action == "capture":
        if args.afe is None or args.slot is None:
            parser.error("Capture requires --afe and --slot.")
        first = args.afe * 8 + (4 if args.slot == 1 else 0)
        if args.channels and (
            len(args.channels) != len(set(args.channels))
            or any(channel not in range(first, first + 4) for channel in args.channels)
        ):
            parser.error("Select distinct channels within the requested AFE/slot.")
    return args


def main(argv=None):
    args = parse_args(argv)
    if args.output:
        args.output = args.output.resolve()
        try:
            args.output.mkdir(mode=0o700, parents=True)
        except OSError as exc:
            print(f"Cannot create a new diagnostic directory: {exc}", file=sys.stderr)
            return 1
    report = {
        "kind": "commissioning_diagnostic",
        "action": args.action,
        "host": os.uname().nodename,
        "started_at": datetime.now(timezone.utc).isoformat(),
        "generator_ip": args.generator_ip,
        "trigger_out_disconnected_attested": args.trigger_out_disconnected,
    }
    if args.action == "test-hdmezz":
        def interrupt(signum, _frame):
            raise InterruptedError(f"HD mezzanine test interrupted by {signal.Signals(signum).name}.")

        for signum in (signal.SIGTERM, signal.SIGHUP):
            signal.signal(signum, interrupt)
    try:
        with bench_lock():
            run_diagnostic(args, report)
        report["ok"] = True
    except Exception as exc:
        report["ok"] = False
        report["error"] = str(exc)
    report["finished_at"] = datetime.now(timezone.utc).isoformat()
    content = json.dumps(report, indent=2, sort_keys=True) + "\n"
    if args.output:
        pending = args.output / "diagnostic.json.tmp"
        pending.write_text(content, encoding="utf-8")
        pending.replace(args.output / "diagnostic.json")
    print(content, end="")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
