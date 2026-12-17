import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient

from dl import registry, requests_queue as rq
from dl.registry import ops
from dl.store import writer


@pytest.fixture
def client(share, tmp_path, monkeypatch):
    from dashboard import settings
    monkeypatch.setattr(settings, "CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(settings, "config", lambda: {"index_members": {"exchange_code_map": {"SW": "SE"}},
                                                     "agents": {"default": {}, "conviction": {}}})
    from dashboard.app import create_app
    registry.save(ops.create("demo", ["AAA FP", "BBB GY", "ROG SE"], date="2025-01-02",
                             source={"type": "bbg_index", "index": "DEMO Index", "auto_apply": False}), None)
    idx = pd.bdate_range("2025-01-01", periods=30)
    px = pd.DataFrame({"AAA FP": 100 + np.arange(30.0), "BBB GY": 50 + np.arange(30.0)}, index=idx)
    for layer in ("raw", "clean"):
        writer.upsert_long("demo", layer, "price", px)
    writer.update_state("demo", "price", px)
    return TestClient(create_app())


def test_no_patch_route_and_no_auth(client):
    for route in client.app.routes:
        assert "PATCH" not in (getattr(route, "methods", None) or set()), route.path
        assert not getattr(route, "dependencies", []), route.path           # aucune dependance d'auth
    assert client.app.user_middleware == []
    assert client.get("/api/universes").status_code == 200                  # sans en-tete, sans cookie


def test_pages_render_with_and_without_proxy_prefix(client):
    for path in ("/", "/u/demo", "/requests", "/new", "/consumption", "/tonight", "/alerts", "/data", "/readers"):
        direct = client.get(path)
        assert direct.status_code == 200 and 'const BASE = "", UI = "";' in direct.text
        proxied = client.get(path, headers={"X-Proxy-Prefix": "/DataLoader"})
        assert 'const BASE = "/DataLoader", UI = "/DataLoader";' in proxied.text and 'href="/DataLoader/static/app.css?v=8"' in proxied.text
    assert client.get("/u/nope").status_code == 404
    assert client.get("/static/app.js").status_code == 200



def test_consumption_endpoint(client):
    from dl import manifests
    m = manifests.RunManifest(universe="demo", profile="default", ticker_source="registry", registry_rev=1, n_requested=3)
    m.per_field = {"price": manifests.FieldReport(bbg_field="PX_LAST")}
    manifests.write(m)
    rep = client.get("/api/consumption?months=2").json()
    cur = next(x for x in rep["months"] if x["current"])
    hist = next(c for c in cur["by_component"] if c["component"] == "historique")
    assert hist["tuples"] == 3 and rep["n_mismatches"] == 0              # trois titres, PX_LAST
    assert client.get("/api/consumption?months=2").json()["months"] == rep["months"]   # depuis le cache
    assert client.get("/api/consumption?months=0").status_code == 422


def test_overview_and_series(client):
    u = client.get("/api/universes").json()[0]
    assert u["universe"] == "demo" and u["n_active"] == 3 and u["in_store"] and u["data_date"] == "2025-02-11"
    ew = client.get("/api/universes/demo/ew_index").json()
    assert len(ew["dates"]) == 30 and ew["ew"][0] == 100.0 and ew["ew"][-1] > 100
    c = client.get("/api/universes/demo/count_series").json()
    assert c["members"][-1] == 3 and c["with_price"][-1] == 2
    q = client.get("/api/universes/demo/quality?layer=raw").json()[0]
    assert q["missing_active"] == ["ROG SE"]
    assert client.get("/api/universes/demo/quality?layer=bogus").status_code == 422
    flags = {m["ticker"]: m["flags"] for m in client.get("/api/universes/demo/members").json()}
    assert flags["ROG SE"] == ["sans_donnees"]


def test_composition_flow_and_rev_conflict(client):
    r = client.post("/api/universes/demo/members?dry_run=1", json={"text": "rop sw equity, AAA FP"}).json()
    assert r["tickers"] == ["ROP SE", "AAA FP"] and r["already_active"] == ["AAA FP"]
    assert registry.load("demo").rev == 1
    assert client.post("/api/universes/demo/members", json={"text": "ROP SW", "rev": 1, "date": "2025-07-01"}).json()["rev"] == 2
    stale = client.post("/api/universes/demo/members/ROG SE/deprecate", json={"rev": 1, "date": "2025-07-01"})
    assert stale.status_code == 409 and "rev" in stale.json()["detail"]
    assert client.post("/api/universes/demo/members/ROG SE/deprecate", json={"rev": 2, "date": "2025-07-01"}).status_code == 200
    assert client.get("/api/universes/demo").json()["rename_candidates"][0]["to"] == "ROP SE"
    assert client.post("/api/universes/demo/renames", json={"rev": 3, "from": "ROG SE", "to": "ROP SE"}).status_code == 200
    assert client.put("/api/universes/demo/members/ROG SE/fetch", json={"rev": 4, "enabled": False}).status_code == 200
    assert client.put("/api/universes/demo/fetch", json={"rev": 5, "enabled": False}).status_code == 200
    u = registry.load("demo")
    assert u.member("ROP SE").predecessor == "ROG SE" and not u.member("ROG SE").fetch and not u.fetch_enabled
    assert client.delete("/api/universes/demo/members/BBB GY?rev=6").status_code == 200
    assert client.post("/api/universes/demo/members/AAA FP/deprecate", json={"date": "2025-07-01"}).status_code == 422
    assert client.post("/api/universes/demo/members/ZZZ/deprecate", json={"rev": 7}).status_code == 422
    ev = client.get("/api/universes/demo/events").json()
    assert ev[0]["ops"][0]["op"] == "remove" and len(ev) == 7


def test_create_universes_all_sources(client):
    ok = client.post("/api/universes", json={"name": "panier", "source": "paste", "text": "MC FP\nrog sw"})
    assert ok.status_code == 200 and registry.load("panier").active_tickers() == ["MC FP", "ROG SE"]
    assert client.post("/api/universes", json={"name": "panier", "source": "paste", "text": "MC FP"}).status_code == 409
    assert client.post("/api/universes", json={"name": "Bad Name", "source": "paste", "text": "MC FP"}).status_code == 422
    assert client.post("/api/universes", json={"name": "vide", "source": "paste", "text": ""}).status_code == 422
    r = client.post("/api/universes", json={"name": "idx", "source": "index", "index": "SXXP Index"}).json()
    assert r["n_members"] == 0 and rq.get(r["request"])["params"] == {"index": "SXXP Index"}
    r = client.post("/api/universes", json={"name": "both", "source": "combine", "how": "intersection", "universes": ["demo", "panier"]})
    assert registry.load("both").active_tickers() == ["ROG SE"]
    assert client.post("/api/universes", json={"name": "copie", "source": "clone", "from": "demo"}).json()["n_members"] == 3
    client.post("/api/universes", json={"name": "fr", "source": "filter", "from": "demo", "exchanges": ["FP"]})
    assert registry.load("fr").active_tickers() == ["AAA FP"]


def test_request_flow_through_api(client, fake_blp):
    from dl import requests_worker
    req = client.post("/api/universes/demo/refresh_index", json={}).json()
    assert client.post("/api/universes/demo/refresh_index", json={}).status_code == 409     # deja en attente
    fake_blp.members["DEMO Index"] = ["AAA FP", "ROG SW", "NEW NA"]
    requests_worker.process_pending(fake_blp, {"index_members": {"exchange_code_map": {"SW": "SE"}}})
    listed = client.get("/api/requests?status=done").json()[0]
    assert listed["preview"]["joiners"] == ["NEW NA"] and listed["preview"]["leavers"] == ["BBB GY"]
    assert client.post(f"/api/requests/{req['id']}/apply", json={}).json()["rev"] == 2
    assert registry.load("demo").deprecated_tickers() == ["BBB GY"]
    p = client.post("/api/universes/demo/refresh_index", json={}).json()
    assert client.delete(f"/api/requests/{p['id']}").status_code == 200
    assert client.delete(f"/api/requests/{p['id']}").status_code == 404


def test_series_endpoint_transforms(client):
    assert client.get("/api/universes/demo/fields").json()["raw"] == ["price"]
    lvl = client.get("/api/universes/demo/series?field=price").json()
    assert lvl["available"] == ["AAA FP", "BBB GY"] and lvl["AAA FP"][0] == 100.0 and lvl["last"]["BBB GY"] == 79.0
    reb = client.get("/api/universes/demo/series?field=price&transform=rebase&tickers=BBB GY").json()
    assert reb["tickers"] == ["BBB GY"] and reb["BBB GY"][0] == 100.0 and reb["BBB GY"][-1] == 158.0
    idx = pd.bdate_range("2025-01-01", periods=3)
    writer.upsert_long("demo", "raw", "total_return", pd.DataFrame({"AAA FP": [1.0, -0.5, 2.0], "NUL GY": [np.nan] * 3}, index=idx))
    cum = client.get("/api/universes/demo/series?field=total_return&transform=cumret").json()
    assert cum["available"] == ["AAA FP"] and cum["AAA FP"][-1] == pytest.approx(100 * 1.01 * 0.995 * 1.02, abs=1e-3)
    assert client.get("/api/universes/demo/series?field=price&transform=nope").status_code == 422


def test_series_nonfinite_values_and_zero_rebase_are_json_null(client):
    idx = pd.bdate_range("2025-01-01", periods=4)
    writer.upsert_long("demo", "raw", "zero_test", pd.DataFrame({"AAA FP": [0, 1, 2, 3]}, index=idx))
    result = client.get("/api/universes/demo/series?field=zero_test&transform=rebase")
    assert result.status_code == 200
    assert result.json()["AAA FP"] == [None] * 4
    assert result.json()["last"]["AAA FP"] is None
    writer.upsert_long("demo", "raw", "inf_test",
                       pd.DataFrame({"AAA FP": [1, np.inf, -np.inf, np.nan]}, index=idx))
    result = client.get("/api/universes/demo/series?field=inf_test")
    assert result.status_code == 200
    assert result.json()["AAA FP"] == [1, None, None]
    assert result.json()["last"]["AAA FP"] is None


def test_member_descriptions(client):
    r = client.post("/api/universes/demo/members?dry_run=1", json={"text": "rop sw equity | Roche, bon\nAAA FP"}).json()
    assert r["tickers"] == ["ROP SE", "AAA FP"] and r["described"] == 1
    client.post("/api/universes/demo/members", json={"text": "rop sw equity | Roche, bon de jouissance", "rev": 1})
    rows = {m["ticker"]: m for m in client.get("/api/universes/demo/members").json()}
    assert rows["ROP SE"]["description"] == "Roche, bon de jouissance" and rows["AAA FP"]["description"] == ""
    rev = registry.load("demo").rev
    put = client.put("/api/universes/demo/members/AAA FP/description", json={"description": "Societe AAA"})
    assert put.json() == {"ticker": "AAA FP", "description": "Societe AAA"} and registry.load("demo").rev == rev
    assert {m["ticker"]: m["description"] for m in client.get("/api/universes/demo/members").json()}["AAA FP"] == "Societe AAA"
    assert client.put("/api/universes/demo/members/ZZZ/description", json={"description": "x"}).status_code == 404
    client.post("/api/universes", json={"name": "mixte", "source": "paste", "ticker_suffix": "",
                                        "text": "SPY US Equity | ETF SPDR S&P 500\nSPX Index"})
    assert client.get("/api/universes/mixte/members").json()[0]["description"] == "ETF SPDR S&P 500"


def test_consumers_endpoint_and_listing(client, monkeypatch, tmp_path):
    import yaml
    from dashboard import settings
    p = tmp_path / "consumers.yaml"
    p.write_text(yaml.safe_dump({"version": 1, "consumers": {
        "a": {"label": "Outil A", "kind": "service", "status": "actif", "schedule": "18:00",
              "reads": [{"universe": "demo", "artefact": "xlsx", "fields": ["price", "EPS"]}]},
        "b": {"label": "Outil B", "kind": "cron", "status": "en_echec",
              "reads": [{"universe": "demo", "artefact": "api", "fields": ["price"]},
                        {"universe": "other", "artefact": "api", "fields": ["price"]}]}}}, allow_unicode=True))
    monkeypatch.setenv("DL_CONSUMERS", str(p))
    monkeypatch.setattr(settings, "config", lambda: {"index_members": {"exchange_code_map": {}}, "agents": {"default": {}},
                                                     "fields": {"price": "PX_LAST"}, "universes": {"available": ["demo"]}})
    u = client.get("/api/universes").json()[0]
    assert u["consumers"] == {"n": 2, "by_status": {"actif": 1, "en_echec": 1}, "labels": ["Outil A", "Outil B"]}
    assert client.get("/api/universes/demo").json()["consumers"]["n"] == 2
    d = client.get("/api/universes/demo/consumers").json()
    assert [r["id"] for r in d["rows"]] == ["a", "b"] and d["rows"][0]["missing_fields"] == ["EPS"] and d["rows"][1]["missing_fields"] == []
    assert d["warnings"] == ["Outil A attend EPS : hors de la liste de champs de l'univers"]
    assert client.get("/api/universes/nope/consumers").status_code == 404
    assert 'data-v="consumers"' in client.get("/u/demo").text and ">Lecteurs</th>" in client.get("/").text


def test_labels_et_meta(client):
    vocab = client.get("/api/labels").json()
    assert {"id": "actions", "libelle": "Actions"} in vocab
    u = client.get("/api/universes").json()[0]
    assert u["id"] == u["universe"] == "demo" and u["name"] == u["label"] == "demo"
    assert u["description"] == "" and u["labels"] == []
    r = client.put("/api/universes/demo/meta", json={"rev": u["rev"], "name": "Démo", "description": "Univers de test",
                                                      "labels": ["actions", "indices"]})
    assert r.status_code == 200, r.text
    d = client.get("/api/universes/demo").json()
    assert (d["name"], d["label"], d["description"], d["labels"]) == ("Démo", "Démo", "Univers de test", ["actions", "indices"])
    assert client.put("/api/universes/demo/meta", json={"rev": u["rev"], "name": "Périmé"}).status_code == 409
    assert client.put("/api/universes/demo/meta", json={"rev": d["rev"], "labels": ["nope"]}).status_code == 422
    assert client.put("/api/universes/demo/meta", json={"rev": d["rev"], "description": "a" * 501}).status_code == 422


def test_creation_avec_description_et_etiquettes(client):
    r = client.post("/api/universes", json={"name": "panier", "source": "paste", "text": "AAA FP", "label": "Mon panier",
                                            "description": "Test", "labels": ["actions"]})
    assert r.status_code == 200, r.text
    d = client.get("/api/universes/panier").json()
    assert (d["name"], d["description"], d["labels"]) == ("Mon panier", "Test", ["actions"])


def test_pages_portent_identite_et_filtre_etiquettes(client):
    page = client.get("/u/demo").text
    assert 'id="btnMeta"' in page and 'name="lab"' in page and "/meta" in page
    assert 'id="labelFilter"' in client.get("/").text
    nouveau = client.get("/new").text
    assert 'id="description"' in nouveau and 'id="labels"' in nouveau


def test_fetch_bloomberg_refuse_et_masque_hors_bloomberg(client):
    u = ops.create("externe", ["FUND_A"], ticker_suffix="", source={"type": "funds_api"})
    u, _ = ops.toggle_fetch(u, False)
    registry.save(u, None)
    d = client.get("/api/universes/externe").json()
    assert d["bloomberg"] is False and client.get("/api/universes/demo").json()["bloomberg"] is True
    r = client.put("/api/universes/externe/fetch", json={"rev": d["rev"], "enabled": True})
    assert r.status_code == 422 and "hors Bloomberg" in r.json()["detail"]
    assert "META.bloomberg" in client.get("/u/externe").text


def test_search_and_ticker_detail(client):
    from dl import search
    search.invalidate()
    res = client.get("/api/search", params={"q": "aaa fp"}).json()
    hit = res["hits"][0]
    assert hit["ticker"] == "AAA FP Equity" and hit["universes"][0]["universe"] == "demo"
    assert "price" in hit["universes"][0]["fields"]
    d = client.get("/api/tickers/AAA FP Equity").json()
    u = d["universes"][0]
    assert u["universe"] == "demo" and u["n_obs"] == 30 and u["first_valid"] == "2025-01-01"
    assert client.get("/api/tickers/aaa fp").json()["ticker"] == "AAA FP Equity"
    miss = client.get("/api/tickers/ZZZ FP")
    assert miss.status_code == 404 and "aucun univers" in miss.json()["detail"]["message"]
    assert client.get("/api/search", params={"q": ""}).json()["hits"] == []


def test_search_index_follows_registry_writes(client):
    from dl import search
    search.invalidate()
    assert "CCC FP Equity" not in [h["ticker"] for h in client.get("/api/search", params={"q": "CCC FP"}).json()["hits"]]
    rev = client.get("/api/universes/demo").json()["rev"]
    assert client.post("/api/universes/demo/members", json={"rev": rev, "tickers": ["CCC FP"]}).status_code == 200
    assert client.get("/api/search", params={"q": "CCC FP"}).json()["hits"][0]["ticker"] == "CCC FP Equity"


def test_ask_widget_only_behind_the_portal(client):
    direct = client.get("/u/demo").text
    assert "pask-mount" not in direct and "ask-widget.js" not in direct
    proxied = client.get("/u/demo", headers={"X-Proxy-Prefix": "/DataLoader"}).text
    assert '<div id="pask-mount"' in proxied and "/shared/ask/ask-widget.js" in proxied
    assert 'window.DL_UNIVERSE = "demo"' in proxied and "/DataLoader/static/ask.js" in proxied
    assert client.get("/static/ask.js").status_code == 200


def test_manual_deprecate_moves_ticker_to_sortants_universe(client):
    registry.save(ops.create("demo_hist", [], kind="derived",
                             derived_from={"how": "sortants", "universes": ["demo"]}), None)
    r = client.post("/api/universes/demo/members/BBB GY/deprecate", json={"rev": 1, "date": "2025-07-01"})
    assert r.status_code == 200 and r.json()["rev"] == registry.load("demo").rev == 3
    assert "BBB GY" not in registry.load("demo").fetch_tickers()
    assert registry.load("demo_hist").fetch_tickers() == ["BBB GY"]


def test_universes_carry_freshness(client):
    u = client.get("/api/universes").json()[0]
    assert u["freshness"]["state"] in {"sans_historique", "hors_cadence", "attendu", "en_retard"}


def test_tonight_route(client):
    d = client.get("/api/v2/tonight").json()
    assert {"now", "date", "universes", "reads", "observed"} <= set(d)
