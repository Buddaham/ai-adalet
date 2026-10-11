import hashlib
import json
import logging
from datetime import date, datetime, timezone
from decimal import Decimal

import httpx
import pytest
from pydantic import ValidationError

from src.catalog import MissingValuePolicy, load_catalog
from src.models.metric import MetricRecord, ValidationStatus
from src.providers.evds_provider import REDACTED, EvdsError, EvdsProvider

from tests.conftest import FAKE_KEY


# --- Catalog ---------------------------------------------------------------

def test_catalog_loads(catalog):
    assert catalog.get("usd_try").series_code == "TP.DK.USD.A.YTL"
    assert catalog.get("eur_try").series_code == "TP.DK.EUR.A.YTL"
    assert {s.key for s in catalog.enabled()} == {"usd_try", "eur_try"}


# --- End-to-end ------------------------------------------------------------

def test_end_to_end(make_provider, json_handler, catalog, archiver, window):
    provider, seen = make_provider(json_handler)
    records = provider.fetch_series(catalog.get("usd_try"), *window)

    # Request contract: key in header, never in URL.
    req = seen[0]
    assert req.headers["key"] == FAKE_KEY
    assert FAKE_KEY not in str(req.url)
    assert "series=TP.DK.USD.A.YTL" in str(req.url)
    assert "startDate=01-01-2024" in str(req.url) and "type=json" in str(req.url)

    # Raw archive: exact bytes on disk, hash matches.
    files = list(archiver.root.rglob("*.json"))
    assert len(files) == 1
    raw = files[0].read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    assert files[0].name.endswith(f"_{digest[:12]}.json")
    assert not list(archiver.root.rglob("*.tmp"))

    # Records: null skipped per policy, sorted, Decimal precision kept.
    assert [r.observation_date for r in records] == [date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 4)]
    assert records[0].value == Decimal("29.5126")
    assert all(r.raw_response_hash == digest for r in records)
    assert all(r.validation_status is ValidationStatus.VALID for r in records)
    assert all(FAKE_KEY not in r.source_url for r in records)


def test_keep_missing_policy(make_provider, json_handler, catalog, window):
    provider, _ = make_provider(json_handler)
    series = catalog.get("usd_try").model_copy(update={"missing_value_policy": MissingValuePolicy.KEEP_MISSING})
    records = provider.fetch_series(series, *window)
    missing = [r for r in records if r.validation_status is ValidationStatus.MISSING]
    assert len(missing) == 1 and missing[0].value is None


def test_fail_policy(make_provider, json_handler, catalog, archiver, window):
    provider, _ = make_provider(json_handler)
    series = catalog.get("usd_try").model_copy(update={"missing_value_policy": MissingValuePolicy.FAIL})
    with pytest.raises(EvdsError, match="missing value"):
        provider.fetch_series(series, *window)
    # Raw response is archived even when validation fails (audit trail).
    assert len(list(archiver.root.rglob("*.json"))) == 1


def test_archive_happens_before_parse(make_provider, catalog, archiver, window):
    bad = b'{"items": [{"Tarih": "02-01-2024", "TP_DK_USD_A_YTL": "abc"}]}'
    provider, _ = make_provider(
        lambda r: httpx.Response(200, content=bad, headers={"content-type": "application/json"})
    )
    with pytest.raises(EvdsError, match="non-numeric"):
        provider.fetch_series(catalog.get("usd_try"), *window)
    [f] = archiver.root.rglob("*.json")
    assert f.read_bytes() == bad


def test_wrong_column_rejected(make_provider, catalog, window):
    body = json.dumps({"items": [{"Tarih": "02-01-2024", "TP_DK_EUR_A_YTL": "31.0"}]}).encode()
    provider, _ = make_provider(
        lambda r: httpx.Response(200, content=body, headers={"content-type": "application/json"})
    )
    with pytest.raises(EvdsError, match="missing column"):
        provider.fetch_series(catalog.get("usd_try"), *window)


def test_monthly_date_parsing():
    assert EvdsProvider._parse_date("2024-3") == date(2024, 3, 1)
    assert EvdsProvider._parse_date("2024-Q2") == date(2024, 4, 1)


# --- Secret redaction ------------------------------------------------------

def test_http_error_is_redacted(make_provider, catalog, window):
    provider, _ = make_provider(lambda r: httpx.Response(403, request=r))
    provider.base_url = f"https://evds.example/{FAKE_KEY}/"  # worst case: key in URL
    with pytest.raises(EvdsError) as ei:
        provider.fetch_series(catalog.get("usd_try"), *window)
    assert FAKE_KEY not in str(ei.value)
    assert REDACTED in str(ei.value)
    assert ei.value.__cause__ is None and ei.value.__suppress_context__


def test_transport_error_is_redacted(make_provider, catalog, window):
    def boom(request):
        raise httpx.ConnectError(f"cannot connect, key={FAKE_KEY}", request=request)

    provider, _ = make_provider(boom)
    with pytest.raises(EvdsError) as ei:
        provider.fetch_series(catalog.get("usd_try"), *window)
    assert FAKE_KEY not in str(ei.value)


def test_html_response_rejected(make_provider, catalog, window):
    provider, _ = make_provider(
        lambda r: httpx.Response(200, content=b"<html>login</html>", headers={"content-type": "text/html"})
    )
    with pytest.raises(EvdsError, match="non-JSON"):
        provider.fetch_series(catalog.get("usd_try"), *window)


def test_logs_are_redacted(make_provider, json_handler, catalog, window, caplog):
    provider, _ = make_provider(json_handler)
    with caplog.at_level(logging.DEBUG):
        logging.getLogger("src.providers.evds_provider").info("leak attempt %s", FAKE_KEY)
        provider.fetch_series(catalog.get("usd_try"), *window)
    assert FAKE_KEY not in caplog.text
    assert REDACTED in caplog.text


def test_repr_hides_key(make_provider, json_handler):
    provider, _ = make_provider(json_handler)
    assert FAKE_KEY not in repr(provider)


def test_missing_env_key(monkeypatch, tmp_path):
    monkeypatch.delenv("EVDS_API_KEY", raising=False)
    monkeypatch.chdir(tmp_path)  # no .env here
    with pytest.raises(EvdsError, match="EVDS_API_KEY"):
        EvdsProvider()


# --- Model contract --------------------------------------------------------

def _base(**kw):
    d = dict(
        provider="evds", series_code="X", observation_date=date(2024, 1, 2), value=Decimal("1"),
        unit="TRY", frequency="workday", aggregation="avg",
        retrieved_at=datetime.now(timezone.utc), source_url="u", raw_response_hash="a" * 64,
        validation_status="valid",
    )
    d.update(kw)
    return d


def test_model_rejects_naive_datetime():
    with pytest.raises(ValidationError):
        MetricRecord(**_base(retrieved_at=datetime(2024, 1, 1)))


def test_model_status_value_consistency():
    with pytest.raises(ValidationError):
        MetricRecord(**_base(value=None, validation_status="valid"))
    with pytest.raises(ValidationError):
        MetricRecord(**_base(raw_response_hash="nothex"))
    assert MetricRecord(**_base(value=None, validation_status="missing")).value is None
