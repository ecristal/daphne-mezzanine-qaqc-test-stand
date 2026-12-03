"""Versioned messages shared by the station and the central service."""

from datetime import date
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from .qc_contract import QcResolution, QcReviewed, QcStarted, QcState, QcSweep, QcWarm


SiteCode = Annotated[str, Field(pattern=r"^[A-Z0-9][A-Z0-9-]{0,31}$")]
Secret = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{32,128}$")]
Operator = Annotated[str, Field(min_length=1, max_length=80)]
Reference = Annotated[str, Field(pattern=r"^[A-Z0-9][A-Z0-9._/-]{0,63}$")]


class Message(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SiteCredential(Message):
    name: str = Field(min_length=1, max_length=100)
    token: Secret = Field(repr=False)


class LotRegistered(Message):
    reference: Reference
    supplier: str = Field(min_length=1, max_length=100)
    received_on: date
    quantity: int = Field(ge=1, le=100_000)
    operator: Operator


class BoardRegistered(Message):
    lot_id: UUID
    serial: Reference
    revision: str = Field(pattern=r"^[A-Z0-9][A-Z0-9._/-]{0,31}$")
    variant: Literal["fd1-hd", "fd2-vd-fbk", "fd2-vd-hpk"]
    operator: Operator


class QaRecorded(Message):
    record_id: UUID
    lot_id: UUID
    result: Literal["accepted", "observed"]
    operator: Operator
    evidence_ref: str | None = Field(max_length=200)
    notes: str = Field(max_length=2000)
    cycle: int = Field(default=1, ge=1)


EVENTS = {
    "lot.registered": ("lot", LotRegistered),
    "board.registered": ("board", BoardRegistered),
    "qa.reception": ("lot", QaRecorded),
    "qa.visual": ("board", QaRecorded),
    "qa.release": ("board", QaRecorded),
    "qc.started": ("board", QcStarted),
    "qc.warm": ("board", QcWarm),
    "qc.sweep": ("board", QcSweep),
    "qc.ncr": ("board", QcResolution),
    "qc.review": ("board", QcReviewed),
}


class SyncEvent(Message):
    protocol: Literal[1] = 1
    id: UUID
    entity_type: Literal["lot", "board"]
    entity_id: UUID
    sequence_no: int = Field(ge=1, le=2_147_483_647)
    event_type: Literal[
        "lot.registered", "board.registered", "qa.reception", "qa.visual", "qa.release",
        "qc.started", "qc.warm", "qc.sweep", "qc.ncr", "qc.review",
    ]
    recorded_at: AwareDatetime
    payload: dict

    @model_validator(mode="after")
    def validate_subject(self):
        entity_type, payload_type = EVENTS[self.event_type]
        if self.entity_type != entity_type or (self.sequence_no == 1) != self.event_type.endswith(".registered"):
            raise ValueError("Tipo de entidad o secuencia incompatible con el evento")

        payload = payload_type.model_validate(self.payload)
        if isinstance(payload, QaRecorded):
            if self.event_type == "qa.release":
                if payload.result != "accepted":
                    raise ValueError("La liberación requiere resultado aprobado")
            elif payload.result == "accepted" and not (payload.evidence_ref or "").strip():
                raise ValueError("Falta la referencia de evidencia de la aprobación")
            if payload.result == "observed" and not payload.notes.strip():
                raise ValueError("Faltan las notas de la observación")
            if self.entity_type == "lot" and (payload.lot_id != self.entity_id or payload.cycle != 1):
                raise ValueError("El lote del evento y el de la inspección deben coincidir")
        self.payload = payload.model_dump(mode="json")
        # Preserve the shape and the receipt of events already sent by v0.5.
        if isinstance(payload, QaRecorded) and payload.cycle == 1:
            self.payload.pop("cycle")
        return self


class Acknowledgment(Message):
    id: UUID
    received_at: AwareDatetime
    status: Literal["stored", "conflict"] = "stored"


class BoardSummary(Message):
    serial: Reference
    owner_code: SiteCode
    owner_name: str = Field(min_length=1, max_length=100)
    variant: Literal["fd1-hd", "fd2-vd-fbk", "fd2-vd-hpk"]
    revision: str = Field(min_length=1, max_length=32)
    reception: Literal["pending", "accepted", "observed"]
    visual: Literal["pending", "accepted", "observed"]
    released: bool
    qc_status: QcState | None = None


class BoardSnapshot(Message):
    snapshot_at: AwareDatetime
    boards: list[BoardSummary]
