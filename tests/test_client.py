# tests/test_client.py
import httpx
import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient

from dl import client, freshness, reads, registry
from dl.registry import ops
from dl.store import writer


@pytest.fixture
def app_client(share, tmp_path, monkeypatch):
    from dashboard import settings
    monkeypatch.setattr(settings, "CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(settings, "config", lambda: {"agents": {}})
    from dashboard.app import create_app
    registry.save(ops.create("demo", ["AAA FP", "BBB GY"], date="2025-01-02"), None)
    px = pd.DataFrame({"AAA FP": 100 + np.arange(5.0), "BBB GY": 50 + np.arange(5.0)},
                      index=pd.bdate_range("2025-01-01", periods=5))
    writer.upsert_long("demo", "clean", "price", px)
    writer.upsert_long("demo", "clean", "EPS", px / 10)
    freshness.mark_ready("demo", run_id="r1", status="ok")
    return TestClient(create_app())


def test_read_over_http_same_shape_as_store(app_client):
    from dl import store
    px = client.read("demo", "price", http=app_client, base_url="", consumer="t")
    assert px.attrs["source"] == "api" and px.attrs["data_version"].endswith(".1")
    pd.testing.assert_frame_equal(px, store.read("demo", "price", layer="clean"), check_freq=False,
                                  check_names=False, check_index_type=False)
    both = client.read("demo", ["price", "EPS"], http=app_client, base_url="")
    assert set(both) == {"price", "EPS"}


def test_4xx_is_raised_not_fallen_back(app_client):
    with pytest.raises(client.DataLoaderError) as e:
        client.read("demo", "PER", http=app_client, base_url="")
    assert e.value.status == 400 and e.value.code == "champ_inconnu"


class Down:
    def get(self, *a, **k):
        raise httpx.ConnectError("refusé")


class Boom:
    def get(self, *a, **k):
        return httpx.Response(502, text="proxy")


@pytest.mark.parametrize("http", [Down(), Boom()])
def test_fallback_to_share(app_client, http, caplog):
    px = client.read("demo", "price", http=http, base_url="http://x", consumer="t")
    assert px.attrs["source"] == "partage" and px.attrs["data_version"].endswith(".1")
    assert "repli" in caplog.text
    assert reads.journal()[-1]["route"] == "partage" and reads.journal()[-1]["consumer"] == "t"


def test_wait_until_ready_polls_then_reads(app_client, monkeypatch):
    states = iter([{"state": "attendu"}, {"state": "en_cours"}, {"state": "pret"}])
    monkeypatch.setattr(client, "freshness", lambda *a, **k: next(states))
    px = client.read("demo", "price", http=app_client, base_url="", wait_until_ready=True, poll_s=0)
    assert not px.empty


def test_wait_until_ready_times_out(app_client, monkeypatch):
    monkeypatch.setattr(client, "freshness", lambda *a, **k: {"state": "en_retard", "expected": "18:40",
                                                              "ready": {"data_version": "2026-12-03.1"}})
    with pytest.raises(client.NotReadyError) as e:
        client.read("demo", "price", http=app_client, base_url="", wait_until_ready=True, timeout_min=0, poll_s=0)
    assert e.value.expected == "18:40" and e.value.last_version == "2026-12-03.1"


def test_off_schedule_does_not_wait(app_client, monkeypatch):
    monkeypatch.setattr(client, "freshness", lambda *a, **k: {"state": "hors_cadence"})
    assert not client.read("demo", "price", http=app_client, base_url="", wait_until_ready=True,
                           timeout_min=0, poll_s=0).empty


def test_no_api_and_no_share_gives_both_causes(share, monkeypatch, tmp_path):
    monkeypatch.setenv("DL_SHARE_ROOT", str(tmp_path / "absent"))
    with pytest.raises(client.DataLoaderError) as e:
        client.read("demo", "price", http=Down(), base_url="http://x")
    assert "API injoignable" in str(e.value) and "partage" in str(e.value)


def test_expected_far_away_does_not_wait(app_client, monkeypatch):
    import datetime as dt
    from dl import freshness as fr
    noon = dt.datetime(2026, 12, 7, 12, 0, tzinfo=fr.PARIS)
    assert client._too_far({"state": "attendu", "expected": "18:40"}, 45, now=noon)
    assert not client._too_far({"state": "attendu", "expected": "12:30"}, 45, now=noon)
    assert not client._too_far({"state": "en_retard", "expected": "11:00"}, 45, now=noon)
    monkeypatch.setattr(client, "freshness", lambda *a, **k: {"state": "sans_historique"})
    assert not client.read("demo", "price", http=app_client, base_url="", wait_until_ready=True,
                           timeout_min=0, poll_s=0).empty
