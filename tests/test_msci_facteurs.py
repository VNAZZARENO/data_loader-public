import datetime as dt
from pathlib import Path

import pandas as pd
import pytest
import yaml as _yaml

from dl import consumers, freshness, registry, store
from dl.sources import msci_facteurs

REPO = Path(__file__).resolve().parents[1]
AUJ = dt.date(2026, 12, 7)


def _export(tmp_path, lignes=None, nom="cours.csv"):
    lignes = lignes or [
        ("2026-12-04", "IEVL.L", "Europe", "Value", "EUR", 14.0),
        ("2026-12-07", "IEVL.L", "Europe", "Value", "EUR", 14.05),
        ("2026-12-04", "IEFM.L", "Europe", "Momentum", "GBp", 1280.0),
        ("2026-12-07", "IEFM.L", "Europe", "Momentum", "GBp", 1287.5),
        ("2026-12-07", "IWMO.L", "World", "Momentum", "USD", 101.5),
    ]
    p = tmp_path / nom
    pd.DataFrame(lignes, columns=msci_facteurs.COLONNES).to_csv(p, index=False)
    return p


def _spec(export):
    return {"universe": "msci_facteurs", "label": "Facteurs", "export": str(export), "max_age_days": 5}


def test_spec_du_depot():
    spec = msci_facteurs.load_spec()
    assert spec["universe"] == "msci_facteurs"
    assert spec["export"].endswith("msci_facteurs_cours.csv")


def test_to_frames_tickers_en_colonnes_et_referentiel(tmp_path):
    wide, ref = msci_facteurs.to_frames(msci_facteurs.read_export(_export(tmp_path)), today=AUJ, max_age_days=5)
    assert set(wide.columns) == {"IEVL.L", "IEFM.L", "IWMO.L"}
    assert wide.loc["2026-12-07", "IEFM.L"] == 1287.5
    assert pd.isna(wide.loc["2026-12-04", "IWMO.L"])
    assert ref.loc["IEFM.L", "currency"] == "GBp"
    assert ref.loc["IWMO.L", "name"] == "MSCI World Momentum (IWMO)"
    assert ref.loc["IEVL.L", "sector"] == "Facteur MSCI Europe"


def test_export_perime_arrete_la_passe(tmp_path):
    df = msci_facteurs.read_export(_export(tmp_path))
    with pytest.raises(msci_facteurs.ExportInvalide, match="périmé"):
        msci_facteurs.to_frames(df, today=AUJ + dt.timedelta(days=10), max_age_days=5)


def test_export_absent_ou_incomplet(tmp_path):
    with pytest.raises(msci_facteurs.ExportInvalide, match="introuvable"):
        msci_facteurs.read_export(tmp_path / "absent.csv")
    p = tmp_path / "x.csv"
    pd.DataFrame({"date": ["2026-12-07"], "ticker": ["IEVL.L"], "close": [1.0]}).to_csv(p, index=False)
    with pytest.raises(msci_facteurs.ExportInvalide, match="colonnes"):
        msci_facteurs.read_export(p)


def test_doublons_arretent_la_passe(tmp_path):
    p = _export(tmp_path, [("2026-12-07", "IEVL.L", "Europe", "Value", "EUR", 14.0)] * 2)
    with pytest.raises(msci_facteurs.ExportInvalide, match="doublons"):
        msci_facteurs.to_frames(msci_facteurs.read_export(p), today=AUJ, max_age_days=5)


def test_ingest_ecrit_store_registre_sans_bloomberg_et_marque_pret(share, tmp_path):
    p = _export(tmp_path)
    man = msci_facteurs.ingest(_spec(p), today=AUJ)
    u = registry.load("msci_facteurs")
    assert u.fetch_enabled is False and u.ticker_suffix == ""
    assert set(u.active_tickers()) == {"IEVL.L", "IEFM.L", "IWMO.L"}
    assert store.read("msci_facteurs", "price").loc["2026-12-07", "IWMO.L"] == 101.5
    assert man["written"]["price"] == [2026]
    assert (share / "univers" / "runs" / "msci_facteurs" / "latest_msci_facteurs.json").is_file()
    assert freshness.read_ready("msci_facteurs")["status"] == "ok"


def test_ingest_idempotent_et_nouvel_etf_ajoute(share, tmp_path):
    msci_facteurs.ingest(_spec(_export(tmp_path)), today=AUJ)
    msci_facteurs.ingest(_spec(_export(tmp_path)), today=AUJ)
    assert registry.load("msci_facteurs").rev == 1
    plus = _export(tmp_path, [("2026-12-07", "IWQU.L", "World", "Quality", "USD", 87.1)], nom="plus.csv")
    msci_facteurs.ingest(_spec(plus), today=AUJ)
    assert "IWQU.L" in registry.load("msci_facteurs").active_tickers()


def test_dry_run_n_ecrit_rien(share, tmp_path):
    man = msci_facteurs.ingest(_spec(_export(tmp_path)), today=AUJ, dry_run=True)
    assert not registry.exists("msci_facteurs")
    assert man["written"] == {} and len(man["series"]) == 3


def test_champs_declares_dans_loader_config():
    cfg = _yaml.safe_load((REPO / "config" / "loader_config.yaml").read_text(encoding="utf-8"))
    assert consumers.universe_fields("msci_facteurs", cfg) == msci_facteurs.CHAMPS
