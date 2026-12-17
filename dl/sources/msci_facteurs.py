"""Facteurs MSCI Europe et Monde -> store du DataLoader (univers hors Bloomberg).

Les cours viennent du script du reporting hebdo
(QR/weekly_report/MSCI_Facteurs/msci_facteurs.py) : il choisit les ETF factoriels,
les télécharge sur Yahoo et exporte un CSV long (date, ticker, region, factor,
currency, close). Cette passe relit tout l'export et l'écrit dans le champ
``price`` de l'univers msci_facteurs : un ETF ajouté au script entre dans
l'univers à la passe suivante. Un export incomplet ou périmé arrête la passe sans
rien écrire.
"""

from __future__ import annotations

import argparse
import datetime as dt
import sys
from pathlib import Path

import pandas as pd
import yaml

from .. import alerts, freshness, paths, registry, smbio
from ..registry import ops
from ..store import writer

REPO = Path(__file__).resolve().parents[2]
SPEC = REPO / "config" / "msci_facteurs.yaml"
COLONNES = ["date", "ticker", "region", "factor", "currency", "close"]
CHAMPS = ["price"]
ENTREE = "2015-01-01"
REGIONS = {"Europe": "MSCI Europe", "World": "MSCI World"}


class ExportInvalide(ValueError):
    """L'export du script producteur est absent, incomplet ou périmé."""


def load_spec(path: str | Path | None = None) -> dict:
    with open(path or SPEC, encoding="utf-8") as f:
        return yaml.safe_load(f)


def read_export(path: str | Path) -> pd.DataFrame:
    p = Path(path)
    if not p.is_file():
        raise ExportInvalide(f"export introuvable : {p}")
    df = pd.read_csv(p, dtype={"ticker": str, "currency": str})
    manquantes = [c for c in COLONNES if c not in df.columns]
    if manquantes:
        raise ExportInvalide(f"colonnes absentes de l'export : {manquantes}")
    df["date"] = pd.to_datetime(df["date"])
    df["close"] = pd.to_numeric(df["close"], errors="coerce")
    return df.dropna(subset=["close"])


def to_frames(df: pd.DataFrame, *, today: dt.date, max_age_days: int) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Export long -> (cours dates x tickers, référentiel par ticker)."""
    if df.empty:
        raise ExportInvalide("export vide")
    if df.duplicated(["date", "ticker"]).any():
        raise ExportInvalide("export avec des doublons date x ticker")
    derniere = df["date"].max().date()
    if (today - derniere).days > max_age_days:
        raise ExportInvalide(f"export périmé : dernière date {derniere}, plus de {max_age_days} jours")
    wide = df.pivot(index="date", columns="ticker", values="close").sort_index()
    wide.columns.name = None
    meta = df.sort_values("date").groupby("ticker").last()
    ref = pd.DataFrame({
        "name": [f"{REGIONS.get(r, r)} {f} ({t.split('.')[0]})" for t, r, f in zip(meta.index, meta["region"], meta["factor"])],
        "currency": meta["currency"].fillna("").values,
        "sector": [f"Facteur {REGIONS.get(r, r)}" for r in meta["region"]],
    }, index=meta.index)
    return wide, ref


def ensure_universe(spec: dict, tickers: list[str], config=None):
    """Univers du registre : créé une fois, collecte Bloomberg coupée (symboles Yahoo, pas Bloomberg)."""
    name = spec["universe"]
    if not registry.exists(name, config):
        u = ops.create(name, tickers, label=spec["label"], kind="list", ticker_suffix="",
                       source={"type": "msci_facteurs", "config": "config/msci_facteurs.yaml"},
                       date=ENTREE, entry_source="manual")
        u, op_fetch = ops.toggle_fetch(u, False)
        return registry.save(u, None, [{"op": "create", "tickers": tickers}, *op_fetch],
                             actor="msci_facteurs", source="msci_facteurs", config=config)
    u = registry.load(name, config)
    manquants = [t for t in tickers if t not in u.active_tickers()]
    if not manquants:
        return u
    rev = u.rev
    u, op_add = ops.add(u, manquants, ENTREE, "manual")
    return registry.save(u, rev, op_add, actor="msci_facteurs", source="msci_facteurs", config=config)


def ingest(spec: dict | None = None, *, export: str | Path | None = None, today: dt.date | None = None,
           dry_run: bool = False, config=None) -> dict:
    spec = spec or load_spec()
    wide, ref = to_frames(read_export(export or spec["export"]), today=today or dt.date.today(),
                          max_age_days=int(spec.get("max_age_days", 5)))
    man = {"universe": spec["universe"], "fields": CHAMPS, "written": {}, "dry_run": dry_run,
           "at": dt.datetime.now(dt.timezone.utc).isoformat(), "export": str(export or spec["export"]),
           "series": [{"ticker": t, "name": ref.loc[t, "name"], "currency": ref.loc[t, "currency"],
                       "n_obs": int(wide[t].count()), "first": wide[t].first_valid_index().date().isoformat(),
                       "last": wide[t].last_valid_index().date().isoformat()} for t in wide.columns]}
    if dry_run:
        return man
    name = spec["universe"]
    run_id = "msci_" + man["at"].replace(":", "").replace("-", "")[:15]
    with freshness.run(name, run_id=run_id, fields_total=len(CHAMPS), config=config) as fresh:
        ensure_universe(spec, list(wide.columns), config)
        man["written"]["price"] = writer.upsert_long(name, "raw", "price", wide, config=config)
        writer.update_state(name, "price", wide, config=config)
        fresh.progress(1)
        writer.write_refdata(name, ref, config=config)
        smbio.atomic_write_json(paths.runs_dir(name, config) / "latest_msci_facteurs.json", man)
        alerts.check_after_pass(name, {"per_field": {}}, config)
        fresh.status = "ok"
    return man


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dry-run", action="store_true", help="lit et contrôle l'export, n'écrit rien")
    ap.add_argument("--export", help="CSV à lire à la place de celui de config/msci_facteurs.yaml")
    args = ap.parse_args(argv)
    man = ingest(export=args.export, dry_run=args.dry_run)
    for r in man["series"]:
        print(f"{r['ticker']:<8} {r['name']:<36} {r['currency']:<4} {r['n_obs']:>5} obs, {r['first']} -> {r['last']}")
    print("écrit:" if man["written"] else "rien écrit (--dry-run)", man["written"] or "")
    return 0


if __name__ == "__main__":
    sys.exit(main())
