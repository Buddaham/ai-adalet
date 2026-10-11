"""REST client for the CBRT EVDS service (https://evds2.tcmb.gov.tr/service/evds/).

Security contract: the API key travels only in the HTTP ``key`` header, is held
as a ``SecretStr``, and is scrubbed from every exception message, URL and log
record this module can produce.
"""

from __future__ import annotations

import json
import logging
import os
import re
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

import httpx
from dotenv import load_dotenv
from pydantic import SecretStr

from src.catalog import MissingValuePolicy, SeriesConfig
from src.models.metric import MetricRecord, ValidationStatus
from src.storage.archiver import RawArchiver

logger = logging.getLogger(__name__)

PROVIDER_NAME = "evds"
BASE_URL = "https://evds2.tcmb.gov.tr/service/evds/"
API_KEY_ENV = "EVDS_API_KEY"
REDACTED = "***REDACTED***"
_MISSING_TOKENS = {"", "ND", "N/A", "NULL", "-"}


class EvdsError(RuntimeError):
    """All provider failures. Messages are redacted before construction."""


class SecretRedactor(logging.Filter):
    """Logging filter that scrubs registered secrets from every record."""

    def __init__(self) -> None:
        super().__init__()
        self._secrets: set[str] = set()

    def add(self, secret: str) -> None:
        if secret:
            self._secrets.add(secret)

    def redact(self, text: str) -> str:
        for s in self._secrets:
            text = text.replace(s, REDACTED)
        # Defence in depth: a key that leaks into a URL query string.
        return re.sub(r"(?i)([?&]key=)[^&\s]+", rf"\g<1>{REDACTED}", text)

    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = self.redact(record.getMessage())
        record.args = None
        return True


REDACTOR = SecretRedactor()
for _name in (__name__, "httpx", "httpcore"):
    logging.getLogger(_name).addFilter(REDACTOR)


def load_api_key(env_var: str = API_KEY_ENV) -> SecretStr:
    load_dotenv(override=False)
    value = os.getenv(env_var, "").strip()
    if not value:
        raise EvdsError(f"{env_var} is not set (add it to .env)")
    return SecretStr(value)


class EvdsProvider:
    def __init__(
        self,
        api_key: SecretStr | str | None = None,
        archiver: RawArchiver | None = None,
        client: httpx.Client | None = None,
        base_url: str = BASE_URL,
        timeout: float = 30.0,
    ) -> None:
        if api_key is None:
            api_key = load_api_key()
        self._api_key = api_key if isinstance(api_key, SecretStr) else SecretStr(api_key)
        REDACTOR.add(self._api_key.get_secret_value())
        self.base_url = base_url.rstrip("/") + "/"
        self.archiver = archiver or RawArchiver()
        self._client = client or httpx.Client(timeout=timeout)
        self._owns_client = client is None

    def __repr__(self) -> str:  # never expose the key via repr()
        return f"EvdsProvider(base_url={self.base_url!r}, api_key={REDACTED})"

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> "EvdsProvider":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # --- HTTP -----------------------------------------------------------

    def build_url(self, series_code: str, start: date, end: date) -> str:
        # EVDS uses a path-style query; the key is deliberately NOT part of it.
        return (
            f"{self.base_url}series={series_code}"
            f"&startDate={start:%d-%m-%Y}&endDate={end:%d-%m-%Y}&type=json"
        )

    def _get(self, url: str) -> bytes:
        headers = {"key": self._api_key.get_secret_value(), "Accept": "application/json"}
        try:
            resp = self._client.get(url, headers=headers)
            resp.raise_for_status()
        except httpx.HTTPStatusError as e:
            # `from None` drops the chained httpx exception (and its request object).
            raise EvdsError(
                REDACTOR.redact(f"EVDS HTTP {e.response.status_code} for {url}")
            ) from None
        except httpx.HTTPError as e:
            raise EvdsError(
                REDACTOR.redact(f"EVDS request failed ({type(e).__name__}) for {url}: {e}")
            ) from None
        ctype = resp.headers.get("content-type", "")
        if "json" not in ctype.lower():
            # EVDS returns an HTML page (HTTP 200) on bad key / bad series.
            raise EvdsError(REDACTOR.redact(f"EVDS returned non-JSON ({ctype!r}) for {url}"))
        return resp.content

    # --- Pipeline -------------------------------------------------------

    def fetch_series(self, series: SeriesConfig, start: date, end: date) -> list[MetricRecord]:
        """Fetch -> archive raw bytes + hash -> parse -> validate into MetricRecords."""
        if series.provider != PROVIDER_NAME:
            raise EvdsError(f"series {series.key!r} is not an EVDS series")
        if start > end:
            raise EvdsError("start date is after end date")

        url = self.build_url(series.series_code, start, end)
        retrieved_at = datetime.now(timezone.utc)
        raw = self._get(url)
        archived = self.archiver.archive(PROVIDER_NAME, series.series_code, raw, retrieved_at)
        logger.info("archived %s -> %s (sha256=%s)", series.series_code, archived.path, archived.sha256)

        try:
            payload = json.loads(archived.content)
        except json.JSONDecodeError as e:
            raise EvdsError(f"EVDS JSON decode failed for {series.series_code}: {e.msg}") from None

        return self._to_records(payload, series, url, retrieved_at, archived.sha256)

    @staticmethod
    def _column_name(series_code: str) -> str:
        return series_code.replace(".", "_")

    @staticmethod
    def _parse_date(raw: str) -> date:
        raw = raw.strip()
        for fmt in ("%d-%m-%Y", "%Y-%m-%d"):
            try:
                return datetime.strptime(raw, fmt).date()
            except ValueError:
                pass
        m = re.fullmatch(r"(\d{4})-(\d{1,2})", raw)  # monthly: "2024-1"
        if m:
            return date(int(m[1]), int(m[2]), 1)
        m = re.fullmatch(r"(\d{4})-Q([1-4])", raw)  # quarterly
        if m:
            return date(int(m[1]), 3 * int(m[2]) - 2, 1)
        if re.fullmatch(r"\d{4}", raw):
            return date(int(raw), 1, 1)
        raise EvdsError(f"unrecognised EVDS date {raw!r}")

    @staticmethod
    def _parse_value(raw: Any) -> Decimal | None:
        if raw is None or (isinstance(raw, str) and raw.strip().upper() in _MISSING_TOKENS):
            return None
        try:
            v = Decimal(str(raw).strip())
        except InvalidOperation:
            raise EvdsError(f"non-numeric EVDS value {raw!r}") from None
        if not v.is_finite():
            raise EvdsError(f"non-finite EVDS value {raw!r}")
        return v

    def _to_records(
        self,
        payload: Any,
        series: SeriesConfig,
        url: str,
        retrieved_at: datetime,
        digest: str,
    ) -> list[MetricRecord]:
        if not isinstance(payload, dict) or not isinstance(payload.get("items"), list):
            raise EvdsError(f"unexpected EVDS payload shape for {series.series_code}")
        column = self._column_name(series.series_code)
        records: list[MetricRecord] = []
        seen: set[date] = set()

        for item in payload["items"]:
            if "Tarih" not in item:
                raise EvdsError(f"EVDS item missing 'Tarih' for {series.series_code}")
            if column not in item:
                raise EvdsError(f"EVDS item missing column {column!r}")
            obs_date = self._parse_date(item["Tarih"])
            if obs_date in seen:
                raise EvdsError(f"duplicate observation {obs_date} for {series.series_code}")
            seen.add(obs_date)

            value = self._parse_value(item[column])
            if value is None:
                if series.missing_value_policy is MissingValuePolicy.SKIP:
                    continue
                if series.missing_value_policy is MissingValuePolicy.FAIL:
                    raise EvdsError(f"missing value on {obs_date} for {series.series_code}")

            records.append(
                MetricRecord(
                    provider=PROVIDER_NAME,
                    series_code=series.series_code,
                    observation_date=obs_date,
                    value=value,
                    unit=series.unit,
                    frequency=series.frequency,
                    aggregation=series.aggregation,
                    retrieved_at=retrieved_at,
                    source_url=REDACTOR.redact(url),
                    raw_response_hash=digest,
                    validation_status=(
                        ValidationStatus.MISSING if value is None else ValidationStatus.VALID
                    ),
                )
            )
        records.sort(key=lambda r: r.observation_date)
        return records
