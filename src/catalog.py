"""Typed loader for config/series_catalog.yaml."""

from __future__ import annotations

from enum import Enum
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field

from src.models.metric import Aggregation, Frequency

DEFAULT_CATALOG_PATH = Path(__file__).resolve().parent.parent / "config" / "series_catalog.yaml"


class MissingValuePolicy(str, Enum):
    SKIP = "skip"
    KEEP_MISSING = "keep_missing"
    FAIL = "fail"


class SeriesConfig(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    key: str
    provider: str
    series_code: str
    name: str
    unit: str
    frequency: Frequency
    aggregation: Aggregation
    missing_value_policy: MissingValuePolicy
    enabled: bool = True


class SeriesCatalog(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    version: int
    series: list[SeriesConfig] = Field(min_length=1)

    def get(self, key: str) -> SeriesConfig:
        for s in self.series:
            if s.key == key:
                return s
        raise KeyError(key)

    def enabled(self) -> list[SeriesConfig]:
        return [s for s in self.series if s.enabled]


def load_catalog(path: Path = DEFAULT_CATALOG_PATH) -> SeriesCatalog:
    with open(path, encoding="utf-8") as fh:
        catalog = SeriesCatalog.model_validate(yaml.safe_load(fh))
    keys = [s.key for s in catalog.series]
    if len(keys) != len(set(keys)):
        raise ValueError("duplicate series keys in catalog")
    return catalog
