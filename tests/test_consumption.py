import datetime as dt
import json

import pandas as pd
import pytest
import yaml

from dl import consumption as cs
from dl import catalog, manifests, paths, registry
from dl.registry import ops
from dl.store import writer

CFG = {"bloomberg": {"ticker_suffix": " Equity"}, "universes": {"available": []}, "benchmarks": {},
       "universe_overrides": {"mix": {"ticker_suffix": "", "fx_layer": False}}}


@pytest.fixture
def grid():
    return cs.Grid(default=1, exact={"PX_LAST": 1, "IS_EPS": 3, "BEST_PE_RATIO": 4},
                   patterns=[("*_IMPVOL_*%MNY_DF", 8), ("BEST_*", 4)],
                   reconstruction={"refdata_full_rerequest": [], "snapshot_since": {},
                                   "excluded_universes": ["fund_data"]})


def make(name, tickers, created="2026-09-01T00:00:00+00:00", **kw):
    """Univers créé à la date ``created`` (changeset de création antidaté : le référentiel complet n'est compté
    qu'à la première passe d'un univers créé pendant la période couverte)."""
    u = registry.save(ops.create(name, tickers, date="2026-09-01", **kw), None, [{"op": "create", "tickers": tickers}])
    for f in paths.events_dir(name).glob("*.json"):
        cs_ = json.loads(f.read_text())
        if not cs_["rev_from"]:
            f.write_text(json.dumps({**cs_, "ts": created}))
    return u


def run(universe, when, fields, rev=None, n=None, profile="default", source="registry"):
    u = registry.load(universe) if registry.exists(universe) else None
    m = manifests.RunManifest(universe=universe, profile=profile, started_at=when, ticker_source=source,
                              registry_rev=rev if rev is not None else (u.rev if u else None))
    m.n_requested = n if n is not None else len(u.fetch_tickers()) if u else 0
    m.per_field = {f.lower(): manifests.FieldReport(bbg_field=f) for f in fields}
    manifests.write(m)
    return m


def month(rep, mo):
    return next(m for m in rep["months"] if m["month"] == mo)


def report(grid, config=CFG, today=dt.date(2026, 11, 20), months=3):
    return cs.monthly(config, months=months, today=today, grid=grid)


def test_couple_compte_une_fois_par_mois(share, grid):
    make("aaa", ["A1 FP", "A2 FP"])
    run("aaa", "2026-10-05T17:00:00+00:00", ["PX_LAST", "IS_EPS"])
    run("aaa", "2026-10-06T17:00:00+00:00", ["PX_LAST", "IS_EPS"])
    run("aaa", "2026-11-03T17:00:00+00:00", ["PX_LAST"])
    rep = report(grid)
    oc, no = month(rep, "2026-10"), month(rep, "2026-11")
    assert (oc["baseline"], oc["estimate"]) == (4, 2 * 1 + 2 * 3)      # deux passes, quatre couples
    assert oc["ratio"] == 2.0 and oc["n_runs"] == 2
    assert (no["baseline"], no["estimate"]) == (2, 2)                  # remise à zéro le mois suivant
    hist = {c["component"]: c for c in oc["by_component"]}["historique"]
    assert hist["tuples"] == 4
    assert rep["n_mismatches"] == 0


def test_dedoublonnage_entre_univers(share, grid):
    make("aaa", ["A1 FP", "SH US"])
    make("bbb", ["SH US", "B1 GY"])
    run("aaa", "2026-11-02T17:00:00+00:00", ["PX_LAST"])
    run("bbb", "2026-11-02T18:00:00+00:00", ["PX_LAST"])
    m = month(report(grid), "2026-11")
    assert m["baseline"] == 3 + 1                                       # + EURUSD Curncy (change de SH US), une fois
    by_u = {u["universe"]: u for u in m["by_universe"]}
    assert (by_u["aaa"]["tuples"], by_u["aaa"]["shared"], by_u["aaa"]["estimate"]) == (3, 0, 3)
    assert (by_u["bbb"]["tuples"], by_u["bbb"]["shared"], by_u["bbb"]["estimate"]) == (3, 2, 1)


def test_grille_exacte_motif_et_defaut(grid):
    assert grid.cost("PX_LAST") == (1, True)
    assert grid.cost("BEST_PE_RATIO") == (4, True)                   # exact avant motif
    assert grid.cost("BEST_SALES") == (4, True)
    assert grid.cost("3MTH_IMPVOL_97.5%MNY_DF") == (8, True)
    assert grid.cost("VOLUME_AVG_30D") == (1, False)


def test_champ_inconnu_liste_sans_cout(share, grid):
    make("aaa", ["A1 FP"])
    run("aaa", "2026-11-02T17:00:00+00:00", ["VOLUME_AVG_30D", "12MTH_IMPVOL_90.0%MNY_DF"])
    rep = report(grid)
    m = month(rep, "2026-11")
    assert m["estimate"] == 1 + 8
    assert rep["unpriced_fields"] == ["VOLUME_AVG_30D"]
    assert {f["field"]: f["priced"] for f in m["by_field"]} == {"12MTH_IMPVOL_90.0%MNY_DF": True, "VOLUME_AVG_30D": False}


def test_registre_reconstitue_a_la_rev_de_la_passe(share, grid):
    u = make("aaa", ["A1 FP", "A2 FP", "A3 FP"])
    run("aaa", "2026-11-02T17:00:00+00:00", ["PX_LAST"])               # rev 1 : A1 A2 A3
    u, o = ops.add(u, ["A4 FP"], date="2026-11-03")
    u = registry.save(u, u.rev, o)
    u, o = ops.remove(u, "A1 FP")
    u = registry.save(u, u.rev, o)
    u, o = ops.toggle_fetch(u, False, "A2 FP")
    registry.save(u, u.rev, o)
    h = cs.RegistryHistory("aaa")
    assert h.fetch_set(1) == {"A1 FP", "A2 FP", "A3 FP"}
    assert h.fetch_set(2) == {"A1 FP", "A2 FP", "A3 FP", "A4 FP"}
    assert h.fetch_set(4) == {"A3 FP", "A4 FP"}
    assert h.fetch_set(9) is None
    m = month(report(grid), "2026-11")
    tickers = {f["field"]: f["tuples"] for f in m["by_field"]}
    assert tickers["PX_LAST"] == 3


def test_fetch_coupe_sur_tout_univers(share, grid):
    u = make("aaa", ["A1 FP"])
    u, o = ops.toggle_fetch(u, False)
    registry.save(u, u.rev, o)
    h = cs.RegistryHistory("aaa")
    assert h.fetch_set(1) == {"A1 FP"} and h.fetch_set(2) == frozenset()


def test_ecart_n_requested_signale(share, grid):
    make("aaa", ["A1 FP", "A2 FP"])
    run("aaa", "2026-11-02T17:00:00+00:00", ["PX_LAST"], n=5)
    rep = report(grid)
    assert rep["n_mismatches"] == 1
    assert rep["mismatches"][0] | {} == {**rep["mismatches"][0], "n_requested": 5, "reconstitue": 2}


def test_liste_hors_registre_en_couples_anonymes(share, grid):
    make("aaa", ["A1 FP"])
    run("aaa", "2026-11-02T17:00:00+00:00", ["PX_LAST"], n=4, source="csv")
    run("aaa", "2026-11-03T17:00:00+00:00", ["PX_LAST"], n=4, source="csv")
    rep = report(grid)
    assert month(rep, "2026-11")["baseline"] == 4 and len(rep["anonymous"]) == 2


def test_univers_hors_bloomberg_et_releves_illisibles_ecartes(share, grid):
    make("aaa", ["A1 FP"])
    run("aaa", "2026-11-02T17:00:00+00:00", ["PX_LAST"])
    run("fund_data", "2026-11-02T19:00:00+00:00", ["FUNDS_API"], n=3, profile="funds_api")
    run("other", "2026-11-02T19:00:00+00:00", ["FUNDS_API"], n=3, profile="funds_api")
    bad = paths.runs_dir("aaa") / "20261102T000000Z_bad_default.json"
    bad.write_text("{pas du json")
    rep = report(grid)
    assert month(rep, "2026-11")["baseline"] == 1
    assert rep["unreadable"] == 1 and rep["n_manifests"] == 1


def test_referentiel_nouvel_entrant_et_re_demande_complete(share, grid):
    make("old", ["O1 FP"])
    run("old", "2026-09-25T17:00:00+00:00", ["PX_LAST"])                # début de la période couverte
    u = make("aaa", ["A1 FP", "A2 FP"], created="2026-09-30T10:00:00+00:00")
    run("aaa", "2026-10-01T17:00:00+00:00", ["PX_LAST"])                # univers créé pendant la période : tout
    u, o = ops.add(u, ["A3 FP"], date="2026-10-10")
    registry.save(u, u.rev, o)
    run("aaa", "2026-10-10T17:00:00+00:00", ["PX_LAST"])                # A3 seul
    run("aaa", "2026-11-05T17:00:00+00:00", ["PX_LAST"])                # rien de neuf
    grid.reconstruction["refdata_full_rerequest"] = ["2026-11-04"]
    run("aaa", "2026-11-06T17:00:00+00:00", ["PX_LAST"])
    rep = report(grid)
    ref = lambda mo: {c["component"]: c for c in month(rep, mo)["by_component"]}["referentiel"]["tuples"]
    assert ref("2026-10") == 3 * len(cs.REF_FIELDS)
    assert ref("2026-11") == 3 * len(cs.REF_FIELDS)                    # re-demande complète du 04/11 (old n'a pas tourné)


def test_change_depuis_les_devises_du_referentiel(share, grid):
    make("aaa", ["A1 FP", "A2 LN", "A3 US"])
    writer.write_refdata("aaa", pd.DataFrame({"currency": ["EUR", "GBp", "USD"], "name": ["a", "b", "c"],
                                              "sector": ["x", "y", "z"]}, index=["A1 FP", "A2 LN", "A3 US"]))
    make("mix", ["SPX Index", "EURUSD Curncy"], ticker_suffix="")
    run("aaa", "2026-11-02T17:00:00+00:00", ["PX_LAST"])
    run("mix", "2026-11-02T18:00:00+00:00", ["PX_LAST"])
    m = month(report(grid), "2026-11")
    comp = {c["component"]: c for c in m["by_component"]}
    assert comp["change"]["tuples"] == 2                                # EURGBP, EURUSD ; mix sans couche fx
    # EURUSD Curncy du change et de l'univers mix : un seul couple
    assert m["baseline"] == 3 + 2 + 2 - 1


def test_instantane_apres_sa_mise_en_service(share, grid):
    make("aaa", ["A1 FP", "A2 FP"])
    config = {**CFG, "universe_overrides": {"aaa": {"fx_layer": False, "snapshot_fields": {"pe": "PE_RATIO"}}}}
    grid.reconstruction["snapshot_since"] = {"aaa": "2026-11-10"}
    run("aaa", "2026-11-05T17:00:00+00:00", ["PX_LAST"])
    assert {c["component"]: c for c in month(report(grid, config), "2026-11")["by_component"]}["instantane"]["tuples"] == 0
    run("aaa", "2026-11-12T17:00:00+00:00", ["PX_LAST"])
    assert {c["component"]: c for c in month(report(grid, config), "2026-11")["by_component"]}["instantane"]["tuples"] == 2


def test_suffixe_et_indice_de_reference(share, grid):
    make("aaa", ["A1 FP"])
    config = {**CFG, "benchmarks": {"aaa": "AAA Index"}}
    run("aaa", "2026-11-02T17:00:00+00:00", ["PX_LAST", "IS_EPS"])
    rep = report(grid, config)
    m = month(rep, "2026-11")
    assert m["baseline"] == 4                                           # A1 FP Equity et AAA Index, deux champs


def test_a_date_et_heure_de_paris(share, grid):
    make("aaa", ["A1 FP"])
    make("bbb", ["B1 FP"])
    run("aaa", "2026-10-31T23:30:00+00:00", ["PX_LAST"])                # 1er novembre à Paris
    run("bbb", "2026-10-25T10:00:00+00:00", ["PX_LAST"])
    rep = report(grid, today=dt.date(2026, 11, 20))
    oc, no = month(rep, "2026-10"), month(rep, "2026-11")
    assert oc["baseline"] == 1 and no["baseline"] == 1
    assert oc["to_date"] == {"day": 20, "baseline": 0, "estimate": 0}   # le 25/10 est après le 20
    assert no["current"] and not oc["current"]


def test_requetes_de_composition(share, grid):
    from dl import requests_queue as rq
    r = rq.submit("index_members", "aaa", {"index": "AAA Index"})
    d = paths.requests_dir() / "pending" / f"{r['id']}.json"
    data = json.loads(d.read_text())
    data["claimed_at"] = "2026-11-02T08:00:00+00:00"
    (paths.requests_dir() / "done").mkdir(parents=True, exist_ok=True)
    (paths.requests_dir() / "done" / d.name).write_text(json.dumps(data))
    d.unlink()
    m = month(report(grid), "2026-11")
    assert {c["component"]: c for c in m["by_component"]}["requetes"]["tuples"] == 1
    assert m["by_field"][0]["field"] == "INDX_MEMBERS"


def test_ref_fields_egaux_au_loader():
    import bloomberg_loader
    assert cs.REF_FIELDS == tuple(bloomberg_loader.REF_FIELDS)


def test_grille_du_depot_et_instantanes_declares():
    g = cs.load_grid()
    assert g.cost("PX_LAST") == (1, True) and g.cost("30DAY_IMPVOL_100.0%MNY_DF") == (8, True)
    assert g.cost("SL_UTILIZATION") == (10, True) and g.cost("BEST_EPS") == (4, True)
    config = yaml.safe_load(cs.CONFIG_FILE.read_text(encoding="utf-8"))
    declared = {u for u, ov in config["universe_overrides"].items() if (ov or {}).get("snapshot_fields")}
    assert declared <= set(g.reconstruction["snapshot_since"]), declared - set(g.reconstruction["snapshot_since"])
    for f in {f for ov in config["universe_overrides"].values() for f in ((ov or {}).get("fields") or {}).values()}:
        if f not in catalog.NOT_BLOOMBERG:
            assert g.cost(f)[1], f"{f} sans coût dans config/field_costs.yaml"
