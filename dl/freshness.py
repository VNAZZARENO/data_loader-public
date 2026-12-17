"""Signal « prêt » par univers : passe en cours (``current.json``), passe prête (``ready.json``), heure attendue.

Une passe qui écrit le store s'enveloppe dans ``freshness.run`` : ``current.json`` pendant, copie des fichiers
avant écrasement (``dl.versions``), puis, si l'appelant a posé ``status`` à ``ok`` ou ``partial`` et qu'aucune
exception n'est sortie du bloc, scellement d'une nouvelle version et ``ready.json`` (écrit en dernier).
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import statistics
from contextlib import contextmanager
from zoneinfo import ZoneInfo

from . import manifests, paths, registry, smbio, versions

PARIS = ZoneInfo("Europe/Paris")
READY, CURRENT, HISTORY_LOG = "ready.json", "current.json", "ready_history.jsonl"
ABANDON = dt.timedelta(hours=6)
MARGIN_MIN, MIN_HISTORY, WINDOW = 15, 5, 20


def _now(now=None) -> dt.datetime:
    return now or dt.datetime.now(dt.timezone.utc)


def _paris(iso_or_dt) -> dt.datetime:
    t = dt.datetime.fromisoformat(iso_or_dt) if isinstance(iso_or_dt, str) else iso_or_dt
    return t.astimezone(PARIS)


class Pass:
    def __init__(self, universe, run_id, fields_total, config, now):
        self.universe, self.run_id, self.fields_total = universe, run_id, fields_total
        self.status: str | None = None
        self._config, self._now = config, now
        self._started = _now(now).isoformat()
        self._path = paths.runs_dir(universe, config) / CURRENT

    def progress(self, done: int) -> None:
        smbio.atomic_write_json(self._path, {
            "run_id": self.run_id, "host": smbio.hostname(), "started_at": self._started,
            "updated_at": _now(self._now).isoformat(), "fields_done": done, "fields_total": self.fields_total})


@contextmanager
def run(universe: str, *, run_id: str, fields_total: int = 0, registry_universe: str | None = None,
        config: dict | None = None, now: dt.datetime | None = None):
    paths.runs_dir(universe, config).mkdir(parents=True, exist_ok=True)
    p = Pass(universe, run_id, fields_total, config, now)
    p.progress(0)
    try:
        with versions.preserving(universe, versions.latest(universe, config), config):
            yield p
    finally:
        p._path.unlink(missing_ok=True)
    if p.status in ("ok", "partial"):
        mark_ready(universe, run_id=run_id, status=p.status, registry_universe=registry_universe,
                   config=config, now=now)


def mark_ready(universe: str, *, run_id: str, status: str, registry_universe: str | None = None,
               config: dict | None = None, now: dt.datetime | None = None) -> dict:
    t = _now(now)
    today = _paris(t).date()
    reg_name = registry_universe or universe
    reg = registry.load(reg_name, config).to_dict() if registry.exists(reg_name, config) else None
    v = versions.next_version(universe, today, config)
    n = versions.seal(universe, v, reg, config)
    versions.purge(universe, today, versions.retention_days(config), config)
    rec = {"universe": universe, "data_version": v, "ready_at": t.isoformat(), "run_id": run_id,
           "status": status, "registry_rev": (reg or {}).get("rev"), "files": n}
    d = paths.runs_dir(universe, config)
    d.mkdir(parents=True, exist_ok=True)
    with open(d / HISTORY_LOG, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec) + "\n")
    smbio.atomic_write_json(d / READY, rec)
    try:
        from . import catalog
        catalog.refresh(universe, config)
    except Exception as e:                 # le catalogue ne doit jamais faire échouer un marqueur posé
        logging.getLogger(__name__).warning("catalogue %s : %s", universe, e)
    return rec


def read_ready(universe: str, config=None) -> dict | None:
    p = paths.runs_dir(universe, config) / READY
    return smbio.read_json_retry(p) if p.is_file() else None


def history(universe: str, config=None) -> list[dict]:
    p = paths.runs_dir(universe, config) / HISTORY_LOG
    if not p.is_file():
        return []
    return [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines() if line.strip()]


def _overrides(universe, config) -> dict:
    return ((config or {}).get("universe_overrides") or {}).get(universe) or {}


def expected_time(universe: str, config=None) -> str | None:
    ov = _overrides(universe, config)
    if ov.get("ready_by"):
        return str(ov["ready_by"])
    times = [_paris(h["ready_at"]) for h in history(universe, config)]
    times = [t for t in times if t.weekday() < 5][-WINDOW:]
    if len(times) < MIN_HISTORY:
        return None
    m = int(statistics.median(t.hour * 60 + t.minute for t in times)) + MARGIN_MIN
    return f"{m // 60:02d}:{m % 60:02d}"


def _current(universe, config, now) -> dict | None:
    p = paths.runs_dir(universe, config) / CURRENT
    if not p.is_file():
        return None
    c = smbio.read_json_retry(p)
    upd = c.get("updated_at") or c.get("started_at")
    return c if upd and _now(now) - dt.datetime.fromisoformat(upd) < ABANDON else None


def status(universe: str, config=None, now: dt.datetime | None = None) -> dict:
    t = _paris(_now(now))
    schedule = _overrides(universe, config).get("ready_schedule", "daily")
    expected = expected_time(universe, config)
    ready = read_ready(universe, config)
    ready_today = bool(ready) and _paris(ready["ready_at"]).date() == t.date()
    current = _current(universe, config, now)
    last = manifests.latest(universe, config=config)
    failed_today = bool(last) and last.get("status") == "failed" and \
        _paris(last.get("started_at") or "1970-01-01T00:00:00+00:00").date() == t.date()
    if current:
        state = "en_cours"
    elif ready_today:
        state = "partiel" if ready["status"] == "partial" else "pret"
    elif schedule != "daily" or t.weekday() >= 5:
        state = "hors_cadence"
    elif failed_today:
        state = "echec"
    elif expected is None:
        state = "sans_historique"
    else:
        state = "attendu" if t.strftime("%H:%M") < expected else "en_retard"
    return {"universe": universe, "state": state, "expected": expected, "schedule": schedule,
            "ready": ready, "ready_today": ready_today, "current": current}


def status_all(config=None, now: dt.datetime | None = None) -> list[dict]:
    return [status(u, config, now) for u in registry.list_universes(config)]
