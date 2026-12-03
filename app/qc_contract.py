"""Versioned QC profile and the event payloads shared by a station and its central."""

from typing import Annotated, Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator


Scenario = Literal["normal", "warm_fail", "warm_invalid", "sweep_fail", "sweep_invalid"]
QcState = Literal[
    "warm_pending", "sweep_pending", "review_pending", "ncr_open",
    "repeat", "rework", "reject", "accepted",
]
Afe = Annotated[int, Field(ge=0, lt=5)]
Channel = Annotated[int, Field(ge=0, lt=8)]
Operator = Annotated[str, Field(min_length=1, max_length=80)]
Reading = Annotated[float, Field(ge=0, allow_inf_nan=False)]
Outcome = Literal["pass", "fail", "invalid"]


class QcMessage(BaseModel):
    model_config = ConfigDict(extra="forbid")


class PilotProfile(QcMessage):
    version: Literal["qc-sim-v1"] = "qc-sim-v1"
    mode: Literal["emulated"] = "emulated"
    current_readings: Literal[50] = 50
    traces_per_point: Literal[1000] = 1000
    samples_per_trace: Literal[32] = 32
    sample_rate_hz: Literal[8000] = 8000
    frequencies_hz: tuple[Literal[250], Literal[500], Literal[1000]] = (250, 500, 1000)
    injection_peak_mv: Literal[10.0] = 10.0
    voltage_tolerance_v: Literal[0.15] = 0.15
    current_limit_ma: Literal[100.0] = 100.0
    rms_limit_mv: Literal[2.0] = 2.0
    response_range_mv: tuple[Literal[7.0], Literal[12.0]] = (7.0, 12.0)


PROFILE = PilotProfile()
RAILS = {"5V": 5.0, "RIEL2": 3.3}


class RailReading(QcMessage):
    rail: Literal["5V", "RIEL2"]
    voltage_v: Reading
    current_ma: Reading | None
    readings: Literal[1, 50]


class ChannelValue(QcMessage):
    channel: Channel
    value_mv: Reading


class FrequencyValue(ChannelValue):
    frequency_hz: Literal[250, 500, 1000]


class Result(QcMessage):
    outcome: Outcome
    reason: str = Field(default="", max_length=500)

    @model_validator(mode="after")
    def require_reason(self):
        if self.outcome != "pass" and not self.reason.strip():
            raise ValueError("El resultado requiere un motivo")
        return self


class WarmResult(Result):
    power: list[RailReading] = Field(max_length=2)
    rms: list[ChannelValue] = Field(max_length=8)


class SweepResult(Result):
    response: list[FrequencyValue] = Field(max_length=24)


class QcStarted(QcMessage):
    lot_id: UUID
    attempt_id: UUID
    run_id: UUID
    qa_release_id: UUID
    attempt_no: int = Field(ge=1)
    afe: Afe
    daphne: str = Field(min_length=1, max_length=64)
    generator: Literal["WaveGen emulado"] = "WaveGen emulado"
    profile: PilotProfile
    scenario: Scenario
    operator: Operator


class AttemptAction(QcMessage):
    lot_id: UUID
    attempt_id: UUID
    operator: Operator


class QcWarm(AttemptAction):
    result: WarmResult


class QcSweep(AttemptAction):
    result: SweepResult


class QcResolution(AttemptAction):
    action: Literal["repeat", "rework", "reject"]
    notes: str = Field(min_length=1, max_length=2000)


class QcReviewed(AttemptAction):
    notes: str = Field(default="", max_length=2000)


class RecordedWarm(WarmResult):
    operator: Operator
    at: AwareDatetime


class RecordedSweep(SweepResult):
    operator: Operator
    at: AwareDatetime
