"""Deterministic signals for the QC pilot. All values and limits are fictional."""

import csv
import hashlib
import io
import math
from statistics import fmean

from .qc_contract import ChannelValue, FrequencyValue, RAILS, RailReading, SweepResult, WarmResult


def _offset(serial):
    return int.from_bytes(hashlib.sha256(serial.encode()).digest()[:2]) % 5


def _power(attempt, profile, manual):
    rows = []
    measured = []
    is_hpk = attempt.board.variant == "fd2-vd-hpk"
    for index, (rail, nominal) in enumerate(RAILS.items()):
        if is_hpk:
            samples = [(manual[index], None)]
        else:
            samples = [
                (round(nominal + (reading % 5 - 2) * 0.002, 6),
                 round(18 + index * 6 + _offset(attempt.board.serial) + (reading % 5 - 2) * 0.05, 6))
                for reading in range(profile.current_readings)
            ]
        measured.append(RailReading(
            rail=rail, voltage_v=round(fmean(v for v, _ in samples), 6),
            current_ma=None if is_hpk else round(fmean(current for _, current in samples), 6),
            readings=len(samples),
        ))
        rows.extend(
            (attempt.board.serial, attempt.afe, rail, reading, voltage, current,
             "punto de prueba (simulado)" if is_hpk else "monitor emulado")
            for reading, (voltage, current) in enumerate(samples, 1)
        )
    output = io.StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(("serial", "afe", "rail", "reading", "voltage_v", "current_ma", "method"))
    writer.writerows(rows)
    return measured, output.getvalue().encode()


def _trace_header(profile, write):
    fields = ("serial", "afe", "channel", "daphne_channel", "frequency_hz", "sample_rate_hz", "trace")
    write((",".join((*fields, *(f"s{index}_mv" for index in range(profile.samples_per_trace)))) + "\n").encode())


def _export_traces(attempt, profile, channel, frequency, templates, write):
    """Write all waveform rows and count the captures of each emulated template."""
    formatted = [",".join(f"{sample:.6f}" for sample in sequence) for sequence in templates]
    daphne_channel = 8 * attempt.afe + channel
    prefix = f"{attempt.board.serial},{attempt.afe},{channel},{daphne_channel},{frequency},{profile.sample_rate_hz},"
    counts = [0] * len(templates)
    rows = []
    for index in range(profile.traces_per_point):
        template_index = index % len(templates)
        rows.append(f"{prefix}{index + 1},{formatted[template_index]}\n")
        counts[template_index] += 1
    write("".join(rows).encode())
    return counts


def _warm_noise(attempt, profile, write):
    _trace_header(profile, write)
    metrics = []
    for channel in range(8):
        level = 0.62 + 0.014 * (8 * attempt.afe + channel) + 0.015 * _offset(attempt.board.serial)
        if attempt.scenario == "warm_fail" and channel == 0:
            level += profile.rms_limit_mv
        templates = [
            tuple(round(amplitude * (1 if (sample + phase) % 4 < 2 else -1), 6)
                  for sample in range(profile.samples_per_trace))
            for phase, amplitude in enumerate((level * 0.96, level * 1.04))
        ]
        counts = _export_traces(attempt, profile, channel, 0, templates, write)
        rms = [math.sqrt(fmean(sample * sample for sample in trace)) for trace in templates]
        mean_rms = sum(value * count for value, count in zip(rms, counts)) / sum(counts)
        metrics.append(ChannelValue(channel=channel, value_mv=round(mean_rms, 6)))
    return metrics


def warm_failures(profile, power, rms):
    reasons = [
        f"Tensión fuera del perfil ficticio en {rail.rail}."
        for rail in power if abs(rail.voltage_v - RAILS[rail.rail]) > profile.voltage_tolerance_v
    ]
    reasons.extend(
        f"Consumo fuera del perfil ficticio en {rail.rail}."
        for rail in power if rail.current_ma is not None and rail.current_ma > profile.current_limit_ma
    )
    high_noise = [str(point.channel) for point in rms if point.value_mv > profile.rms_limit_mv]
    if high_noise:
        reasons.append(f"Ruido RMS fuera del perfil ficticio en canales {', '.join(high_noise)}.")
    return reasons


def warm_test(attempt, profile, manual, write):
    if attempt.scenario == "warm_invalid":
        return WarmResult(outcome="invalid", reason="Captura emulada incompleta durante el encendido.",
                          power=[], rms=[]), None
    power, telemetry = _power(attempt, profile, manual)
    rms = _warm_noise(attempt, profile, write)
    reasons = warm_failures(profile, power, rms)
    return WarmResult(outcome="fail" if reasons else "pass", reason=" ".join(reasons), power=power, rms=rms), telemetry


def _sweep_response(attempt, profile, write):
    _trace_header(profile, write)
    results = []
    for frequency in profile.frequencies_hz:
        angles = [math.tau * frequency * sample / profile.sample_rate_hz for sample in range(profile.samples_per_trace)]
        sine = [math.sin(angle) for angle in angles]
        cosine = [math.cos(angle) for angle in angles]
        for channel in range(8):
            gain = 0.99 - 0.04 * (frequency / max(profile.frequencies_hz))
            peak = profile.injection_peak_mv * gain - (channel + attempt.afe + _offset(attempt.board.serial)) * 0.02
            if attempt.scenario == "sweep_fail" and channel == 0 and frequency == profile.frequencies_hz[0]:
                peak *= 0.45
            templates = [
                tuple(round(amplitude * base + jitter * quadrature, 6) for base, quadrature in zip(sine, cosine))
                for amplitude, jitter in ((peak * 0.97, 0.14), (peak * 1.03, -0.14))
            ]
            counts = _export_traces(attempt, profile, channel, frequency, templates, write)
            average = [sum(sample * count for sample, count in zip(vector, counts)) / sum(counts)
                       for vector in zip(*templates)]
            in_phase = sum(sample * base for sample, base in zip(average, sine))
            quadrature = sum(sample * base for sample, base in zip(average, cosine))
            amplitude = 2 * math.hypot(in_phase, quadrature) / len(average)
            results.append(FrequencyValue(channel=channel, frequency_hz=frequency, value_mv=round(amplitude, 6)))
    return results


def sweep_failures(profile, points):
    low, high = profile.response_range_mv
    return [point for point in points if not low <= point.value_mv <= high]


def sweep_test(attempt, profile, write):
    if attempt.scenario == "sweep_invalid":
        return SweepResult(outcome="invalid", reason="Disparo emulado ausente durante el barrido.", response=[])
    points = _sweep_response(attempt, profile, write)
    failures = sweep_failures(profile, points)
    reason = (
        f"Respuesta fuera del perfil ficticio en {len(failures)} punto(s)."
        if failures else ""
    )
    return SweepResult(outcome="fail" if failures else "pass", reason=reason, response=points)
