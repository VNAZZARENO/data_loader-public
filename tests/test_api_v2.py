# tests/test_api_v2.py
import io

import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient

from dl import freshness, reads, registry, versions
from dl.registry import ops
from dl.store import writer


@pytest.fixture
def client(share, tmp_path, monkeypatch):
    from dashboard import settings
    monkeypatch.setattr(settings, "CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(settings, "config", lambda: {"index_members": {"exchange_code_map": {}}, "agents": {}})
    from dashboard.app import create_app
    registry.save(ops.create("demo", ["AAA FP", "BBB GY"], date="2025-01-02"), None)
    idx = pd.bdate_range("2025-01-01", periods=30)
    px = pd.DataFrame({"AAA FP": 100 + np.arange(30.0), "BBB GY": 50 + np.arange(30.0)}, index=idx)
    for layer in ("raw", "clean"):
        writer.upsert_long("demo", layer, "price", px)
        writer.upsert_long("demo", layer, "EPS", px / 10)
    freshness.mark_ready("demo", run_id="r1", status="ok")
    return TestClient(create_app())


def test_data_parquet_long_with_headers(client):
    r = client.get("/api/v2/data", params={"universe": "demo", "fields": "price,EPS"},
                   headers={"X-Consumer": "strategy_a_shadow"})
    assert r.status_code == 200 and r.headers["X-Data-Version"].endswith(".1") and r.headers["X-Ready"] == "true"
    df = pd.read_parquet(io.BytesIO(r.content))
    assert list(df.columns) == ["date", "ticker", "field", "value"] and len(df) == 120
    reads.flush()
    assert reads.journal()[-1]["consumer"] == "strategy_a_shadow"


def test_data_json_wide_and_long(client):
    w = client.get("/api/v2/data", params={"universe": "demo", "fields": "price", "format": "json",
                                           "tickers": "AAA FP", "start": "2025-02-01"}).json()
    s = w["fields"]["price"]
    assert list(s["series"]) == ["AAA FP"] and s["dates"][0] >= "2025-02-01"
    lo = client.get("/api/v2/data", params={"universe": "demo", "fields": "price", "format": "json",
                                            "shape": "long"}).json()
    assert lo["rows"][0][2] == "price" and len(lo["rows"]) == 60


def test_data_csv(client):
    r = client.get("/api/v2/data", params={"universe": "demo", "fields": "price", "format": "csv"})
    assert r.headers["content-type"].startswith("text/csv") and r.text.splitlines()[0] == "date;AAA FP;BBB GY"
    r = client.get("/api/v2/data", params={"universe": "demo", "fields": "price,EPS", "format": "csv"})
    assert r.text.splitlines()[0] == "date;ticker;field;value"        # plusieurs champs : format long


def test_etag_304(client):
    r = client.get("/api/v2/data", params={"universe": "demo", "fields": "price"})
    again = client.get("/api/v2/data", params={"universe": "demo", "fields": "price"},
                       headers={"If-None-Match": r.headers["ETag"]})
    assert again.status_code == 304


@pytest.mark.parametrize("params,status,code", [
    ({"universe": "nope"}, 404, "univers_inconnu"),
    ({"universe": "demo", "fields": "PER"}, 400, "champ_inconnu"),
    ({"universe": "demo", "layer": "fx"}, 400, "couche_inconnue"),
    ({"universe": "demo", "as_of": "2020-01-01.1"}, 410, "version_expiree"),
    ({"universe": "demo", "as_of": "2099-01-01.1"}, 404, "version_inconnue"),
])
def test_errors(client, params, status, code):
    r = client.get("/api/v2/data", params=params)
    assert r.status_code == status and r.json()["error"] == code and r.json()["message"]


def test_too_big(client, monkeypatch):
    from dashboard.routers import api_v2
    monkeypatch.setattr(api_v2, "MAX_CELLS", 10)
    r = client.get("/api/v2/data", params={"universe": "demo"})
    assert r.status_code == 413 and r.json()["error"] == "trop_gros"


def test_pit_needs_registry(client):
    writer.upsert_long("sans_registre", "clean", "price", pd.DataFrame({"X": [1.0]}, index=pd.bdate_range("2025-01-01", periods=1)))
    r = client.get("/api/v2/data", params={"universe": "sans_registre", "pit": "true"})
    assert r.status_code == 400 and r.json()["error"] == "pas_de_registre"


def test_freshness_versions_membership(client):
    f = client.get("/api/v2/freshness").json()
    assert {s["universe"] for s in f} == {"demo"} and f[0]["ready_today"] is True
    assert client.get("/api/v2/freshness", params={"universe": "demo"}).json()["universe"] == "demo"
    v = client.get("/api/v2/versions", params={"universe": "demo"}).json()
    assert len(v["versions"]) == 1 and v["retention_days"] == 30
    m = client.get("/api/v2/membership", params={"universe": "demo", "date": "2025-02-03"}).json()
    assert sorted(x["ticker"] for x in m["members"]) == ["AAA FP", "BBB GY"]


def test_v1_series_is_journalled(client):
    client.get("/api/universes/demo/series", params={"field": "price"}, headers={"X-Consumer": "mandates"})
    reads.flush()
    assert reads.journal()[-1]["route"] == "series_v1"


def test_no_auth_on_v2(client):
    for route in client.app.routes:
        if getattr(route, "path", "").startswith("/api/v2"):
            assert not getattr(route, "dependencies", []) and "PATCH" not in route.methods


def test_alerts_routes(client):
    from dl import alerts
    alerts.update("demo", [{"id": "vide:demo:EPS", "universe": "demo", "type": "vide", "gravite": "warn",
                            "titre": "t", "detail": "d", "tickers": []}])
    got = client.get("/api/v2/alerts", params={"status": "ouverte"}).json()
    assert [a["id"] for a in got] == ["vide:demo:EPS"]
    assert client.post("/api/v2/alerts/demo/vide:demo:EPS/ack").json()["statut"] == "acquittee"
    assert client.post("/api/v2/alerts/demo/nope/ack").status_code == 404


def test_textes_dates_tels_quels_et_versionnes(client):
    with freshness.run("demo", run_id="r2") as p:
        p.status = "ok"
        writer.upsert_text("demo", "secteur", pd.DataFrame({"date": ["2025-01-31", "2025-01-31"],
                                                            "ticker": ["AAA FP", "BBB GY"],
                                                            "value": ["Technologie", " Finance  "]}))
    r = client.get("/api/v2/textes", params={"universe": "demo", "tickers": "BBB GY"})
    assert r.status_code == 200
    assert r.json()["rows"] == [["2025-01-31", "BBB GY", "secteur", " Finance  "]]
    v = r.headers["X-Data-Version"]
    with freshness.run("demo", run_id="r3") as p:
        p.status = "ok"
        writer.upsert_text("demo", "secteur", pd.DataFrame({"date": ["2025-01-31"], "ticker": ["BBB GY"],
                                                            "value": ["Banques"]}))
    assert client.get("/api/v2/textes", params={"universe": "demo", "tickers": "BBB GY"}).json()["rows"][0][3] == "Banques"
    ancien = client.get("/api/v2/textes", params={"universe": "demo", "tickers": "BBB GY", "as_of": v})
    assert ancien.json()["rows"][0][3] == " Finance  "
    r = client.get("/api/v2/textes", params={"universe": "demo", "fields": "inconnu"})
    assert r.status_code == 400


def _instantane_demo():
    snap = pd.DataFrame({"type_fonds": ["ETF", None], "ter": [0.2, float("nan")],
                         "asof": [pd.Timestamp("2026-12-18"), pd.Timestamp("2026-12-11")]},
                        index=pd.Index(["AAA FP", "BBB GY"], name="ticker"))
    writer.write_snapshot("demo", snap)


def test_snapshot_nombres_textes_et_dates(client):
    _instantane_demo()
    r = client.get("/api/v2/snapshot", params={"universe": "demo"}, headers={"X-Consumer": "gp"})
    assert r.status_code == 200 and r.headers["X-Data-Version"]
    corps = r.json()
    assert corps["universe"] == "demo" and corps["fields"] == ["type_fonds", "ter"]
    lignes = {l["ticker"]: l for l in corps["rows"]}
    assert lignes["AAA FP"] == {"ticker": "AAA FP", "asof": "2026-12-18", "type_fonds": "ETF", "ter": 0.2}
    assert lignes["BBB GY"] == {"ticker": "BBB GY", "asof": "2026-12-11", "type_fonds": None, "ter": None}
    reads.flush()
    assert reads.journal()[-1]["route"] == "snapshot" and reads.journal()[-1]["consumer"] == "gp"


def test_snapshot_filtres_et_erreurs(client):
    _instantane_demo()
    r = client.get("/api/v2/snapshot", params={"universe": "demo", "fields": "ter", "tickers": "BBB GY"})
    assert r.json()["rows"] == [{"ticker": "BBB GY", "asof": "2026-12-11", "ter": None}]
    assert client.get("/api/v2/snapshot", params={"universe": "inconnu"}).status_code == 404
    r = client.get("/api/v2/snapshot", params={"universe": "demo", "fields": "duration"})
    assert r.status_code == 400 and r.json()["error"] == "champ_inconnu"


def test_snapshot_vide_pour_un_univers_sans_instantane(client):
    r = client.get("/api/v2/snapshot", params={"universe": "demo"})
    assert r.status_code == 200 and r.json()["rows"] == [] and r.json()["fields"] == []
