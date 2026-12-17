"""Catalogue univers x champ x couche : source, dates, fréquence, couverture, coût, description, lecteurs.

Calculé à la fin de chaque passe prête (``freshness.mark_ready``) et mis en cache dans ``runs/<u>/catalog.json`` :
``GET /api/v2/catalog`` ne lit pas le store.
"""

from __future__ import annotations

import datetime as dt
import logging
from functools import lru_cache
from pathlib import Path

import pandas as pd
import pyarrow.parquet as pq
import yaml

from . import consumers, paths, quality, registry, smbio, store
from .store import layout

logger = logging.getLogger(__name__)
DESC_FILE = Path(__file__).resolve().parent.parent / "config" / "field_descriptions.yaml"
SOURCES = {"insee_bdm": "INSEE", "funds_api": "API Acme AM", "msci_facteurs": "Yahoo Finance (script msci_facteurs)",
           "fonds_mensuel": "fund_reports (calcul mensuel des fonds)"}
NOT_BLOOMBERG = {"FUNDS_API": "API Acme AM", "INSEE_BDM": "INSEE", "YAHOO": "Yahoo Finance",
                "fund_reports": "fund_reports (calcul mensuel des fonds)"}


@lru_cache(maxsize=1)
def descriptions() -> dict[str, str]:
    return {str(k): str(v) for k, v in (yaml.safe_load(DESC_FILE.read_text(encoding="utf-8")) or {}).items()} \
        if DESC_FILE.is_file() else {}


def _mapping(universe, config) -> dict:
    ov = ((config or {}).get("universe_overrides") or {}).get(universe) or {}
    return {**(config or {}).get("fields", {}), **(ov.get("fields") or {}), **(ov.get("snapshot_fields") or {})}


def _bounds(directory) -> tuple[str | None, str | None]:
    years = layout.list_years(directory)
    if not years:
        return None, None
    first = pq.read_table(directory / f"{years[0]}.parquet", columns=["date"]).column("date").to_pandas()
    last = pq.read_table(directory / f"{years[-1]}.parquet", columns=["date"]).column("date").to_pandas()
    return (pd.Timestamp(first.min()).date().isoformat() if len(first) else None,
            pd.Timestamp(last.max()).date().isoformat() if len(last) else None)


def build(universe: str, config=None, doc=None, today: dt.date | None = None) -> list[dict]:
    from .consumption import load_grid
    today = today or dt.date.today()
    doc = doc or consumers.load_default()
    grid = load_grid()
    mapping = _mapping(universe, config)
    u = registry.load(universe, config) if registry.exists(universe, config) else None
    active = u.active_tickers() if u else None   # couverture sur les membres actifs (extraits ou non)
    src_type = SOURCES.get((u.source or {}).get("type")) if u else None
    readers: dict[str, list[str]] = {}
    for cid, r in doc.by_universe().get(universe, []):
        for f in r.get("fields") or []:
            readers.setdefault(f, []).append(cid)
    rows = []
    since = (pd.Timestamp(today) - pd.Timedelta(days=30)).date().isoformat()
    for layer in store.LAYERS:
        for f in store.fields(universe, layer, config):
            d = layout.field_dir(universe, layer, f, config)
            first, last = _bounds(d)
            # couverture sur les 30 jours qui précèdent la dernière date du champ : un univers en retard n'est pas
            # « couvert à 0 % », il est en retard (ce que montre déjà sa dernière date)
            since = (pd.Timestamp(last) - pd.Timedelta(days=30)).date().isoformat() if last else since
            recent = store.read(universe, f, layer=layer, start=since, splice_renames=False, config=config)
            year = store.read(universe, f, layer=layer, start=(pd.Timestamp(today) - pd.Timedelta(days=365)).date().isoformat(),
                              splice_renames=False, config=config)
            n_active = len(active) if active is not None else recent.shape[1]
            with_value = sum(1 for t in recent.columns if (active is None or t in active) and recent[t].notna().any())
            mnemo = mapping.get(f)
            if mnemo in NOT_BLOOMBERG:          # alias déclaré pour une source hors Bloomberg : pas de coût
                src, mnemo = NOT_BLOOMBERG[mnemo], None
            else:
                src = None
            cost, priced = grid.cost(mnemo) if mnemo else (None, False)
            rows.append({"universe": universe, "field": f, "layer": layer, "source": mnemo or src or src_type or "store",
                         "first": first, "last": last, "frequency": quality.update_frequency(year),
                         "coverage": round(with_value / n_active, 3) if n_active else None, "n_active": n_active,
                         "cost": cost, "priced": priced, "description": descriptions().get(f),
                         "readers": sorted(set(readers.get(f, [])))})
    return rows


def _path(universe, config=None):
    return paths.runs_dir(universe, config) / "catalog.json"


def refresh(universe: str, config=None) -> list[dict]:
    rows = build(universe, config)
    smbio.atomic_write_json(_path(universe, config), rows)
    return rows


def load(universe: str | None = None, config=None) -> list[dict]:
    names = [universe] if universe else registry.list_universes(config)
    out = []
    for u in names:
        p = _path(u, config)
        if p.is_file():
            out += smbio.read_json_retry(p)
    return out


def main(argv=None) -> int:
    """python -m dl.catalog refresh [--universe U] : recalcule le cache (sinon fait à chaque marqueur prêt)."""
    import argparse

    from .consumption import load_config
    ap = argparse.ArgumentParser(description=main.__doc__)
    ap.add_argument("cmd", choices=["refresh"])
    ap.add_argument("--universe")
    args = ap.parse_args(argv)
    config = load_config()
    for u in [args.universe] if args.universe else registry.list_universes(config):
        print(f"{u:<22} {len(refresh(u, config))} lignes")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
