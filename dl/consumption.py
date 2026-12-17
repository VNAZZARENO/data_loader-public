"""Compteur de consommation Bloomberg, reconstitué depuis le partage (aucun journal du loader).

Unité = un couple (ticker Bloomberg complet, champ). Un couple compte une fois par mois civil (heure de Paris),
au premier tirage, quel que soit l'univers ; le retirer chaque soir ne compte plus et la profondeur d'historique ne
compte pas. Baseline : chaque couple vaut 1. Estimation : chaque couple vaut le coût de son champ
(``config/field_costs.yaml``, grille estimée, à corriger).

Sources : relevés de passe ``univers/runs/<u>/*.json`` (champs demandés, ``n_requested``), registre à la rev de la
passe (registre courant dont on défait les changesets ``registry/_events``), référentiel ``_refdata.parquet``
(devises du change), requêtes ``univers/requests``. Référentiel, champs du jour et change sont estimés : les
relevés ne les détaillent pas.

    python -m dl.consumption                    # 12 derniers mois
    python -m dl.consumption --month 2026-10    # détail d'un mois
    python -m dl.consumption --json
"""

from __future__ import annotations

import argparse
import calendar
import datetime as dt
import fnmatch
import json
import logging
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml

from . import paths, registry, smbio
from .registry import events
from .registry.model import Universe
from .store import fx as store_fx
from .store import reader as store_reader

logger = logging.getLogger("dl.consumption")

REPO = Path(__file__).resolve().parent.parent
COSTS_FILE = REPO / "config" / "field_costs.yaml"
CONFIG_FILE = REPO / "config" / "loader_config.yaml"
TZ = ZoneInfo("Europe/Paris")

# Mnémoniques du BDP de référence du loader (bloomberg_loader.REF_FIELDS, égalité vérifiée par test). Dupliqués :
# importer le loader tirerait tqdm, option_universe et index_members dans le dashboard.
REF_FIELDS = ("CRNCY", "NAME", "GICS_SECTOR_NAME", "GICS_INDUSTRY_GROUP_NAME", "GICS_INDUSTRY_NAME",
              "GICS_SUB_INDUSTRY_NAME", "CNTRY_OF_DOMICILE", "CNTRY_OF_RISK")

COMPONENTS = {
    "historique": "Champs historiques (BDH, relevés de passe)",
    "referentiel": "Référentiel (BDP, estimé)",
    "instantane": "Champs du jour (BDP, estimé)",
    "change": "Change (BDH, estimé)",
    "requetes": "Compositions d'indice (BDS, requêtes)",
}
ESTIMATED = ("referentiel", "instantane", "change")
NOT_SEEN = ("--update-universe lancé à la main (BDS INDX_MEMBERS hors file de requêtes)",
            "sondes probe_euro_credit.py et probe_iv_fields.py",
            "passes sans relevé (avant le 21/09/2026, ou --dry-run et --test)")
REQUEST_FIELDS = {"index_members": "INDX_MEMBERS", "index_members_hist": "INDX_MWEIGHT_HIST"}
REQUEST_STATUSES = ("claimed", "done", "failed", "applied", "rejected")


# -- grille ----------------------------------------------------------------

@dataclass
class Grid:
    default: int = 1
    exact: dict[str, int] = field(default_factory=dict)
    patterns: list[tuple[str, int]] = field(default_factory=list)
    reconstruction: dict = field(default_factory=dict)

    def cost(self, bbg_field: str) -> tuple[int, bool]:
        """(coût, coté) : clé exacte, puis premier motif ; à défaut le coût par défaut, non coté."""
        f = str(bbg_field).upper()
        if f in self.exact:
            return self.exact[f], True
        for pat, c in self.patterns:
            if fnmatch.fnmatchcase(f, pat):
                return c, True
        return self.default, False

    @property
    def excluded(self) -> set[str]:
        return set(self.reconstruction.get("excluded_universes") or [])


def load_grid(path: Path | str | None = None) -> Grid:
    with open(path or COSTS_FILE, encoding="utf-8") as f:
        doc = yaml.safe_load(f) or {}
    g = Grid(default=int(doc.get("default_cost", 1)), reconstruction=doc.get("reconstruction") or {})
    for key, c in (doc.get("costs") or {}).items():
        key = str(key).upper()
        if any(ch in key for ch in "*?["):
            g.patterns.append((key, int(c)))
        else:
            g.exact[key] = int(c)
    return g


def load_config(path: Path | str | None = None) -> dict:
    with open(path or CONFIG_FILE, encoding="utf-8") as f:
        return yaml.safe_load(f)


# -- registre à une rev --------------------------------------------------------

class RegistryHistory:
    """Ensemble des tickers extraits par le loader (``Universe.fetch_tickers``) à une rev passée : part du registre
    courant (ou de sa dernière copie dans ``_deleted``) et défait les changesets plus récents que la rev visée."""

    def __init__(self, universe: str, config: dict | None = None):
        self.universe = universe
        self.reg: Universe | None = _load_any(universe, config)
        css = events.list_changesets(universe, limit=1_000_000, config=config)
        self.changesets = sorted(css, key=lambda c: (c.get("rev_to") or 0, c.get("id") or ""), reverse=True)
        self.created_at = min((c.get("ts") for c in css if not c.get("rev_from")), default=None)
        self._cache: dict[int, frozenset[str] | None] = {}

    def fetch_set(self, rev: int | None) -> frozenset[str] | None:
        if self.reg is None or rev is None or rev > self.reg.rev:
            return None
        if rev not in self._cache:
            self._cache[rev] = self._at(rev)
        return self._cache[rev]

    def _at(self, rev: int) -> frozenset[str]:
        members = {m.ticker: m.fetch for m in self.reg.members}
        enabled = self.reg.fetch_enabled
        for cs in self.changesets:
            if (cs.get("rev_to") or 0) <= rev:
                break
            for op in reversed(cs.get("ops") or []):
                kind, t = op.get("op"), op.get("ticker")
                if kind == "add":
                    members.pop(t, None)
                elif kind == "remove":
                    members[t] = True
                elif kind == "fetch" and t is None or kind == "fetch_universe":
                    enabled = not op.get("enabled")
                elif kind == "fetch" and t in members:
                    members[t] = not op.get("enabled")
                elif kind in ("create", "seed"):
                    members, enabled = {}, True
            if not cs.get("rev_from"):          # changeset de création : rien avant
                members, enabled = {}, True
        return frozenset(t for t, f in members.items() if f) if enabled else frozenset()


def _load_any(universe: str, config: dict | None) -> Universe | None:
    try:
        return registry.load(universe, config)
    except (FileNotFoundError, OSError, ValueError):
        pass
    trash = paths.registry_dir(config) / "_deleted"
    copies = sorted(trash.glob(f"{universe}.*.json")) if trash.is_dir() else []
    if not copies:
        return None
    try:
        return Universe.from_dict(smbio.read_json_retry(copies[-1]))
    except (OSError, ValueError, KeyError, TypeError):
        return None


def ticker_suffix(universe: str, config: dict, reg: Universe | None) -> str:
    """Même règle que le loader (bloomberg_loader.py, __init__) : override, sinon suffixe du registre pour un univers
    hors de universes.available, sinon suffixe par défaut."""
    ov = (config.get("universe_overrides") or {}).get(universe) or {}
    if "ticker_suffix" in ov:
        return ov["ticker_suffix"]
    default = (config.get("bloomberg") or {}).get("ticker_suffix", " Equity")
    in_config = universe in ((config.get("universes") or {}).get("available") or [])
    return reg.ticker_suffix if reg is not None and not in_config else default


# -- couples par passe -------------------------------------------------------

@dataclass
class Pull:
    when: dt.datetime          # heure de Paris
    universe: str
    component: str
    ticker: str
    field: str


def _when(iso: str | None) -> dt.datetime | None:
    if not iso:
        return None
    try:
        t = dt.datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
    except ValueError:
        return None
    if t.tzinfo is None:
        t = t.replace(tzinfo=dt.timezone.utc)
    return t.astimezone(TZ)


def read_manifests(config: dict, grid: Grid) -> tuple[list[dict], int]:
    """Tous les relevés de passe Bloomberg du partage (sans les latest_*), du plus ancien au plus récent."""
    root = paths.univers_root(config) / "runs"
    out, unreadable = [], 0
    if not root.is_dir():
        return out, 0
    for d in sorted(p for p in root.iterdir() if p.is_dir() and p.name not in grid.excluded):
        for f in sorted(d.glob("*.json")):
            if f.name.startswith("latest_"):
                continue
            try:
                m = smbio.read_json_retry(f)
            except (OSError, ValueError):
                unreadable += 1
                continue
            if not isinstance(m, dict) or _when(m.get("started_at")) is None:
                unreadable += 1
                continue
            if m.get("profile") == "funds_api" or m.get("universe") in grid.excluded:
                continue
            out.append(m)
    out.sort(key=lambda m: _when(m["started_at"]))
    return out, unreadable


class Reconstructor:
    """Reconstitue les couples de chaque passe, dans l'ordre chronologique (le référentiel dépend de la passe
    précédente du même univers)."""

    def __init__(self, config: dict, grid: Grid):
        self.config, self.grid = config, grid
        self.rec = grid.reconstruction
        self.histories: dict[str, RegistryHistory] = {}
        self.prev: dict[str, frozenset[str]] = {}
        self.refdata: dict[str, object] = {}
        self.full_done: set[tuple[str, str]] = set()
        self.coverage_start: dt.datetime | None = None
        self.mismatches: list[dict] = []
        self.anonymous: list[dict] = []

    def history(self, u: str) -> RegistryHistory:
        if u not in self.histories:
            self.histories[u] = RegistryHistory(u, self.config)
        return self.histories[u]

    def _refdata(self, u: str):
        if u not in self.refdata:
            try:
                self.refdata[u] = store_reader.read_refdata(u, self.config)
            except Exception as e:     # parquet illisible : repli sur la place de cotation
                logger.warning(f"refdata {u} illisible : {e}")
                self.refdata[u] = None
        return self.refdata[u]

    def run(self, m: dict) -> list[Pull]:
        u, when = m["universe"], _when(m["started_at"])
        if self.coverage_start is None:
            self.coverage_start = when
        h = self.history(u)
        ov = (self.config.get("universe_overrides") or {}).get(u) or {}
        sfx = ticker_suffix(u, self.config, h.reg)
        fields = [r.get("bbg_field") for r in (m.get("per_field") or {}).values() if r.get("bbg_field")]
        fs = h.fetch_set(m.get("registry_rev")) if m.get("ticker_source") == "registry" else None
        n_req = int(m.get("n_requested") or 0)
        pulls: list[Pull] = []
        add = lambda comp, tickers, flds: pulls.extend(Pull(when, u, comp, t, f) for t in tickers for f in flds)

        if fs is None:
            # Tickers introuvables : n_requested couples anonymes par champ, dédoublonnés seulement dans l'univers.
            if n_req and fields:
                self.anonymous.append({"run_id": m.get("run_id"), "universe": u, "n_requested": n_req,
                                       "reason": "liste de tickers hors registre" if m.get("ticker_source") != "registry"
                                       else "rev du registre introuvable"})
                add("historique", [f"{u}#{i}" for i in range(n_req)], fields)
            return pulls
        if len(fs) != n_req:
            self.mismatches.append({"run_id": m.get("run_id"), "universe": u, "date": when.date().isoformat(),
                                    "n_requested": n_req, "reconstitue": len(fs)})
        full = [t + sfx for t in sorted(fs)]
        add("historique", full, fields)
        bench = (self.config.get("benchmarks") or {}).get(u) or (h.reg.benchmark if h.reg else None)
        if bench and fields:
            add("historique", [bench], fields)

        # Référentiel : titres entrés depuis la passe précédente ; tout l'univers à sa première passe s'il a été
        # créé pendant la période couverte, et à la première passe suivant chaque re-demande complète.
        if u in self.prev:
            new = fs - self.prev[u]
        else:
            created = _when(h.created_at)
            new = fs if created is not None and created >= self.coverage_start else frozenset()
        for d in self.rec.get("refdata_full_rerequest") or []:
            if when.date().isoformat() >= str(d) and (u, str(d)) not in self.full_done:
                self.full_done.add((u, str(d)))
                new = fs
        add("referentiel", [t + sfx for t in sorted(new)], REF_FIELDS)
        self.prev[u] = fs

        since = (self.rec.get("snapshot_since") or {}).get(u)
        snap = list((ov.get("snapshot_fields") or {}).values())
        if snap and since and when.date().isoformat() >= str(since):
            add("instantane", full, snap)

        if ov.get("fx_layer", True):
            ccys = store_fx.required_currencies(sorted(fs), self._refdata(u))
            add("change", [store_fx.fx_ticker(c) for c in ccys], ["PX_LAST"])
        return pulls


def request_pulls(config: dict) -> list[Pull]:
    out = []
    root = paths.requests_dir(config)
    for st in REQUEST_STATUSES:
        d = root / st
        for f in (sorted(d.glob("*.json")) if d.is_dir() else []):
            try:
                r = smbio.read_json_retry(f)
            except (OSError, ValueError):
                continue
            when, fld = _when(r.get("claimed_at")), REQUEST_FIELDS.get(r.get("type"))
            index = (r.get("params") or {}).get("index")
            if when and fld and index:
                out.append(Pull(when, r.get("universe") or "?", "requetes", index, fld))
    return out


# -- agrégation ------------------------------------------------------------

def _month(t: dt.datetime) -> str:
    return t.strftime("%Y-%m")


def _months_back(today: dt.date, n: int) -> list[str]:
    y, m, out = today.year, today.month, []
    for _ in range(n):
        out.append(f"{y:04d}-{m:02d}")
        y, m = (y - 1, 12) if m == 1 else (y, m - 1)
    return out[::-1]


def monthly(config: dict | None = None, months: int = 12, today: dt.date | None = None,
            grid: Grid | None = None) -> dict:
    config = config if config is not None else load_config()
    grid = grid or load_grid()
    today = today or dt.datetime.now(TZ).date()
    manifests_, unreadable = read_manifests(config, grid)
    rc = Reconstructor(config, grid)
    pulls: list[Pull] = []
    runs_by_month: dict[str, int] = defaultdict(int)
    for m in manifests_:
        pulls += rc.run(m)
        runs_by_month[_month(_when(m["started_at"]))] += 1
    pulls += request_pulls(config)
    pulls.sort(key=lambda p: p.when)

    first: dict[str, dict[tuple[str, str], Pull]] = defaultdict(dict)
    seen_by: dict[str, dict[str, set]] = defaultdict(lambda: defaultdict(set))
    for p in pulls:
        mo, key = _month(p.when), (p.ticker, p.field)
        first[mo].setdefault(key, p)
        seen_by[mo][p.universe].add(key)

    unpriced: set[str] = set()
    out_months = []
    for mo in _months_back(today, months):
        firsts = first.get(mo, {})
        y, mm = map(int, mo.split("-"))
        cutoff = min(today.day, calendar.monthrange(y, mm)[1])
        base = est = base_td = est_td = 0
        by_u: dict[str, dict] = defaultdict(lambda: {"tuples": 0, "first": 0, "estimate": 0})
        by_f: dict[str, dict] = {}
        by_c = {c: {"tuples": 0, "estimate": 0} for c in COMPONENTS}
        for (t, f), p in firsts.items():
            c, priced = grid.cost(f)
            if not priced:
                unpriced.add(f)
            base += 1
            est += c
            if p.when.day <= cutoff:
                base_td += 1
                est_td += c
            by_u[p.universe]["first"] += 1
            by_u[p.universe]["estimate"] += c
            row = by_f.setdefault(f, {"field": f, "cost": c, "priced": priced, "tuples": 0, "estimate": 0})
            row["tuples"] += 1
            row["estimate"] += c
            by_c[p.component]["tuples"] += 1
            by_c[p.component]["estimate"] += c
        for u, keys in seen_by.get(mo, {}).items():
            by_u[u]["tuples"] = len(keys)
        out_months.append({
            "month": mo, "current": mo == today.strftime("%Y-%m"),
            "covered": rc.coverage_start is not None and mo >= _month(rc.coverage_start),
            "baseline": base, "estimate": est, "ratio": round(est / base, 3) if base else None,
            "to_date": {"day": cutoff, "baseline": base_td, "estimate": est_td},
            "n_runs": runs_by_month.get(mo, 0),
            "by_universe": sorted(({"universe": u, "tuples": v["tuples"], "shared": v["tuples"] - v["first"],
                                    "estimate": v["estimate"]} for u, v in by_u.items()),
                                  key=lambda r: -r["estimate"]),
            "by_field": sorted(by_f.values(), key=lambda r: -r["estimate"]),
            "by_component": [{"component": c, "label": COMPONENTS[c], "estimated": c in ESTIMATED, **v}
                             for c, v in by_c.items()],
        })
    return {
        "generated_at": dt.datetime.now(TZ).isoformat(timespec="seconds"),
        "today": today.isoformat(),
        "coverage_start": rc.coverage_start.date().isoformat() if rc.coverage_start else None,
        "n_manifests": len(manifests_), "unreadable": unreadable,
        "months": out_months,
        "mismatches": rc.mismatches[-50:], "n_mismatches": len(rc.mismatches),
        "anonymous": rc.anonymous[-50:],
        "unpriced_fields": sorted(unpriced),
        "hypotheses": {"reconstruction": grid.reconstruction, "components": COMPONENTS,
                       "estimated": list(ESTIMATED), "not_seen": list(NOT_SEEN), "default_cost": grid.default},
    }


def cache_key(config: dict | None = None) -> str:
    """Change dès qu'un relevé, un registre, une requête ou la grille change."""
    parts = []
    root = paths.univers_root(config)
    for sub in ("runs", "registry", "requests"):
        d = root / sub
        if d.is_dir():
            files = [f for f in d.glob("**/*.json") if not f.name.startswith("latest_")]
            parts.append(f"{len(files)}:{max((f.name for f in files), default='')}")
    try:
        parts.append(str(int(COSTS_FILE.stat().st_mtime)))
    except OSError:
        pass
    parts.append(dt.datetime.now(TZ).date().isoformat())
    import hashlib
    return hashlib.sha1("|".join(parts).encode()).hexdigest()[:16]


# -- CLI -------------------------------------------------------------------

def _fmt(n) -> str:
    return f"{n:,}".replace(",", " ") if isinstance(n, int) else ("—" if n is None else str(n))


def render(rep: dict, month: str | None = None) -> str:
    lines = [f"Consommation Bloomberg reconstituée (relevés depuis {rep['coverage_start'] or '—'}, "
             f"{rep['n_manifests']} relevés, {rep['unreadable']} illisibles)", "",
             f"{'Mois':<9} {'Passes':>6} {'Baseline':>10} {'Estimation':>11} {'Rapport':>8}"]
    for m in rep["months"]:
        if not m["covered"] and not m["baseline"]:
            continue
        tag = " (en cours)" if m["current"] else ""
        lines.append(f"{m['month']:<9} {m['n_runs']:>6} {_fmt(m['baseline']):>10} {_fmt(m['estimate']):>11} "
                     f"{(m['ratio'] or 0):>8.2f}{tag}")
    sel = next((m for m in rep["months"] if m["month"] == month), None) if month else \
        next((m for m in reversed(rep["months"]) if m["current"]), None)
    if sel:
        lines += ["", f"Détail {sel['month']}", f"  {'Composante':<46} {'Couples':>9} {'Estimation':>11}"]
        lines += [f"  {c['label']:<46} {_fmt(c['tuples']):>9} {_fmt(c['estimate']):>11}" for c in sel["by_component"]]
        lines += ["", f"  {'Univers':<22} {'Couples':>9} {'Partagés':>9} {'Estimation':>11}"]
        lines += [f"  {u['universe']:<22} {_fmt(u['tuples']):>9} {_fmt(u['shared']):>9} {_fmt(u['estimate']):>11}"
                  for u in sel["by_universe"]]
        lines += ["", f"  {'Champ':<34} {'Coût':>5} {'Couples':>9} {'Estimation':>11}"]
        lines += [f"  {f['field']:<34} {f['cost']:>5}{'' if f['priced'] else '*'} {_fmt(f['tuples']):>9} "
                  f"{_fmt(f['estimate']):>11}" for f in sel["by_field"]]
    if rep["unpriced_fields"]:
        lines += ["", "* sans coût dans config/field_costs.yaml : " + ", ".join(rep["unpriced_fields"])]
    if rep["n_mismatches"]:
        lines += ["", f"{rep['n_mismatches']} passe(s) où le registre reconstitué diffère de n_requested "
                      "(dernières : " + ", ".join(f"{x['universe']} {x['date']} {x['reconstitue']}/{x['n_requested']}"
                                                  for x in rep["mismatches"][-5:]) + ")"]
    lines += ["", "Estimés : référentiel, champs du jour, change. Non vus : " + " ; ".join(NOT_SEEN)]
    return "\n".join(lines)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--month", help="AAAA-MM : détail de ce mois (défaut : mois en cours)")
    ap.add_argument("--months", type=int, default=12)
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--config", default=None)
    a = ap.parse_args(argv)
    rep = monthly(load_config(a.config), months=a.months)
    print(json.dumps(rep, ensure_ascii=False, indent=1, default=str) if a.json else render(rep, a.month))
    return 0


if __name__ == "__main__":
    sys.exit(main())
