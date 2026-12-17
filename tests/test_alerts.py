# tests/test_alerts.py
import datetime as dt

import numpy as np
import pandas as pd
import pytest

from dl import alerts, manifests, registry
from dl.registry import ops
from dl.store import writer

TODAY = dt.date(2026, 12, 3)


def _setup(share, px=None, extra=None):
    registry.save(ops.create("u", ["AAA FP", "BBB GY", "CCC NA"], date="2025-01-02"), None)
    idx = pd.bdate_range(end="2026-12-03", periods=90)
    rng = np.random.default_rng(0)
    base = px if px is not None else pd.DataFrame(
        {t: 100 * np.exp(np.cumsum(rng.normal(0, 0.01, 90))) for t in ("AAA FP", "BBB GY", "CCC NA")}, index=idx)
    writer.upsert_long("u", "raw", "price", base)
    for f, df in (extra or {}).items():
        writer.upsert_long("u", "raw", f, df)
    return base


def _manifest(missing=None, field="price"):
    m = manifests.RunManifest(universe="u", profile="default")
    m.per_field = {field: manifests.FieldReport(bbg_field="PX_LAST", n_returned=3, missing=missing or [])}
    m.finish()
    return m


def test_absent_after_three_passes(share):
    _setup(share)
    for _ in range(3):
        manifests.write(_manifest(["CCC NA"]))
    found = alerts.find("u", manifests.latest("u"), {}, TODAY)
    a = [x for x in found if x["type"] == "absent"]
    assert len(a) == 1 and a[0]["tickers"] == ["CCC NA"] and a[0]["gravite"] == "crit" and "3 passes" in a[0]["titre"]


def test_absent_not_before_three(share):
    _setup(share)
    manifests.write(_manifest(["CCC NA"]))
    manifests.write(_manifest(["CCC NA"]))
    assert not [x for x in alerts.find("u", manifests.latest("u"), {}, TODAY) if x["type"] == "absent"]


def test_frozen_jump_and_empty(share):
    px = _setup(share)
    px = px.copy()
    px.iloc[-6:, 0] = px.iloc[-7, 0]                       # AAA FP figé 6 jours
    px.iloc[-1, 1] = px.iloc[-2, 1] * 0.6                  # BBB GY -40 %
    writer.upsert_long("u", "raw", "price", px)
    empty = pd.DataFrame({"AAA FP": [1.0]}, index=pd.DatetimeIndex(["2026-09-01"]))
    writer.upsert_long("u", "raw", "EPS", empty)
    found = {(x["type"], tuple(x["tickers"])) for x in alerts.find("u", {"per_field": {}}, {}, TODAY)}
    assert ("fige", ("AAA FP",)) in found and ("saut", ("BBB GY",)) in found and ("vide", ()) in found
    # champ sorti de la collecte (absent du relevé de la passe) : pas d'alerte vide
    only_price = alerts.find("u", {"per_field": {"price": {}}}, {}, TODAY)
    assert not [x for x in only_price if x["type"] == "vide"]


def test_long_frozen_and_stale_universe_are_not_alerts(share):
    px = _setup(share).copy()
    px.iloc[-40:, 0] = px.iloc[-41, 0]                     # figé depuis 40 jours : délisté, état connu
    writer.upsert_long("u", "raw", "price", px)
    late = dt.date(2027, 3, 1)                             # univers pas passé depuis 3 mois : en retard, pas vide
    types = {x["type"] for x in alerts.find("u", {"per_field": {}}, {}, late)}
    assert "fige" not in types and "vide" not in types


def test_absent_ignores_tickers_that_never_had_the_field(share):
    _setup(share)
    for _ in range(3):
        manifests.write(_manifest(["ZZZ NEVER"]))
    assert not [x for x in alerts.find("u", manifests.latest("u"), {}, TODAY) if x["type"] == "absent"]


def test_frozen_skipped_when_stale_tail_off(share):
    px = _setup(share).copy()
    px.iloc[-6:, 0] = px.iloc[-7, 0]
    writer.upsert_long("u", "raw", "price", px)
    cfg = {"universe_overrides": {"u": {"stale_tail": False}}}
    assert not [x for x in alerts.find("u", {"per_field": {}}, cfg, TODAY) if x["type"] == "fige"]


def test_currency_change(share):
    _setup(share)
    writer.write_refdata("u", pd.DataFrame({"currency": ["EUR"]}, index=["AAA FP"]))
    alerts.check_after_pass("u", {"per_field": {}}, {})
    writer.write_refdata("u", pd.DataFrame({"currency": ["USD"]}, index=["AAA FP"]))
    out = alerts.check_after_pass("u", {"per_field": {}}, {})
    dev = [a for a in out["alerts"].values() if a["type"] == "devise"]
    assert dev and "EUR → USD" in dev[0]["detail"]


def test_workbook_checks():
    found = alerts._xlsx_alerts("u", {"rewritten": True, "path": "x.xlsx", "layout_changed": {"ajoutees": ["NEW"], "retirees": [], "ordre": False}})
    assert {a["type"] for a in found} == {"classeur_reecrit", "disposition"}


def test_update_close_ack_reopen(share):
    a = {"id": "fige:u:price", "universe": "u", "type": "fige", "gravite": "warn", "titre": "t", "detail": "d1", "tickers": ["A"]}
    s = alerts.update("u", [a])
    assert s["alerts"][a["id"]]["statut"] == "ouverte" and s["alerts"][a["id"]]["n_passes"] == 1
    alerts.ack("u", a["id"])
    s = alerts.update("u", [a])
    assert s["alerts"][a["id"]]["statut"] == "acquittee" and s["alerts"][a["id"]]["n_passes"] == 2
    s = alerts.update("u", [{**a, "detail": "d2"}])
    assert s["alerts"][a["id"]]["statut"] == "ouverte"                     # détail changé : rouverte
    s = alerts.update("u", [])
    assert s["alerts"][a["id"]]["statut"] == "close"
    with pytest.raises(KeyError):
        alerts.ack("u", "nope")


def test_check_never_raises(share, monkeypatch):
    monkeypatch.setattr(alerts, "find", lambda *a, **k: 1 / 0)
    assert alerts.check_after_pass("u", {}, {}) == {"alerts": {}, "currencies": {}}
