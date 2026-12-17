"""API de lecture v2 : pour les programmes, pas pour les graphes. Aucune authentification (regle maison) ;
X-Consumer identifie le lecteur sans l'authentifier. GET seulement, sauf l'acquittement d'une alerte (POST)."""

from __future__ import annotations

import hashlib
import io
import json
import time

import pandas as pd
from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse

from dl import alerts, catalog, consumers, freshness, paths, reads, registry, store, tonight, versions
from dl.registry.model import Universe

from .. import settings

router = APIRouter(prefix="/api/v2")
MAX_CELLS = 20_000_000
FORMATS, SHAPES = ("parquet", "json", "csv"), ("wide", "long")


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


async def handle_error(request: Request, exc: ApiError) -> JSONResponse:
    return JSONResponse({"error": exc.code, "message": exc.message}, status_code=exc.status)


def cfg():
    return settings.config()


def _split(s: str | None) -> list[str]:
    return [x.strip() for x in (s or "").split(",") if x.strip()]


def _consumer(request: Request, consumer: str | None) -> str | None:
    return request.headers.get("X-Consumer") or consumer or None


def _client(request: Request) -> str | None:
    return request.headers.get("X-Forwarded-For", "").split(",")[0].strip() or (request.client.host if request.client else None)


def _known(universe: str) -> bool:
    return registry.exists(universe, cfg()) or paths.store_dir(universe, cfg()).is_dir()


def _version(universe: str, as_of: str) -> str | None:
    try:
        return store.version_for(universe, as_of, cfg())
    except versions.VersionExpired as e:
        raise ApiError(410, "version_expiree", str(e))
    except LookupError as e:
        raise ApiError(404, "version_inconnue", str(e))


def _long(data: dict[str, pd.DataFrame]) -> pd.DataFrame:
    parts = []
    for f, df in data.items():
        if df.empty:
            continue
        lo = df.rename_axis(index="date").reset_index().melt(id_vars="date", var_name="ticker", value_name="value")
        lo = lo.dropna(subset=["value"])
        lo.insert(2, "field", f)
        parts.append(lo)
    out = pd.concat(parts, ignore_index=True) if parts else pd.DataFrame(columns=["date", "ticker", "field", "value"])
    out["date"] = pd.to_datetime(out["date"]).dt.date
    return out.sort_values(["field", "date", "ticker"], ignore_index=True)


def _num(v):
    return None if pd.isna(v) else float(v)


@router.get("/data")
def data(request: Request, universe: str, fields: str = "", tickers: str = "", start: str | None = None,
         end: str | None = None, layer: str = "clean", pit: bool = False, as_of: str = "latest",
         shape: str = "wide", format: str = "parquet", benchmark: bool = False, consumer: str | None = None):
    t0 = time.monotonic()
    if not _known(universe):
        raise ApiError(404, "univers_inconnu", f"Univers inconnu : {universe}")
    if layer not in store.LAYERS:
        raise ApiError(400, "couche_inconnue", f"Couche inconnue : {layer} (raw, fx_eur ou clean)")
    if format not in FORMATS or shape not in SHAPES:
        raise ApiError(400, "format_inconnu", "format : parquet, json ou csv ; shape : wide ou long")
    if pit and not registry.exists(universe, cfg()):
        raise ApiError(400, "pas_de_registre", f"{universe} n'a pas de registre : pit=true impossible")
    version = _version(universe, as_of)
    available = sorted({*store.fields(universe, layer, cfg())})
    names = _split(fields) or available
    unknown = [f for f in names if f not in available]
    if unknown:
        raise ApiError(400, "champ_inconnu",
                       f"Champ inconnu dans {universe}/{layer} : {', '.join(unknown)}. Disponibles : {', '.join(available)}")
    dv = version or versions.INITIAL
    ready = freshness.read_ready(universe, cfg())
    is_ready = bool(ready) and ready.get("data_version") == dv and freshness.status(universe, cfg())["ready_today"]
    digest = hashlib.sha1(json.dumps(sorted(request.query_params.multi_items())).encode()).hexdigest()[:12]
    etag = f'"{universe}:{dv}:{digest}"'
    headers = {"X-Data-Version": dv, "X-Ready": "true" if is_ready else "false", "ETag": etag,
               "Cache-Control": "no-cache"}
    who = {"consumer": _consumer(request, consumer), "client": _client(request), "universe": universe,
           "fields": names, "layer": layer, "as_of": as_of, "data_version": dv, "ready": is_ready}
    if request.headers.get("If-None-Match") == etag:
        reads.log({"route": "data", **who, "rows": 0, "bytes": 0, "status": 304,
                   "ms": round(1000 * (time.monotonic() - t0))})
        return Response(status_code=304, headers=headers)

    got = store.read(universe, names, layer=layer, start=start, end=end, tickers=_split(tickers) or None,
                     pit_members=pit, config=cfg(), as_of=version)
    if benchmark:
        bench = store.read_benchmark(universe, start=start, end=end, config=cfg(), as_of=version)
        for f in names:
            if f in bench.columns:
                got[f] = got[f].join(bench[[f]].rename(columns={f: "benchmark"}), how="outer")
    cells = sum(df.size for df in got.values())
    if cells > MAX_CELLS:
        raise ApiError(413, "trop_gros", f"{cells:,} cellules (limite {MAX_CELLS:,}) : découper par dates ou par champs")

    if format == "parquet":
        buf = io.BytesIO()
        _long(got).to_parquet(buf, index=False)
        body, media = buf.getvalue(), "application/vnd.apache.parquet"
    elif format == "csv":
        if shape == "wide" and len(got) == 1:
            df = next(iter(got.values())).rename_axis(index="date")
            df.index = pd.to_datetime(df.index).date
            df.index.name = "date"
            text = df.to_csv(sep=";")
        else:
            text = _long(got).to_csv(sep=";", index=False)
        body, media = text.encode("utf-8"), "text/csv; charset=utf-8"
    elif shape == "wide":
        payload = {"data_version": dv, "fields": {
            f: {"dates": [d.date().isoformat() for d in pd.to_datetime(df.index)],
                "series": {str(t): [_num(v) for v in df[t]] for t in df.columns}}
            for f, df in got.items()}}
        body, media = json.dumps(payload).encode(), "application/json"
    else:
        lo = _long(got)
        payload = {"data_version": dv, "rows": [[d.isoformat(), t, f, float(v)] for d, t, f, v in lo.itertuples(index=False)]}
        body, media = json.dumps(payload).encode(), "application/json"
    reads.log({"route": "data", **who, "rows": int(sum(len(df) for df in got.values())), "bytes": len(body),
               "status": 200, "ms": round(1000 * (time.monotonic() - t0))})
    return Response(body, media_type=media, headers=headers)


@router.get("/textes")
def textes(request: Request, universe: str, fields: str = "", tickers: str = "", start: str | None = None,
           end: str | None = None, as_of: str = "latest", consumer: str | None = None):
    """Textes datés d'un univers (store/_textes : libellé brut d'une ligne, secteur, pays, dates, notation
    moyenne, statut d'une feuille...), en long : rows = [[date, ticker, champ, texte], ...]. Le texte est
    rendu tel qu'écrit, espaces compris."""
    t0 = time.monotonic()
    if not _known(universe):
        raise ApiError(404, "univers_inconnu", f"Univers inconnu : {universe}")
    version = _version(universe, as_of)
    available = store.text_fields(universe, cfg())
    names = _split(fields) or None
    unknown = [f for f in (names or []) if f not in available]
    if unknown:
        raise ApiError(400, "champ_inconnu",
                       f"Champ texte inconnu dans {universe} : {', '.join(unknown)}. Disponibles : {', '.join(available)}")
    dv = version or versions.INITIAL
    lo = store.read_texts(universe, names, tickers=_split(tickers) or None, start=start, end=end, config=cfg(),
                          as_of=version)
    payload = {"data_version": dv, "fields": names or available,
               "rows": [[d.date().isoformat(), t, f, v] for d, t, f, v in lo.itertuples(index=False)]}
    body = json.dumps(payload, ensure_ascii=False).encode()
    reads.log({"route": "textes", "consumer": _consumer(request, consumer), "client": _client(request),
               "universe": universe, "fields": names or available, "layer": "textes", "as_of": as_of,
               "data_version": dv, "rows": len(lo), "bytes": len(body), "status": 200,
               "ms": round(1000 * (time.monotonic() - t0))})
    return Response(body, media_type="application/json", headers={"X-Data-Version": dv, "Cache-Control": "no-cache"})


def _cell(value):
    """Valeur d'instantané en JSON : nombre fini, texte tel qu'écrit, sinon null."""
    if isinstance(value, str):
        return value
    if value is None or value is pd.NaT or pd.isna(value):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return str(value)
    return number if abs(number) != float("inf") else None


@router.get("/snapshot")
def snapshot(request: Request, universe: str, fields: str = "", tickers: str = "", consumer: str | None = None):
    """Valeurs du jour d'un univers (universe_overrides.<u>.snapshot_fields, BDP), une ligne par titre avec sa date
    asof. Sans historique : chaque passe remplace la valeur du jour ; un titre absent d'une passe garde sa ligne
    précédente, et son asof. Nombres et textes tels qu'écrits, valeur absente en null."""
    t0 = time.monotonic()
    if not _known(universe):
        raise ApiError(404, "univers_inconnu", f"Univers inconnu : {universe}")
    snap = store.read_snapshot(universe, cfg())
    available = [c for c in snap.columns if c != "asof"]
    names = _split(fields) or available
    unknown = [f for f in names if f not in available]
    if unknown:
        raise ApiError(400, "champ_inconnu", f"Champ inconnu dans l'instantané de {universe} : {', '.join(unknown)}. "
                                             f"Disponibles : {', '.join(available) or 'aucun'}")
    wanted = _split(tickers)
    if wanted:
        snap = snap[snap.index.isin(wanted)]
    rows = []
    for ticker, r in snap.iterrows():
        asof = r["asof"] if "asof" in snap.columns else None
        rows.append({"ticker": str(ticker),
                     "asof": None if asof is None or pd.isna(asof) else pd.Timestamp(asof).date().isoformat(),
                     **{f: _cell(r[f]) for f in names}})
    dv = _version(universe, "latest") or versions.INITIAL
    body = json.dumps({"universe": universe, "data_version": dv, "fields": names, "rows": rows},
                      ensure_ascii=False).encode()
    reads.log({"route": "snapshot", "consumer": _consumer(request, consumer), "client": _client(request),
               "universe": universe, "fields": names, "layer": "snapshot", "as_of": "latest", "data_version": dv,
               "rows": len(rows), "bytes": len(body), "status": 200, "ms": round(1000 * (time.monotonic() - t0))})
    return Response(body, media_type="application/json", headers={"X-Data-Version": dv, "Cache-Control": "no-cache"})


@router.get("/freshness")
def freshness_route(universe: str | None = None):
    if universe:
        if not _known(universe):
            raise ApiError(404, "univers_inconnu", f"Univers inconnu : {universe}")
        return freshness.status(universe, cfg())
    return freshness.status_all(cfg())


@router.get("/versions")
def versions_route(universe: str):
    if not _known(universe):
        raise ApiError(404, "univers_inconnu", f"Univers inconnu : {universe}")
    return {"universe": universe, "versions": versions.list_versions(universe, cfg())[::-1],
            "ready": freshness.read_ready(universe, cfg()), "retention_days": versions.retention_days(cfg())}


@router.get("/membership")
def membership(request: Request, universe: str, date: str, as_of: str = "latest", consumer: str | None = None):
    if not registry.exists(universe, cfg()):
        raise ApiError(404, "univers_inconnu", f"Univers sans registre : {universe}")
    version = _version(universe, as_of)
    d = versions.registry_at(universe, version, cfg()) if version else None
    u = Universe.from_dict(d) if d else registry.load(universe, cfg())
    out = []
    for m in u.members:
        for p in m.periods:
            if (p.entry is None or p.entry <= date) and (p.exit is None or p.exit > date):
                out.append({"ticker": m.ticker, "entry": p.entry, "exit": p.exit, "fetch": m.fetch})
                break
    reads.log({"route": "membership", "consumer": _consumer(request, consumer), "client": _client(request),
               "universe": universe, "date": date, "data_version": version or versions.INITIAL})
    return {"universe": universe, "date": date, "data_version": version or versions.INITIAL,
            "registry_rev": u.rev, "members": out}


@router.get("/tonight")
def tonight_route():
    return tonight.build(cfg())


@router.get("/alerts")
def alerts_route(universe: str | None = None, status: str | None = None):
    return alerts.list_alerts(universe, status, cfg())


@router.post("/alerts/{universe}/{alert_id:path}/ack")
def ack_route(universe: str, alert_id: str):
    """Acquittement sans authentification (outil interne). L'id contient des « : » et parfois des espaces."""
    try:
        return alerts.ack(universe, alert_id, cfg())
    except KeyError:
        raise ApiError(404, "alerte_inconnue", f"Alerte inconnue : {alert_id}")


@router.get("/catalog")
def catalog_route(universe: str | None = None):
    return catalog.load(universe, cfg())


@router.get("/reads/summary")
def reads_summary(days: int = 7):
    """Lectures observées sur `days` jours comparées à consumers.yaml (dl.reads.summary)."""
    return reads.summary(consumers.load_default(), cfg(), days=days)
