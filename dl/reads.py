"""Journal des lectures de l'API v2 (et de l'ancienne route /series), comparé à config/consumers.yaml.

Une ligne JSON par lecture dans ``<partage>/univers/reads/AAAA-MM.jsonl`` ; le repli du client sur le partage
écrit au même format sous ``reads/_fallback/``. L'API met les lignes en file et un thread les écrit toutes les
5 s : la réponse n'attend pas le partage.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import threading
import time
from pathlib import Path

from . import paths

logger = logging.getLogger(__name__)
_queue: list[dict] = []
_lock = threading.Lock()
_flusher: threading.Thread | None = None


def _dir(config=None) -> Path:
    return paths.univers_root(config) / "reads"


def _now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


def _append(path: Path, lines: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        for r in lines:
            f.write(json.dumps(r, ensure_ascii=False, default=str) + "\n")


def log(record: dict, config=None) -> None:
    with _lock:
        _queue.append({"ts": _now_iso(), **record})


def flush(config=None) -> int:
    with _lock:
        batch, _queue[:] = list(_queue), []
    by_month: dict[str, list[dict]] = {}
    for r in batch:
        by_month.setdefault(r["ts"][:7], []).append(r)
    written = []
    try:
        for month, lines in by_month.items():
            _append(_dir(config) / f"{month}.jsonl", lines)
            written.append(month)
    except Exception:                       # partage indisponible : les lignes non écrites restent en file
        with _lock:
            _queue[:0] = [r for m, ls in by_month.items() if m not in written for r in ls]
        raise
    return len(batch)


def start_flusher(config_fn, every: float = 5.0) -> None:
    global _flusher
    if _flusher is not None:
        return

    def loop():
        while True:
            time.sleep(every)
            try:
                flush(config_fn())
            except Exception as e:      # le partage absent ne doit pas tuer le thread
                logger.warning("journal des lectures : %s", e)

    _flusher = threading.Thread(target=loop, name="dl-reads-flush", daemon=True)
    _flusher.start()


def log_fallback(record: dict, config=None) -> None:
    r = {"ts": _now_iso(), **record}
    _append(_dir(config) / "_fallback" / f"{r['ts'][:7]}.jsonl", [r])


def journal(config=None, since: dt.datetime | None = None) -> list[dict]:
    d = _dir(config)
    files = sorted(d.glob("*.jsonl")) + sorted((d / "_fallback").glob("*.jsonl")) if d.is_dir() else []
    out = []
    for f in files:
        if since is not None and f.stem < since.strftime("%Y-%m"):
            continue
        for line in f.read_text(encoding="utf-8").splitlines():
            if line.strip():
                r = json.loads(line)
                if since is None or dt.datetime.fromisoformat(r["ts"]) >= since:
                    out.append(r)
    return sorted(out, key=lambda r: r["ts"])


def purge(config=None, today: dt.date | None = None, months: int = 13) -> list[str]:
    today = today or dt.date.today()
    y, m = today.year, today.month - months
    while m <= 0:
        y, m = y - 1, m + 12
    limit = f"{y:04d}-{m:02d}"
    gone = []
    for f in sorted(_dir(config).glob("*.jsonl")) + sorted((_dir(config) / "_fallback").glob("*.jsonl")):
        if f.stem < limit:
            f.unlink()
            gone.append(f.name)
    return gone


OBSERVABLE = {"api"}
ROUTES = {"data", "membership", "series_v1", "partage"}
INTERNAL = {"dashboard", "dashboard_apercu"}   # le dashboard lui-même (graphes, aperçu de l'écran Données et API)
MIGRATION = ("a_faire", "en_cours", "migre")


def yaml_block(cid: str, universe: str, fields) -> str:
    """Bloc à coller dans consumers.yaml pour déclarer une lecture observée."""
    f = ", ".join(sorted(fields or []))
    return (f"  {cid}:\n    label: \"\"\n    kind: research\n    status: actif\n    reads:\n"
            f"      - {{universe: {universe}, artefact: api, fields: [{f}]}}\n")


def summary(doc, config=None, now: dt.datetime | None = None, days: int = 7) -> dict:
    """Lectures observées sur `days` jours comparées à consumers.yaml (qui reste la référence).

    Constats : lecteur ou univers non déclaré, champ lu mais non déclaré, lecture déclarée en `api` jamais vue.
    Les lectures du dashboard lui-même (INTERNAL) sont ignorées. `since` : première ligne du journal, pour
    savoir si la fenêtre est pleine (un « jamais vu » sur 3 jours de journal n'en est pas un)."""
    from .consumers import IMPLICIT_FIELDS
    now = now or dt.datetime.now(dt.timezone.utc)
    window = now - dt.timedelta(days=days)
    all_lines = journal(config, since=window - dt.timedelta(days=31))
    first = all_lines[0]["ts"] if all_lines else None
    lines = [r for r in all_lines if dt.datetime.fromisoformat(r["ts"]) >= window
             and r.get("route") in ROUTES and r.get("consumer") not in INTERNAL and r.get("universe")]
    seen: dict[tuple[str, str], dict] = {}
    for r in lines:
        who = r.get("consumer") or r.get("client") or "inconnu"
        k = (who, str(r.get("universe")))
        g = seen.setdefault(k, {"who": who, "universe": k[1], "named": bool(r.get("consumer")), "fields": set(),
                                "last": None, "data_version": None, "ready": None, "route": r.get("route"), "n": 0})
        g["fields"] |= set(r.get("fields") or [])
        g["n"] += 1
        if g["last"] is None or r["ts"] > g["last"]:
            g.update(last=r["ts"], data_version=r.get("data_version"), ready=r.get("ready"), route=r.get("route"))

    findings, declared_reads = [], []
    for cid, c in doc.consumers.items():
        for rd in c.get("reads", []) or []:
            declared_reads.append((cid, rd))
    for (who, u), g in seen.items():
        c = doc.consumers.get(who) if g["named"] else None
        rds = [rd for rd in (c or {}).get("reads", []) or [] if str(rd.get("universe")) == u]
        if not rds:
            findings.append({"kind": "non_declare", "who": who, "universe": u, "declared": None,
                             "observed": sorted(g["fields"]),
                             "yaml": yaml_block(who if g["named"] else "a_nommer", u, g["fields"])})
            continue
        decl = set().union(*[set(rd.get("fields") or []) for rd in rds])
        extra = g["fields"] - decl - IMPLICIT_FIELDS
        if decl and extra:
            findings.append({"kind": "champ_non_declare", "who": who, "universe": u, "declared": sorted(decl),
                             "observed": sorted(g["fields"]), "yaml": f"fields: [{', '.join(sorted(decl | extra))}]"})
    seen_keys = {(who, u) for (who, u), g in seen.items() if g["named"]}
    never = [(cid, rd) for cid, rd in declared_reads
             if rd.get("artefact") in OBSERVABLE and (cid, str(rd.get("universe"))) not in seen_keys]
    for cid, rd in never:
        findings.append({"kind": "jamais_vu", "who": cid, "universe": str(rd.get("universe")),
                         "declared": sorted(rd.get("fields") or []), "observed": None, "yaml": "status: dormant"})
    xlsx = [rd for _, rd in declared_reads if rd.get("artefact") == "xlsx"]
    mig = {"total": len(xlsx), "migre": 0, "en_cours": 0, "a_faire": 0}
    for rd in xlsx:
        mig[rd.get("migration") if rd.get("migration") in ("migre", "en_cours") else "a_faire"] += 1
    nd = [f for f in findings if f["kind"] == "non_declare"]
    nf = [f for f in findings if f["kind"] == "champ_non_declare"]
    tiles = {"declared": len(declared_reads), "n_consumers": len(doc.consumers),
             "seen": sum(1 for cid, rd in declared_reads if (cid, str(rd.get("universe"))) in seen_keys),
             "never_seen": len(never),
             "off_api": sum(1 for _, rd in declared_reads if rd.get("artefact") not in OBSERVABLE),
             "undeclared": len(nd) + len(nf), "unknown_reader": len(nd), "undeclared_field": len(nf),
             "migration": mig}
    readers = sorted(({**{k: v for k, v in g.items() if k != "named"}, "fields": sorted(g["fields"])}
                      for g in seen.values()), key=lambda g: g["last"] or "", reverse=True)
    order = {"non_declare": 0, "champ_non_declare": 1, "jamais_vu": 2}
    return {"tiles": tiles, "findings": sorted(findings, key=lambda f: (order[f["kind"]], f["who"], f["universe"])),
            "readers": readers, "days": days, "since": first,
            "window_full": bool(first) and dt.datetime.fromisoformat(first) <= window}
