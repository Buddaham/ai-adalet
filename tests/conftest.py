import json
from datetime import date

import httpx
import pytest

from src.catalog import load_catalog
from src.providers.evds_provider import EvdsProvider
from src.storage.archiver import RawArchiver

FAKE_KEY = "test-secret-key-0123456789"


@pytest.fixture
def evds_usd_payload() -> dict:
    return {
        "totalCount": 4,
        "items": [
            {"Tarih": "02-01-2024", "TP_DK_USD_A_YTL": "29.5126", "UNIXTIME": {"$numberLong": "1704142800"}},
            {"Tarih": "03-01-2024", "TP_DK_USD_A_YTL": "29.6402", "UNIXTIME": {"$numberLong": "1704229200"}},
            {"Tarih": "06-01-2024", "TP_DK_USD_A_YTL": None, "UNIXTIME": {"$numberLong": "1704488400"}},
            {"Tarih": "04-01-2024", "TP_DK_USD_A_YTL": "29.7210", "UNIXTIME": {"$numberLong": "1704315600"}},
        ],
    }


@pytest.fixture
def catalog():
    return load_catalog()


@pytest.fixture
def archiver(tmp_path) -> RawArchiver:
    return RawArchiver(root=tmp_path / "raw")


@pytest.fixture
def make_provider(archiver):
    """Build a provider backed by httpx.MockTransport; records every request seen."""

    def _make(handler):
        seen: list[httpx.Request] = []

        def wrapped(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return handler(request)

        client = httpx.Client(transport=httpx.MockTransport(wrapped))
        provider = EvdsProvider(api_key=FAKE_KEY, archiver=archiver, client=client)
        return provider, seen

    return _make


@pytest.fixture
def json_handler(evds_usd_payload):
    body = json.dumps(evds_usd_payload).encode()
    return lambda req: httpx.Response(200, content=body, headers={"content-type": "application/json"})


@pytest.fixture
def window():
    return date(2024, 1, 1), date(2024, 1, 7)
