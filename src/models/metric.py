"""Canonical data contract for every observation the pipeline ingests."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from enum import Enum

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class Frequency(str, Enum):
    DAILY = "daily"
    WORKDAY = "workday"
    WEEKLY = "weekly"
    MONTHLY = "monthly"
    QUARTERLY = "quarterly"
    ANNUAL = "annual"


class Aggregation(str, Enum):
    AVG = "avg"
    MIN = "min"
    MAX = "max"
    FIRST = "first"
    LAST = "last"
    SUM = "sum"
    NONE = "none"


class ValidationStatus(str, Enum):
    VALID = "valid"
    MISSING = "missing"  # source returned no value for this date


class MetricRecord(BaseModel):
    """One observation of one series, with full provenance."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    provider: str = Field(min_length=1)
    series_code: str = Field(min_length=1)
    observation_date: date
    value: Decimal | None
    unit: str = Field(min_length=1)
    frequency: Frequency
    aggregation: Aggregation
    retrieved_at: datetime
    source_url: str = Field(min_length=1)
    raw_response_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    validation_status: ValidationStatus

    @field_validator("retrieved_at")
    @classmethod
    def _require_tz(cls, v: datetime) -> datetime:
        if v.tzinfo is None:
            raise ValueError("retrieved_at must be timezone-aware")
        return v

    @field_validator("value")
    @classmethod
    def _finite(cls, v: Decimal | None) -> Decimal | None:
        if v is not None and not v.is_finite():
            raise ValueError("value must be finite")
        return v

    @model_validator(mode="after")
    def _status_matches_value(self) -> "MetricRecord":
        if (self.value is None) != (self.validation_status is ValidationStatus.MISSING):
            raise ValueError("validation_status must be 'missing' iff value is None")
        return self
