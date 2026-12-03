from datetime import date
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class OperatorForm(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    csrf_token: str = Field(max_length=128)
    operator: str = Field(min_length=1, max_length=80)


class LotForm(OperatorForm):
    reference: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9][A-Za-z0-9._/-]*$")
    supplier: str = Field(min_length=1, max_length=100)
    received_on: date
    quantity: int = Field(ge=1, le=100_000)


class BoardForm(OperatorForm):
    serial: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9][A-Za-z0-9._/-]*$")
    revision: str = Field(min_length=1, max_length=32, pattern=r"^[A-Za-z0-9][A-Za-z0-9._/-]*$")
    variant: Literal["fd1-hd", "fd2-vd-fbk", "fd2-vd-hpk"]


class ReleaseForm(OperatorForm):
    notes: str = Field(default="", max_length=2000)


class InspectionForm(ReleaseForm):
    result: Literal["accepted", "observed"]
    evidence_ref: str = Field(default="", max_length=200)
