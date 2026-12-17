import json

import pandas as pd
import pytest
import yaml

import bloomberg_loader as bl


@pytest.fixture
def cfg_path(tmp_path, share):
    cfg = {
        "parameters": {"start_date": "2025-01-01", "period": "D"},
        "paths": {"output_xlsx": str(tmp_path / "out" / "MKT_data_{universe}_static.xlsx")},
        "bloomberg": {"batch_size": 2, "ticker_suffix": " Equity", "bdh_options": {}},
        "fields": {"price": "PX_LAST", "EPS": "IS_EPS"},
        "universes": {"default": "sx5e", "available": ["sx5e"]},
        "benchmarks": {"sx5e": "SX5E Index"},
    }
    p = tmp_path / "cfg.yaml"
    p.write_text(yaml.safe_dump(cfg))
    return p


def _loader(cfg_path, fake_blp, **kw):
    return bl.BloombergLoader(
        str(cfg_path), universe="sx5e", end_date_override="2025-03-31", blp_module=fake_blp, **kw
    )


def _latest(share):
    return json.loads((share / "univers" / "runs" / "sx5e" / "latest_default.json").read_text())


def test_full_run_writes_xlsx_atomically_and_manifest(cfg_path, fake_blp, share, tmp_path):
    loader = _loader(cfg_path, fake_blp)
    loader.run()
    out = tmp_path / "out" / "MKT_data_sx5e_static.xlsx"
    assert [f.name for f in out.parent.iterdir()] == [out.name]
    price = pd.read_excel(out, sheet_name="price", index_col=0)
    assert price.shape[1] == len(loader.tickers)
    assert "benchmark" in pd.ExcelFile(out).sheet_names
    m = _latest(share)
    assert m["status"] == "ok" and m["n_requested"] == len(loader.tickers)
    assert m["per_field"]["price"]["n_returned"] == len(loader.tickers)
    assert m["xlsx"]["bytes"] > 0


def test_manifest_records_failed_and_silently_missing(cfg_path, fake_blp, share):
    loader = _loader(cfg_path, fake_blp)
    t = [x + " Equity" for x in loader.tickers]
    fake_blp.raise_for = {t[0]}     # batch en echec -> fallback par ticker -> failed
    fake_blp.silent_drop = {t[2]}   # absent de la reponse, sans erreur -> missing
    loader.run()
    rep = _latest(share)["per_field"]["price"]
    assert rep["failed"] == [t[0]]
    assert rep["missing"] == [t[2]]
    assert rep["fallback_batches"] == 1
    assert _latest(share)["status"] == "partial"


def test_dry_run_writes_nothing(cfg_path, fake_blp, share, tmp_path):
    _loader(cfg_path, fake_blp, dry_run=True).run()
    assert not (tmp_path / "out").exists()
    assert not (share / "univers").exists()
    assert fake_blp.calls == []


def test_loader_reads_registry_and_honours_fetch_switches(cfg_path, fake_blp, share):
    from dl import registry
    from dl.registry import ops

    u = ops.create("sx5e", ["AAA FP", "BBB GY", "CCC NA", "DDD IM"], date="2025-01-02")
    u, _ = ops.deprecate(u, "BBB GY", "2025-02-03", "index")     # sortant : toujours extrait
    u, _ = ops.deprecate(u, "CCC NA", "2025-02-03", "index")
    u, _ = ops.toggle_fetch(u, False, "CCC NA")                   # sortant coupe
    u, _ = ops.toggle_fetch(u, False, "DDD IM")                   # actif coupe
    registry.save(u, None)

    loader = _loader(cfg_path, fake_blp)
    assert loader.tickers == ["AAA FP", "BBB GY"]
    loader.run()
    asked = {t for t in fake_blp.requested_tickers() if t.endswith(" Equity")}
    assert asked == {"AAA FP Equity", "BBB GY Equity"}
    m = _latest(share)
    assert m["ticker_source"] == "registry" and m["registry_rev"] == 1
    # le xlsx reste l'univers tradable des strategies MKT : pas de deprecated dedans,
    # mais l'actif au fetch coupe garde sa colonne (vide)
    out = cfg_path.parent / "out" / "MKT_data_sx5e_static.xlsx"
    assert list(pd.read_excel(out, sheet_name="price", index_col=0).columns) == ["AAA FP", "DDD IM"]


def test_universe_fetch_disabled_refuses_to_run(cfg_path, fake_blp, share):
    from dl import registry
    from dl.registry import ops

    u, _ = ops.toggle_fetch(ops.create("sx5e", ["AAA FP"]), False)
    registry.save(u, None)
    with pytest.raises(ValueError, match="disabled"):
        _loader(cfg_path, fake_blp)


def test_registry_only_universe_needs_no_yaml(cfg_path, fake_blp, share):
    from dl import registry
    from dl.registry import ops

    registry.save(ops.create("mon_panier", ["SX5E Index", "MC FP Equity"], ticker_suffix=""), None)
    loader = bl.BloombergLoader(str(cfg_path), universe="mon_panier",
                                     end_date_override="2025-03-31", blp_module=fake_blp)
    assert loader.ticker_suffix == "" and loader.tickers == ["SX5E Index", "MC FP Equity"]


@pytest.fixture
def store_cfg(cfg_path):
    cfg = yaml.safe_load(cfg_path.read_text())
    cfg["store"] = {"enabled": True, "xlsx_from_store": True, "currency_fields": ["price", "EPS"]}
    cfg_path.write_text(yaml.safe_dump(cfg))
    return cfg_path


def test_store_run_layers_fx_refdata_and_joiner_backfill(store_cfg, fake_blp, share, tmp_path, monkeypatch):
    from dl import registry, store
    from dl.registry import ops

    fake_blp.refdata = {"AAA FP Equity": {"CRNCY": "EUR"}, "BBB LN Equity": {"CRNCY": "GBp"},
                        "NEW US Equity": {"CRNCY": "USD"}}
    registry.save(ops.create("sx5e", ["AAA FP", "BBB LN"], date="2025-01-02"), None)
    _loader(store_cfg, fake_blp).run()

    raw = store.read("sx5e", "price")
    eur = store.read("sx5e", "price", layer="fx_eur")
    fxr = store.read_fx()
    assert list(fxr.columns) == ["GBP"] and store.read_refdata("sx5e").at["BBB LN", "currency"] == "GBp"
    d = raw.index[5]
    assert eur.at[d, "BBB LN"] == pytest.approx(raw.at[d, "BBB LN"] / 100 / fxr.at[d, "GBP"])
    assert store.read_benchmark("sx5e")["price"].notna().any()
    m = _latest(share)
    assert m["status"] == "ok" and m["xlsx"]["source"] == "store" and m["clean_version"] == 1
    out = tmp_path / "out" / "MKT_data_sx5e_static.xlsx"
    assert pd.read_excel(out, sheet_name="price", index_col=0).shape[1] == 2

    # J+n : un entrant arrive ; --daily ne relit pas le xlsx et backfille l'entrant
    u = registry.load("sx5e")
    u2, o = ops.add(u, ["NEW US"], "2025-04-01", "index")
    registry.save(u2, u.rev, o)
    monkeypatch.setattr(bl.BloombergLoader, "_load_existing_xlsx",
                        lambda self: (_ for _ in ()).throw(AssertionError("xlsx relu")))
    fake_blp.calls.clear()
    loader = bl.BloombergLoader(str(store_cfg), universe="sx5e", daily=True, blp_module=fake_blp)
    loader.end_date = "2025-04-30"
    loader.run()
    starts = {c[1]: c[3] for c in fake_blp.calls if c[0] == "bdh" and c[2] == ("PX_LAST",) and "Equity" in c[1][0]}
    assert starts[("AAA FP Equity", "BBB LN Equity")] == "2025-03-31"
    assert starts[("NEW US Equity",)] == "2025-01-01"
    px = store.read("sx5e", "price")
    assert px["NEW US"].first_valid_index() == px["AAA FP"].first_valid_index()
    assert sorted(store.read_fx().columns) == ["GBP", "USD"]
    assert store.read_fx()["USD"].first_valid_index() <= pd.Timestamp("2025-01-02")
    assert pd.read_excel(out, sheet_name="price", index_col=0).shape[1] == 3

    # un sortant reste dans le store mais quitte le xlsx exporte
    u = registry.load("sx5e")
    u3, o = ops.deprecate(u, "BBB LN", "2025-05-01", "index")
    registry.save(u3, u.rev, o)
    loader = bl.BloombergLoader(str(store_cfg), universe="sx5e", daily=True, blp_module=fake_blp)
    loader.end_date = "2025-05-30"
    loader.run()
    assert list(pd.read_excel(out, sheet_name="price", index_col=0).columns) == ["AAA FP", "NEW US"]
    assert store.read("sx5e", "price")["BBB LN"].last_valid_index() == pd.Timestamp("2025-05-30")


def test_all_nan_column_is_reported_missing(cfg_path, fake_blp, share):
    loader = _loader(cfg_path, fake_blp)
    target = loader.tickers[1] + " Equity"
    real = fake_blp._series
    fake_blp._series = lambda t, f, idx: real(t, f, idx) * (float("nan") if t == target else 1)
    loader.run()
    rep = _latest(share)["per_field"]["price"]
    assert rep["missing"] == [target] and rep["n_returned"] == len(loader.tickers) - 1


def test_sparse_field_missing_keeps_run_ok(cfg_path, fake_blp, share):
    """Univers mixte : un champ ECO absent sur les tickers de marche ne degrade pas le statut."""
    cfg = yaml.safe_load(cfg_path.read_text())
    cfg["universe_overrides"] = {"sx5e": {"sparse_fields": ["EPS"]}}
    cfg_path.write_text(yaml.safe_dump(cfg))
    loader = _loader(cfg_path, fake_blp)
    target = loader.tickers[1] + " Equity"
    real = fake_blp._series
    fake_blp._series = lambda t, f, idx: real(t, f, idx) * (float("nan") if (t, f) == (target, "IS_EPS") else 1)
    loader.run()
    m = _latest(share)
    assert m["per_field"]["EPS"]["missing"] == [target]
    assert m["sparse_fields"] == ["EPS"] and m["status"] == "ok"


def test_sparse_field_empty_everywhere_is_still_partial(cfg_path, fake_blp, share):
    cfg = yaml.safe_load(cfg_path.read_text())
    cfg["universe_overrides"] = {"sx5e": {"sparse_fields": ["EPS"]}}
    cfg_path.write_text(yaml.safe_dump(cfg))
    loader = _loader(cfg_path, fake_blp)
    real = fake_blp._series
    fake_blp._series = lambda t, f, idx: real(t, f, idx) * (float("nan") if f == "IS_EPS" else 1)
    loader.run()
    assert _latest(share)["status"] == "partial"


@pytest.mark.parametrize("from_store", [False, True])
def test_no_ffill_fields_are_aligned_without_forward_fill(cfg_path, fake_blp, share, tmp_path, from_store):
    cfg = yaml.safe_load(cfg_path.read_text())
    cfg["fields"] = {"price": "PX_LAST", "total_return": "TR", "EPS": "IS_EPS"}
    cfg["bloomberg"]["no_ffill_fields"] = ["total_return"]
    cfg["store"] = {"enabled": from_store, "xlsx_from_store": from_store}
    cfg_path.write_text(yaml.safe_dump(cfg))
    real = fake_blp.bdh

    def sparse(tickers, flds, start_date, end_date, **kw):   # champs creux : un jour sur deux
        df = real(tickers, flds, start_date, end_date, **kw)
        return df if flds == ["PX_LAST"] else df.iloc[::2]

    fake_blp.bdh = sparse
    _loader(cfg_path, fake_blp).run()
    out = tmp_path / "out" / "MKT_data_sx5e_static.xlsx"
    price, tr, eps = (pd.read_excel(out, sheet_name=s, index_col=0) for s in ("price", "total_return", "EPS"))
    assert len(tr) == len(eps) == len(price)
    assert tr.iloc[1].isna().all() and tr.iloc[0].notna().all()      # rendement : pas de ffill
    assert eps.iloc[1].notna().all()                                  # fondamental : ffill conserve


def test_field_added_later_is_backfilled_on_daily(store_cfg, fake_blp, share):
    from dl import store
    _loader(store_cfg, fake_blp).run()
    cfg = yaml.safe_load(store_cfg.read_text())
    cfg["fields"]["Pxtobook"] = "PX_TO_BOOK_RATIO"
    store_cfg.write_text(yaml.safe_dump(cfg))
    loader = bl.BloombergLoader(str(store_cfg), universe="sx5e", daily=True, blp_module=fake_blp)
    loader.end_date = "2025-04-30"
    loader.run()
    assert store.read("sx5e", "Pxtobook").index.min() == store.read("sx5e", "price").index.min()


def test_bloomberg_calls_pin_pandas_wide(store_cfg, fake_blp, share):
    # A changed global xbbg format must not break extraction, benchmark or FX.
    fake_blp.refdata = {"AAA FP Equity": {"CRNCY": "USD"}}
    from dl import registry
    from dl.registry import ops
    registry.save(ops.create("sx5e", ["AAA FP"]), None)
    calls = []
    for name in ("bdh", "bdp"):
        original = getattr(fake_blp, name)

        def checked(*args, _original=original, _name=name, **kwargs):
            assert kwargs["backend"] == "pandas"
            assert kwargs["format"] == "wide"
            calls.append((_name, args, kwargs))
            return _original(*args, **kwargs)

        setattr(fake_blp, name, checked)
    _loader(store_cfg, fake_blp).run()
    assert any(name == "bdp" for name, _, _ in calls)
    assert any(kw.get("tickers") == ["EURUSD Curncy"] for _, _, kw in calls)
    assert any(kw.get("tickers") == ["SX5E Index"] for _, _, kw in calls)


def test_field_log_counts_only_populated_columns(cfg_path, fake_blp, caplog):
    loader = _loader(cfg_path, fake_blp)
    loader.tickers = loader.tickers[:2]
    target = loader.tickers[1] + " Equity"
    original = fake_blp._series
    fake_blp._series = lambda t, f, idx: original(t, f, idx) * (float("nan") if t == target else 1)
    with caplog.at_level("INFO", logger="bloomberg_loader"):
        loader._extract_field("PX_LAST")
    assert "PX_LAST: 1/2 tickers with data" in caplog.text


def test_active_ticker_with_fetch_off_stays_in_xlsx_as_empty_column(cfg_path, fake_blp, share):
    from dl import registry
    from dl.registry import ops

    u = ops.create("sx5e", ["AAA FP", "BBB GY", "CCC NA"], date="2025-01-02")
    u, _ = ops.deprecate(u, "CCC NA", "2025-02-03", "index")
    u, _ = ops.toggle_fetch(u, False, "CCC NA")                   # sortant coupe : absent du xlsx
    u, _ = ops.toggle_fetch(u, False, "BBB GY")                   # actif coupe : colonne N/A
    registry.save(u, None)

    loader = _loader(cfg_path, fake_blp)
    loader.run()
    assert not any(t.startswith("BBB GY") for t in fake_blp.requested_tickers())
    out = cfg_path.parent / "out" / "MKT_data_sx5e_static.xlsx"
    for sheet in ("price", "EPS"):
        df = pd.read_excel(out, sheet_name=sheet, index_col=0)
        assert list(df.columns) == ["AAA FP", "BBB GY"]
        assert df["BBB GY"].isna().all() and df["AAA FP"].notna().any()


def test_macro_universe_override_is_consistent():
    """Config reelle : l'univers macro declare ses champs ECO creux et coupe fx et queue figee."""
    from pathlib import Path
    cfg = yaml.safe_load((Path(bl.__file__).parent / "config" / "loader_config.yaml").read_text(encoding="utf-8"))
    ov = cfg["universe_overrides"]["macro"]
    assert ov["fields"]["price"] == "PX_LAST" and ov["fields"]["survey_median"] == "BN_SURVEY_MEDIAN"
    assert set(ov["sparse_fields"]) == set(ov["fields"]) - {"price"}
    assert ov["fx_layer"] is False and ov["stale_tail"] is False and ov["ticker_suffix"] == ""


def test_universe_field_list_drives_the_run_without_profile(cfg_path, fake_blp):
    # Un univers = une liste de champs : la passe sans --agents collecte la liste de
    # l'univers ; un profil reste une extraction a part qui alimente le meme store.
    cfg = yaml.safe_load(cfg_path.read_text())
    cfg["universe_overrides"] = {"sx5e": {"fields": {"price": "PX_LAST", "EPS": "IS_EPS", "shares_out": "EQY_SH_OUT"}}}
    cfg["agents"] = {"default": {"fields": {"price": "PX_LAST"}},
                     "conviction": {"fields": {"price": "PX_LAST", "shares_out": "EQY_SH_OUT", "short_int": "SHORT_INT"}}}
    cfg_path.write_text(yaml.safe_dump(cfg))
    nightly = _loader(cfg_path, fake_blp)
    assert sorted(nightly.fields) == ["EPS", "price", "shares_out"]
    assert nightly.output_path.endswith("MKT_data_sx5e_static.xlsx")
    adhoc = _loader(cfg_path, fake_blp, agents="conviction")
    assert sorted(adhoc.fields) == ["price", "shares_out", "short_int"]
    assert adhoc.output_path.endswith("MKT_data_sx5e_static_conviction.xlsx")
    assert adhoc.store_universe == nightly.store_universe == "sx5e"


def test_field_left_behind_is_caught_up_from_its_watermark(store_cfg, fake_blp, share):
    from dl import store
    cfg = yaml.safe_load(store_cfg.read_text())
    cfg["parameters"]["start_date"] = "2024-06-03"
    base = dict(cfg["fields"])                                  # price, EPS
    # J0 : passe complete avec shares_out (comme le profil conviction jusqu'au 07/08/2026)
    cfg["fields"] = {**base, "shares_out": "EQY_SH_OUT"}
    store_cfg.write_text(yaml.safe_dump(cfg))
    bl.BloombergLoader(str(store_cfg), universe="sx5e", end_date_override="2024-11-29",
                            blp_module=fake_blp).run()
    # puis des passes quotidiennes sans shares_out : le champ reste fige au 29/11
    cfg["fields"] = base
    store_cfg.write_text(yaml.safe_dump(cfg))
    loader = bl.BloombergLoader(str(store_cfg), universe="sx5e", daily=True, blp_module=fake_blp)
    loader.end_date = "2025-01-31"
    loader.run()
    assert store.read("sx5e", "shares_out").index.max() == pd.Timestamp("2024-11-29")
    # shares_out rejoint la liste de champs : rattrape depuis son filigrane, pas depuis la veille
    cfg["fields"] = {**base, "shares_out": "EQY_SH_OUT"}
    store_cfg.write_text(yaml.safe_dump(cfg))
    fake_blp.calls.clear()
    loader = bl.BloombergLoader(str(store_cfg), universe="sx5e", daily=True, blp_module=fake_blp)
    loader.end_date = "2025-02-28"
    loader.run()
    starts = {c[2][0]: c[3] for c in fake_blp.calls if c[0] == "bdh" and "Equity" in c[1][0]}
    assert starts["PX_LAST"] == "2025-01-31"
    assert starts["EQY_SH_OUT"] == "2024-11-29"
    raw = store.read("sx5e", "shares_out")
    assert raw.loc["2024-12-02":"2025-02-28"].notna().all().all()
    # couche derivee reecrite depuis la plus ancienne date ecrite (2024), pas depuis l'annee de la passe
    clean = store.read("sx5e", "shares_out", layer="clean")
    assert clean.loc["2024-12-02":"2025-01-31"].notna().all().all()
    assert _latest(share)["status"] == "ok"


def test_default_workbook_benchmark_sheet_keeps_a_fixed_schema(store_cfg, fake_blp, share):
    # 09/10/2026 : div_yield ajoute a la liste sxxr a ajoute une colonne a la feuille benchmark
    # et les lecteurs qui figent les colonnes se sont arretes.
    from dl import store
    cfg = yaml.safe_load(store_cfg.read_text())
    base = dict(cfg["fields"])
    cfg["universe_overrides"] = {"sx5e": {"fields": {**base, "div_yield": "EQY_DVD_YLD_12M"}}}
    cfg["agents"] = {"conviction": {"fields": {"price": "PX_LAST", "div_yield": "EQY_DVD_YLD_12M"}}}
    store_cfg.write_text(yaml.safe_dump(cfg))
    nightly = bl.BloombergLoader(str(store_cfg), universe="sx5e", end_date_override="2025-03-31",
                                      blp_module=fake_blp)
    nightly.run()
    book = pd.ExcelFile(nightly.output_path)
    assert "div_yield" in book.sheet_names                                   # un onglet par champ
    bm = pd.read_excel(nightly.output_path, sheet_name="benchmark", index_col=0)
    assert list(bm.columns) == list(base)                                    # feuille benchmark : schema fixe
    assert store.read_benchmark("sx5e")["div_yield"].notna().any()           # l'indice garde le champ au store
    adhoc = bl.BloombergLoader(str(store_cfg), universe="sx5e", end_date_override="2025-03-31",
                                    blp_module=fake_blp, agents="conviction")
    adhoc.run()
    bm = pd.read_excel(adhoc.output_path, sheet_name="benchmark", index_col=0)
    assert sorted(bm.columns) == ["div_yield", "price"]                      # classeur de profil : tel quel


def test_refdata_adds_gics_levels_and_countries_without_touching_known_values(store_cfg, fake_blp, share):
    from dl import registry, store
    from dl.registry import ops
    from dl.store import writer

    writer.write_refdata("sx5e", pd.DataFrame({"currency": ["EUR"], "name": ["AAA SA"], "sector": ["Finance"]},
                                              index=["AAA FP"]))
    fake_blp.refdata = {
        "AAA FP Equity": {"CRNCY": "USD", "NAME": "autre nom", "GICS_SECTOR_NAME": "Financials",
                          "GICS_INDUSTRY_GROUP_NAME": "Banques", "GICS_INDUSTRY_NAME": "Banques",
                          "GICS_SUB_INDUSTRY_NAME": "Banques diversifiées",
                          "CNTRY_OF_DOMICILE": "FR", "CNTRY_OF_RISK": "FR"},
        "BBB LN Equity": {"CRNCY": "GBp", "NAME": "BBB PLC", "GICS_SECTOR_NAME": "Energie",
                          "GICS_INDUSTRY_GROUP_NAME": "Energie", "GICS_INDUSTRY_NAME": "Pétrole, gaz",
                          "GICS_SUB_INDUSTRY_NAME": "Pétrole et gaz intégrés",
                          "CNTRY_OF_DOMICILE": "GB", "CNTRY_OF_RISK": "NL"}}
    registry.save(ops.create("sx5e", ["AAA FP", "BBB LN"], date="2025-01-02"), None)
    _loader(store_cfg, fake_blp).run()

    ref = store.read_refdata("sx5e")
    assert list(ref.loc["AAA FP", ["currency", "name", "sector"]]) == ["EUR", "AAA SA", "Finance"]
    assert ref.at["AAA FP", "sub_industry"] == "Banques diversifiées"
    assert ref.at["BBB LN", "sector"] == "Energie" and ref.at["BBB LN", "industry"] == "Pétrole, gaz"
    assert list(ref.loc["BBB LN", ["country_domicile", "country_risk"]]) == ["GB", "NL"]
    assert ref.at["AAA FP", "industry_group"] == "Banques"

    fake_blp.calls.clear()
    _loader(store_cfg, fake_blp).run()
    assert not [c for c in fake_blp.calls if c[0] == "bdp" and "GICS_SUB_INDUSTRY_NAME" in c[2]
                and any("AAA FP" in t for t in c[1])]


def test_quote_snapshot_written_when_universe_declares_fields(store_cfg, fake_blp, share):
    from dl import registry, store
    from dl.registry import ops

    cfg = yaml.safe_load(store_cfg.read_text())
    cfg.setdefault("universe_overrides", {}).setdefault("sx5e", {})["snapshot_fields"] = {
        "pe_ratio": "PE_RATIO", "fund_currency": "EQY_FUND_CRNCY"}
    store_cfg.write_text(yaml.safe_dump(cfg))
    fake_blp.refdata = {"AAA FP Equity": {"CRNCY": "EUR", "PE_RATIO": 17.5, "EQY_FUND_CRNCY": "EUR"},
                        "BBB LN Equity": {"CRNCY": "GBp", "PE_RATIO": 25.8, "EQY_FUND_CRNCY": "USD"}}
    registry.save(ops.create("sx5e", ["AAA FP", "BBB LN"], date="2025-01-02"), None)
    _loader(store_cfg, fake_blp).run()

    snap = store.read_snapshot("sx5e")
    assert snap.at["BBB LN", "pe_ratio"] == 25.8 and snap.at["BBB LN", "fund_currency"] == "USD"
    assert snap.at["AAA FP", "pe_ratio"] == 17.5 and snap["asof"].notna().all()

    # Second passage : valeurs du jour remplacées, titre absent de la réponse conservé
    fake_blp.refdata["AAA FP Equity"]["PE_RATIO"] = 18.0
    del fake_blp.refdata["BBB LN Equity"]
    _loader(store_cfg, fake_blp).run()
    snap = store.read_snapshot("sx5e")
    assert snap.at["AAA FP", "pe_ratio"] == 18.0 and snap.at["BBB LN", "pe_ratio"] == 25.8


def test_no_quote_snapshot_without_declared_fields(store_cfg, fake_blp, share):
    from dl import registry, store
    from dl.registry import ops

    fake_blp.refdata = {"AAA FP Equity": {"CRNCY": "EUR"}}
    registry.save(ops.create("sx5e", ["AAA FP"], date="2025-01-02"), None)
    _loader(store_cfg, fake_blp).run()
    assert store.read_snapshot("sx5e").empty
    assert not [c for c in fake_blp.calls if c[0] == "bdp" and "PE_RATIO" in c[2]]


def test_snapshot_failure_never_blocks_derived_layers(store_cfg, fake_blp, share, monkeypatch):
    from dl import registry, store
    from dl.registry import ops
    from dl.store import writer

    cfg = yaml.safe_load(store_cfg.read_text())
    cfg.setdefault("universe_overrides", {}).setdefault("sx5e", {})["snapshot_fields"] = {"pe_ratio": "PE_RATIO"}
    store_cfg.write_text(yaml.safe_dump(cfg))
    fake_blp.refdata = {"AAA FP Equity": {"CRNCY": "EUR", "PE_RATIO": 17.5}}
    registry.save(ops.create("sx5e", ["AAA FP"], date="2025-01-02"), None)

    def boom(*a, **k):
        raise OSError("partage indisponible")

    monkeypatch.setattr(writer, "write_snapshot", boom)
    _loader(store_cfg, fake_blp).run()
    assert not store.read("sx5e", "price", layer="clean").empty
    assert store.read_snapshot("sx5e").empty


def test_snapshot_numbers_sent_as_text_are_stored_as_numbers(store_cfg, fake_blp, share):
    from dl import registry, store
    from dl.registry import ops

    cfg = yaml.safe_load(store_cfg.read_text())
    cfg.setdefault("universe_overrides", {}).setdefault("sx5e", {})["snapshot_fields"] = {
        "pe_ratio": "PE_RATIO", "fund_currency": "EQY_FUND_CRNCY"}
    store_cfg.write_text(yaml.safe_dump(cfg))
    fake_blp.refdata = {"AAA FP Equity": {"CRNCY": "EUR", "PE_RATIO": "17.5", "EQY_FUND_CRNCY": "EUR"},
                        "BBB LN Equity": {"CRNCY": "GBp", "PE_RATIO": 25.8, "EQY_FUND_CRNCY": "USD"}}
    registry.save(ops.create("sx5e", ["AAA FP", "BBB LN"], date="2025-01-02"), None)
    _loader(store_cfg, fake_blp).run()
    fake_blp.refdata["AAA FP Equity"]["PE_RATIO"] = "N.A."
    _loader(store_cfg, fake_blp).run()
    snap = store.read_snapshot("sx5e")
    assert snap["pe_ratio"].dtype.kind == "f" and snap.at["BBB LN", "pe_ratio"] == 25.8
    assert pd.isna(snap.at["AAA FP", "pe_ratio"]) and snap.at["AAA FP", "fund_currency"] == "EUR"


def test_universe_start_date_override(cfg_path, fake_blp, share):
    # universe_overrides.<u>.start_date : reprise d'un univers récent sans remonter à parameters.start_date
    cfg = yaml.safe_load(cfg_path.read_text())
    cfg["universe_overrides"] = {"sx5e": {"start_date": "2025-02-03"}}
    cfg_path.write_text(yaml.safe_dump(cfg))
    loader = _loader(cfg_path, fake_blp)
    assert loader.start_date == loader.full_start_date == "2025-02-03"
    forced = _loader(cfg_path, fake_blp, start_date_override="2025-01-06")   # la ligne de commande prime
    assert forced.start_date == "2025-01-06"


def test_interrupted_run_is_recorded_failed(cfg_path, fake_blp, share):
    """Ctrl+C pendant un batch : le manifeste ne doit pas dire ok (reunion_gestion, 2026-12-03)."""
    def interrupt(*a, **kw):
        raise KeyboardInterrupt
    fake_blp.bdh = interrupt
    loader = _loader(cfg_path, fake_blp)
    with pytest.raises(KeyboardInterrupt):
        loader.run()
    m = _latest(share)
    assert m["status"] == "failed" and "interrompu" in m["error"].lower()


def test_field_failing_before_its_report_is_partial(cfg_path, fake_blp, share):
    loader = _loader(cfg_path, fake_blp)
    real = loader._fetch_groups

    def boom(alias):
        if alias == "EPS":
            raise RuntimeError("store illisible")
        return real(alias)
    loader._fetch_groups = boom
    loader.run()
    m = _latest(share)
    assert m["per_field"]["EPS"]["n_returned"] == 0 and m["per_field"]["price"]["n_returned"] > 0
    assert m["status"] == "partial"


def test_run_without_any_data_is_failed(cfg_path, fake_blp, share):
    loader = _loader(cfg_path, fake_blp)
    fake_blp.empty = {t + " Equity" for t in loader.tickers}
    loader.run()
    m = _latest(share)
    assert m["status"] == "failed" and m["error"]


def test_store_only_universe_writes_no_workbook_and_daily_runs_from_watermarks(cfg_path, fake_blp, share, tmp_path):
    from dl import store
    cfg = yaml.safe_load(cfg_path.read_text())
    cfg["store"] = {"enabled": True, "xlsx_from_store": False, "currency_fields": ["price", "EPS"]}
    cfg["universe_overrides"] = {"sx5e": {"store_only": True}}
    cfg_path.write_text(yaml.safe_dump(cfg))
    _loader(cfg_path, fake_blp).run()
    assert not (tmp_path / "out").exists() or not any((tmp_path / "out").iterdir())   # aucun classeur
    first_end = store.read("sx5e", "price").index.max()
    loader = bl.BloombergLoader(str(cfg_path), universe="sx5e", daily=True, blp_module=fake_blp)
    assert loader.start_date == first_end.date().isoformat()     # filigranes du store, pas de classeur relu
    loader.end_date = "2025-04-30"
    loader.run()
    assert store.read("sx5e", "price").index.max() > first_end


# -- v2 : marqueur prêt et versions ----------------------------------------------

def test_store_run_marks_ready_after_everything(store_cfg, fake_blp, share):
    from dl import freshness, versions
    loader = _loader(store_cfg, fake_blp)
    loader.run()
    ready = freshness.read_ready("sx5e")
    assert ready["status"] == "ok" and versions.list_versions("sx5e") == [ready["data_version"]]
    assert ready["run_id"] == _latest(share)["run_id"]
    assert not (share / "univers" / "runs" / "sx5e" / "current.json").exists()


def test_second_run_keeps_first_version_readable(store_cfg, fake_blp, share):
    from dl import store
    _loader(store_cfg, fake_blp).run()
    v1 = store.version_for("sx5e", "latest")
    before = store.read("sx5e", "price", as_of=v1)
    bl.BloombergLoader(str(store_cfg), universe="sx5e", end_date_override="2025-04-30",
                            blp_module=fake_blp).run()
    assert store.version_for("sx5e", "latest") != v1
    pd.testing.assert_frame_equal(store.read("sx5e", "price", as_of=v1), before)
    assert store.read("sx5e", "price").index.max() > before.index.max()


def test_failed_store_run_writes_no_marker(store_cfg, fake_blp, share):
    from dl import freshness
    loader = _loader(store_cfg, fake_blp)
    fake_blp.empty = {t + " Equity" for t in loader.tickers} | set(loader.tickers)
    loader.run()
    assert _latest(share)["status"] == "failed"
    assert freshness.read_ready("sx5e") is None


def test_run_without_store_has_no_marker(cfg_path, fake_blp, share):
    from dl import freshness
    _loader(cfg_path, fake_blp).run()
    assert freshness.read_ready("sx5e") is None


def test_store_run_records_fingerprint_and_checks_alerts(store_cfg, fake_blp, share, tmp_path):
    from dl import alerts
    _loader(store_cfg, fake_blp).run()
    m = _latest(share)
    assert len(m["xlsx"]["sha256"]) == 64 and m["xlsx"]["layout"]
    assert (share / "univers" / "alerts" / "sx5e.json").is_file()
    out = tmp_path / "out" / "MKT_data_sx5e_static.xlsx"
    out.write_bytes(out.read_bytes() + b"\0")                # un autre programme touche au classeur
    _loader(store_cfg, fake_blp).run()
    assert [a["type"] for a in alerts.list_alerts("sx5e", "ouverte") if a["type"] == "classeur_reecrit"]


def test_colonnes_texte_de_l_instantane_declarees_par_univers(store_cfg, fake_blp, share):
    import datetime as dt

    from dl import registry, store
    from dl.registry import ops

    cfg = yaml.safe_load(store_cfg.read_text())
    cfg.setdefault("universe_overrides", {}).setdefault("sx5e", {}).update({
        "snapshot_fields": {"type_fonds": "FUND_TYP", "echeance": "FUND_MATURITY_DT", "ter": "FUND_EXPENSE_RATIO"},
        "snapshot_text_fields": ["type_fonds", "echeance"]})
    store_cfg.write_text(yaml.safe_dump(cfg))
    fake_blp.refdata = {
        "AAA FP Equity": {"CRNCY": "EUR", "FUND_TYP": "ETF", "FUND_MATURITY_DT": dt.date(2029, 12, 31),
                          "FUND_EXPENSE_RATIO": 0.2},
        "BBB LN Equity": {"CRNCY": "GBp", "FUND_TYP": "Open-End Fund", "FUND_EXPENSE_RATIO": "0.65"}}
    registry.save(ops.create("sx5e", ["AAA FP", "BBB LN"], date="2025-01-02"), None)
    _loader(store_cfg, fake_blp).run()

    snap = store.read_snapshot("sx5e")
    assert snap.at["AAA FP", "type_fonds"] == "ETF" and snap.at["BBB LN", "type_fonds"] == "Open-End Fund"
    assert snap.at["AAA FP", "echeance"] == "2029-12-31"
    assert snap.at["BBB LN", "echeance"] is None or pd.isna(snap.at["BBB LN", "echeance"])
    assert snap.at["BBB LN", "ter"] == 0.65 and snap.at["AAA FP", "ter"] == 0.2


def test_sans_colonnes_texte_declarees_tout_est_nombre(store_cfg, fake_blp, share):
    from dl import registry, store
    from dl.registry import ops

    cfg = yaml.safe_load(store_cfg.read_text())
    cfg.setdefault("universe_overrides", {}).setdefault("sx5e", {})["snapshot_fields"] = {"type_fonds": "FUND_TYP"}
    store_cfg.write_text(yaml.safe_dump(cfg))
    fake_blp.refdata = {"AAA FP Equity": {"CRNCY": "EUR", "FUND_TYP": "ETF"}}
    registry.save(ops.create("sx5e", ["AAA FP"], date="2025-01-02"), None)
    _loader(store_cfg, fake_blp).run()
    snap = store.read_snapshot("sx5e")
    assert pd.isna(snap.at["AAA FP", "type_fonds"])    # « ETF » converti en nombre : NaN, jamais le texte


def test_snapshot_text_valeurs_vides_et_dates():
    assert bl._snapshot_text(None) is None
    assert bl._snapshot_text(float("nan")) is None
    assert bl._snapshot_text(pd.NaT) is None
    assert bl._snapshot_text(pd.NA) is None
    assert bl._snapshot_text("") is None and bl._snapshot_text("   ") is None
    assert bl._snapshot_text(pd.Timestamp("2029-12-31")) == "2029-12-31"
    assert bl._snapshot_text("  ETF ") == "ETF"
