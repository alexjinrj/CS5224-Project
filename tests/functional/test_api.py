from fastapi.testclient import TestClient
import pandas as pd
import pytest
from spip.local_store import LocalStore

from spip import api
from spip.api import app

client = TestClient(app)


@pytest.fixture(scope='module')
def prepared_store(tmp_path_factory):
    store = LocalStore(tmp_path_factory.mktemp('api')/'db', 'data/cleaned/public_esg_baseline.csv')
    store.prepare_statistics(api.METRICS, api.RULES)
    return store


@pytest.fixture(autouse=True)
def datasource(prepared_store, monkeypatch):
    monkeypatch.setattr(api, '_datasource', prepared_store)


def test_health():
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json() == {"status": "ok"}


def test_get_analysis_default_dataset():
    # API default is the team's public baseline (building-level, team CSV format).
    r = client.get("/analysis/SG_228218_LATEST_6", headers={"Origin": "http://localhost:5173"})
    assert r.status_code == 200
    body = r.json()
    assert {"entity_id", "entity_name", "tenant_id", "reporting_year", "peer_cohort", "metrics"} <= set(body)
    assert body["entity_id"] == "SG_228218_LATEST_6"
    assert isinstance(body["reporting_year"], int)
    assert body["peer_cohort"]["property_type"] == "OFFICE"
    # CORS for the Vite dev server
    assert r.headers.get("access-control-allow-origin")


def test_get_analysis_entity_not_found():
    assert client.get("/analysis/NOPE").status_code == 404


def test_get_analysis_rejects_bad_scope():
    assert (
        client.get("/analysis/SG_228218_LATEST_6", params={"scope": "planet"}).status_code == 422
    )


def test_post_upload_their_format():
    with open("tests/functional/fixtures/their.csv", "rb") as fh:
        r = client.post(
            "/analyze",
            params={"entity_id": "TGT_BUILD", "reporting_year": 2025},
            files={"file": ("their.csv", fh, "text/csv")},
        )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["entity_id"] == "TGT_BUILD"
    assert body["peer_cohort"]["sample_size_n"] >= 5


def test_post_upload_unknown_metric_rejected():
    with open("tests/functional/fixtures/unknown_metric.csv", "rb") as fh:
        r = client.post(
            "/analyze",
            params={"entity_id": "BAD_1"},
            files={"file": ("bad.csv", fh, "text/csv")},
        )
    assert r.status_code == 422
    assert "BOGUS_METRIC" in r.json()["detail"]


def test_post_upload_entity_not_found():
    with open("tests/functional/fixtures/their.csv", "rb") as fh:
        r = client.post(
            "/analyze",
            params={"entity_id": "NOPE"},
            files={"file": ("their.csv", fh, "text/csv")},
        )
    assert r.status_code == 404


def test_entities_lists_reporting_years_from_the_data():
    """Discovery endpoint: years are whatever exists, so gaps are never offered."""
    body = client.get("/entities").json()
    assert body["count"] > 0
    entry = next(
        e for e in body["entities"] if e["entity_id"] == "SG_228218_LATEST_6"
    )
    # Baseline has 2017-2020 and 2022-2025; 2021 must not appear.
    assert 2021 not in entry["reporting_years"]
    assert entry["latest_reporting_year"] == entry["reporting_years"][0] == 2025
    assert entry["scope"] == "asset" and entry["property_type"] == "OFFICE"


def test_entities_can_be_filtered_by_scope():
    body = client.get("/entities", params={"scope": "asset"}).json()
    assert {e["scope"] for e in body["entities"]} == {"asset"}
    assert client.get("/entities", params={"scope": "planet"}).status_code == 422


def test_analysis_reads_indexed_statistics_without_running_full_engine(monkeypatch):
    calls = []
    real = api._analyse
    monkeypatch.setattr(api, "_analyse", lambda *a, **k: calls.append(1) or real(*a, **k))
    api._analysis_cache.clear()

    params = {"reporting_year": 2024}
    first = client.get("/analysis/SG_228218_LATEST_6", params=params)
    second = client.get("/analysis/SG_228218_LATEST_6", params=params)

    assert first.status_code == second.status_code == 200
    assert len(calls) == 0
    assert first.json() == second.json()


def test_cache_misses_after_a_datasource_reload(monkeypatch):
    """A reloaded frame is a new object, so the old result is never served."""
    calls = []
    monkeypatch.setattr(api, "_analyse", lambda *a, **k: calls.append(1) or {"ok": True})
    api._analysis_cache.clear()

    api._cached_analysis(pd.DataFrame({"entity_id": ["A"]}), "A", 2024, "asset", "t")
    api._cached_analysis(pd.DataFrame({"entity_id": ["A"]}), "A", 2024, "asset", "t")

    assert len(calls) == 2


@pytest.mark.parametrize("body", [
    b"entity_id,foo\nX,1\n",  # required columns missing
    b"entity_id,reporting_scope,reporting_year,metric_code,standardised_value\nX,asset,abc,ENERGY_INTENSITY_EUI,1\n",
])
def test_post_upload_malformed_csv_is_a_client_error(body):
    r = TestClient(app, raise_server_exceptions=False).post(
        "/analyze", params={"entity_id": "X"}, files={"file": ("bad.csv", body, "text/csv")})
    assert r.status_code == 422, r.text


def test_synchronous_analysis_runs_off_the_event_loop():
    # Parsing and analysing up to 100 MiB inside an async route would block every other request.
    import inspect
    assert not inspect.iscoroutinefunction(api.post_analyze)


def test_catalogue_cache_drops_expired_entries_and_respects_a_byte_budget(monkeypatch):
    now = [100.0]
    monkeypatch.setattr(api.time, 'monotonic', lambda: now[0])
    cache = api._VersionedCache(ttl=10, size=256, max_bytes=100)
    cache.put('old', (b'x' * 20, b'y' * 5))
    now[0] += 11
    cache.put('new', (b'x' * 20, b'y' * 5))
    assert list(cache.entries) == ['new']  # expired entry swept on write, not only on read
    assert cache.bytes == 25
    for key in 'abcd':
        cache.put(key, (b'x' * 20, b'y' * 5))
    assert cache.bytes <= 100
    assert 'new' not in cache.entries and 'd' in cache.entries
    cache.put('huge', (b'x' * 200, b''))  # larger than the whole budget: returned, never stored
    assert 'huge' not in cache.entries and cache.bytes <= 100
