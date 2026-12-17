import pandas as pd
import pytest

from dl import registry, tickers as tk
from dl.registry import events, ops, pit
from dl.registry.model import RegistryError, Universe


def _u(tickers=("AAA FP", "BBB GY", "ROG SE"), date="2025-01-02"):
    return ops.create("demo", list(tickers), date=date)


def test_create_and_roundtrip():
    u = _u()
    assert u.active_tickers() == ["AAA FP", "BBB GY", "ROG SE"]
    assert Universe.from_dict(u.to_dict()) == u
    with pytest.raises(RegistryError):
        ops.create("Bad Name", [])


def test_deprecate_keeps_member_and_fetch():
    u, o = ops.deprecate(_u(), "BBB GY", "2025-06-30", "index")
    assert u.deprecated_tickers() == ["BBB GY"]
    assert "BBB GY" in u.fetch_tickers()          # sortant toujours extrait
    assert o[0]["op"] == "deprecate"
    with pytest.raises(RegistryError):
        ops.deprecate(u, "BBB GY")


def test_fetch_switches():
    u, _ = ops.toggle_fetch(_u(), False, "AAA FP")
    assert u.fetch_tickers() == ["BBB GY", "ROG SE"]
    u, _ = ops.toggle_fetch(u, False)
    assert u.fetch_tickers() == []


def test_reentry_creates_second_period():
    u, _ = ops.deprecate(_u(), "AAA FP", "2025-03-01")
    u, _ = ops.toggle_fetch(u, False, "AAA FP")   # sortant coupe
    u, o = ops.add(u, ["AAA FP"], "2025-09-01")
    assert o[0]["op"] == "reactivate"
    assert [(p.entry, p.exit) for p in u.member("AAA FP").periods] == [
        ("2025-01-02", "2025-03-01"), ("2025-09-01", None)]
    assert "AAA FP" in u.fetch_tickers()          # re-entree : extraction rallumee
    u.validate()


def test_apply_index_diff_and_guardrail():
    u, o = ops.apply_index_diff(_u(), ["AAA FP", "ROG SE", "CCC NA"], "2025-07-01")
    assert u.active_tickers() == ["AAA FP", "ROG SE", "CCC NA"]
    assert u.deprecated_tickers() == ["BBB GY"]
    assert {x["op"] for x in o} == {"add", "deprecate"}
    with pytest.raises(RegistryError, match="Garde-fou"):
        ops.apply_index_diff(_u(), ["AAA FP"])


def test_rename_link_and_candidates():
    u, _ = ops.apply_index_diff(_u(), ["AAA FP", "BBB GY", "ROP SE"], "2025-07-01")
    assert {"from": "ROG SE", "to": "ROP SE"}.items() <= ops.rename_candidates(u)[0].items()
    u, _ = ops.link_rename(u, "ROG SE", "ROP SE")
    assert u.member("ROP SE").predecessor == "ROG SE"
    assert ops.rename_candidates(u) == []
    with pytest.raises(RegistryError):
        ops.link_rename(u, "ROG SE", "AAA FP")
    u, _ = ops.remove(u, "ROG SE")
    assert u.member("ROP SE").predecessor is None


def test_ops_are_pure():
    u = _u()
    before = u.to_dict()
    ops.deprecate(u, "AAA FP")
    ops.add(u, ["ZZZ FP"])
    assert u.to_dict() == before


def test_combine_clone_filter():
    a, b = _u(), ops.create("other", ["AAA FP", "DDD FP"])
    assert ops.combine("c1", [a, b]).active_tickers() == ["AAA FP", "BBB GY", "ROG SE", "DDD FP"]
    assert ops.combine("c2", [a, b], "intersection").active_tickers() == ["AAA FP"]
    assert ops.combine("c3", [a, b], "difference").active_tickers() == ["BBB GY", "ROG SE"]
    assert ops.filter_("f1", a, exchanges=["FP"]).active_tickers() == ["AAA FP"]
    dep, _ = ops.deprecate(a, "BBB GY", "2025-05-01")
    c = ops.clone("cl", dep)
    assert c.rev == 0 and c.deprecated_tickers() == ["BBB GY"]
    mixed = ops.create("mixed", ["SX5E Index"], ticker_suffix="")
    with pytest.raises(RegistryError):
        ops.combine("c4", [a, mixed])


def test_repo_save_load_rev_conflict_and_events(share):
    u = registry.save(_u(), None, [{"op": "create"}], actor="test", source="migration")
    assert u.rev == 1 and registry.list_universes() == ["demo"]
    loaded = registry.load("demo")
    assert loaded == u
    u2, o = ops.deprecate(loaded, "AAA FP", "2025-02-01")
    registry.save(u2, 1, o)
    with pytest.raises(registry.RevConflict):      # deuxieme onglet, rev perimee
        registry.save(u2, 1, o)
    with pytest.raises(registry.RevConflict):      # creation d'un univers deja existant
        registry.save(_u(), None)
    cs = events.list_changesets("demo")
    assert [c["rev_to"] for c in cs] == [2, 1] and cs[0]["ops"][0]["ticker"] == "AAA FP"


def test_pit_mask_null_entry_reentry_and_splice():
    idx = pd.bdate_range("2025-01-01", "2025-12-31")
    u = ops.create("demo", ["AAA FP", "ROG SE"], date=None, entry_source="seed")
    for m in u.members:
        m.periods[0].entry = None
    u, _ = ops.deprecate(u, "AAA FP", "2025-03-03")
    u, _ = ops.add(u, ["AAA FP"], "2025-09-01")
    u, _ = ops.apply_index_diff(u, ["AAA FP", "ROP SE"], "2025-07-01")
    u, _ = ops.link_rename(u, "ROG SE", "ROP SE")

    mask = pit.membership_mask(u, idx, first_valid={"AAA FP": pd.Timestamp("2025-02-03")})
    assert list(mask.columns) == ["AAA FP", "ROP SE"]            # predecesseur recolle
    a = mask["AAA FP"]
    assert not a["2025-01-31"] and a["2025-02-03"] and a["2025-02-28"]
    assert not a["2025-03-03"] and not a["2025-08-29"] and a["2025-09-01"]
    assert mask["ROP SE"].all()                                   # membre continu malgre le renommage

    raw = pit.membership_mask(u, idx, splice_renames=False)
    assert raw["ROG SE"]["2025-06-30"] and not raw["ROG SE"]["2025-07-01"]
    assert not raw["ROP SE"]["2025-06-30"] and raw["ROP SE"]["2025-07-01"]
    assert pit.count_series(u, idx).loc["2025-07-01"] == 1       # AAA dehors, ROP dedans


def test_guardrail_also_catches_unrelated_membership():
    u = ops.create("credit", ["GTEUR2Y Govt", "ESTR Index"], ticker_suffix="")
    bonds = [f"BOND{i} Corp" for i in range(300)]          # plus gros, mais aucun rapport
    with pytest.raises(RegistryError, match="Garde-fou"):
        ops.apply_index_diff(u, bonds)
    assert ops.apply_index_diff(u, bonds, force=True)[0].deprecated_tickers() == ["GTEUR2Y Govt", "ESTR Index"]


def test_descriptions_catalogue_shared_across_universes_and_seed(share, tmp_path):
    from dl import descriptions

    eq = ops.create("eq", ["MC FP"])                              # suffixe " Equity"
    mixed = ops.create("mixed", ["MC FP Equity", "SPX Index"], ticker_suffix="")
    assert descriptions.set_many({"MC FP Equity": "  LVMH :  luxe ", "SPX Index": "S&P 500"}) == ["MC FP Equity", "SPX Index"]
    assert descriptions.for_universe(eq) == {"MC FP": "LVMH : luxe"}        # meme ticker, meme texte
    assert descriptions.for_universe(mixed) == {"MC FP Equity": "LVMH : luxe", "SPX Index": "S&P 500"}
    assert descriptions.set_many({"SPX Index": ""}) == ["SPX Index"] and "SPX Index" not in descriptions.load()

    seed = tmp_path / "seed.yaml"
    seed.write_text('MC FP Equity: "texte du depot"\nVIX Index: "VIX"\n', encoding="utf-8")
    assert descriptions.seed(dry_run=True, path=seed) == ["VIX Index"]
    assert descriptions.seed(path=seed) == ["VIX Index"]                    # la saisie manuelle est gardee
    assert descriptions.seed(overwrite=True, path=seed) == []               # ... meme avec --overwrite
    seed.write_text('VIX Index: "VIX (Cboe)"\n', encoding="utf-8")
    assert descriptions.seed(path=seed) == [] and descriptions.seed(overwrite=True, path=seed) == ["VIX Index"]
    assert descriptions.load() == {"MC FP Equity": "LVMH : luxe", "VIX Index": "VIX (Cboe)"}
    assert registry.list_universes() == []                                  # le catalogue n'est pas un univers


def test_seed_file_is_valid():
    from dl import descriptions

    items = descriptions.read_seed()
    assert len(items) > 200 and all(d.strip() and len(d) <= descriptions.MAX_LEN for d in items.values())
    assert all(t.rsplit(" ", 1)[-1] in tk.YELLOW_KEYS for t in items)


# -- identite : nom, description, etiquettes ----------------------------------

def test_vocabulaire_charge_et_valide():
    from dl import labels
    vocab = labels.load()
    assert vocab["house_funds"] and vocab["actions"]
    assert labels.check(["actions", "indices"], vocab) == ["actions", "indices"]
    with pytest.raises(RegistryError, match="inconnue"):
        labels.check(["pas_une_etiquette"], vocab)
    with pytest.raises(RegistryError, match="double"):
        labels.check(["actions", "actions"], vocab)


def test_ancien_json_avec_label_relu_en_name():
    u = Universe.from_dict({"universe": "sxxr", "label": "STOXX 600", "members": []})
    assert u.id == "sxxr" and u.name == "STOXX 600" and u.label == "STOXX 600"
    assert u.description == "" and u.labels == []


def test_to_dict_ecrit_name_et_label_pour_l_ancien_code():
    u = Universe(universe="sxxr", name="STOXX 600", description="Actions Europe", labels=["actions"])
    d = u.to_dict()
    assert d["name"] == d["label"] == "STOXX 600"
    assert d["description"] == "Actions Europe" and d["labels"] == ["actions"]
    assert Universe.from_dict(d).name == "STOXX 600"


def test_label_reste_un_alias_modifiable():
    u = Universe(universe="x")
    u.label = "Nouveau"
    assert u.name == "Nouveau"


def test_validate_refuse_etiquette_inconnue_et_description_trop_longue():
    with pytest.raises(RegistryError):
        Universe(universe="x", labels=["inconnue"]).validate()
    with pytest.raises(RegistryError, match="500"):
        Universe(universe="x", description="a" * 501).validate()
    Universe(universe="x", labels=["actions", "esg"], description="ok").validate()


def test_set_meta_pure_et_journalisee():
    u = Universe(universe="x", name="X")
    v, o = ops.set_meta(u, name="Nouveau", labels=["actions"])
    assert u.name == "X" and v.name == "Nouveau" and v.labels == ["actions"] and v.description == ""
    assert o == [{"op": "meta", "name": "Nouveau", "labels": ["actions"]}]
    with pytest.raises(RegistryError):
        ops.set_meta(u, labels=["inconnue"])


def test_fetch_bloomberg_refuse_pour_un_univers_hors_bloomberg():
    u = Universe(universe="fund_data", source={"type": "funds_api"}, fetch_enabled=False,
                 members=[ops.Member(ticker="FUND_A", fetch=False, periods=[ops.Period(entry="2026-01-02")])])
    assert not u.bloomberg and Universe(universe="x").bloomberg and Universe(universe="y", source={"type": "bbg_index"}).bloomberg
    with pytest.raises(RegistryError, match="hors Bloomberg"):
        ops.toggle_fetch(u, True)
    with pytest.raises(RegistryError, match="hors Bloomberg"):
        ops.toggle_fetch(u, True, "FUND_A")
    v, _ = ops.toggle_fetch(u, False)          # couper reste permis
    assert not v.fetch_enabled


def _hist(src="demo"):
    return ops.create("demo_hist", [], kind="derived", derived_from={"how": "sortants", "universes": [src]})


def test_sync_sortants_moves_exits_and_back_in():
    src, _ = ops.deprecate(_u(), "BBB GY", "2025-06-30", "index")
    src, o_src, dst, o_dst = ops.sync_sortants(src, _hist())
    assert src.fetch_tickers() == ["AAA FP", "ROG SE"] and "BBB GY" in src.deprecated_tickers()   # PIT garde
    assert dst.fetch_tickers() == ["BBB GY"]
    assert [(p.entry, p.exit) for p in dst.member("BBB GY").periods] == [("2025-01-02", "2025-06-30")]
    assert [o["op"] for o in o_src] == ["fetch"] and [o["op"] for o in o_dst] == ["add_sortant"]
    # idempotent
    assert ops.sync_sortants(src, dst)[1] == [] and ops.sync_sortants(src, dst)[3] == []
    # retour dans l'indice : extrait par src, plus par dst (reste liste)
    src, _ = ops.add(src, ["BBB GY"], "2025-12-01", "index")
    src, o_src, dst, o_dst = ops.sync_sortants(src, dst)
    assert "BBB GY" in src.fetch_tickers() and dst.fetch_tickers() == []
    assert {o["op"] for o in o_dst} == {"fetch", "history"}
    assert len(dst.member("BBB GY").periods) == 2


def test_sync_sortants_refuses_unrelated_universe():
    with pytest.raises(RegistryError):
        ops.sync_sortants(_u(), _hist("autre"))
