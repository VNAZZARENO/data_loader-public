"""Client de l'API de lecture v2 : la même forme de retour que ``dl.store.read``, par HTTP.

    from dl.client import read
    px = read("sxxr", "price", pit=True, start="2020-01-01")                 # DataFrame dates x tickers
    data = read("sxxr", ["price", "EPS"], wait_until_ready=True, consumer="strategy_a_shadow")

Défaut ``layer="clean"`` (``store.read`` est en ``raw``) : c'est la couche que lisent les stratégies.
API injoignable (connexion, délai, 5xx) : lecture directe du store sur le partage (``DL_SHARE_ROOT``), signalée
dans les logs et dans ``reads/_fallback``. Une erreur 4xx est levée telle quelle, jamais repliée.
"""

from __future__ import annotations

import io
import logging
import os
import time

import httpx
import pandas as pd

logger = logging.getLogger(__name__)
DEFAULT_URL = "http://localhost:7016"
READY_STATES = {"pret", "partiel"}
NO_WAIT_STATES = {"hors_cadence", "sans_historique"}   # pas de passe attendue, ou pas de référence pour l'attendre


class DataLoaderError(RuntimeError):
    def __init__(self, message: str, status: int | None = None, code: str | None = None):
        super().__init__(message)
        self.status, self.code = status, code


class _ServerError(Exception):
    """5xx de l'API ou du proxy : déclenche le repli sur le partage."""


class NotReadyError(DataLoaderError):
    def __init__(self, universe: str, st: dict):
        self.state, self.expected = st.get("state"), st.get("expected")
        self.last_version = (st.get("ready") or {}).get("data_version")
        super().__init__(f"{universe} pas prêt : état {self.state}, attendu {self.expected or 'inconnu'}, "
                         f"dernière version prête {self.last_version or 'aucune'}", code="pas_pret")


def _http(http):
    return http or httpx.Client(timeout=120.0, verify=os.environ.get("DL_API_VERIFY", "true") != "false")


def _base(base_url):
    return (os.environ.get("DL_API_URL", DEFAULT_URL) if base_url is None else base_url).rstrip("/")


def _raise_4xx(r: httpx.Response):
    try:
        body = r.json()
    except ValueError:
        body = {}
    raise DataLoaderError(body.get("message") or r.text, status=r.status_code, code=body.get("error"))


def freshness(universe: str, *, http=None, base_url=None) -> dict:
    r = _http(http).get(f"{_base(base_url)}/api/v2/freshness", params={"universe": universe})
    if 400 <= r.status_code < 500:
        _raise_4xx(r)
    r.raise_for_status()
    return r.json()


def _shape(long: pd.DataFrame, fields, wide: bool, version: str, source: str):
    if not wide:
        long.attrs.update(data_version=version, source=source)
        return long
    names = [fields] if isinstance(fields, str) else (list(fields) if fields else sorted(long["field"].unique()))
    out = {}
    for f in names:
        part = long[long["field"] == f]
        df = part.pivot(index="date", columns="ticker", values="value").sort_index() if len(part) else pd.DataFrame()
        df.index = pd.to_datetime(df.index)
        df.index.name, df.columns.name = None, None
        df.attrs.update(data_version=version, source=source)
        out[f] = df
    return out[fields] if isinstance(fields, str) else out


def _too_far(st: dict, timeout_min: float, now=None) -> bool:
    """Passe « attendue » au-delà du délai d'attente (lecture du matin pour une passe du soir) : inutile
    d'attendre, la dernière version prête (celle de la veille) est celle que le lecteur veut."""
    if st.get("state") != "attendu" or not st.get("expected"):
        return False
    from zoneinfo import ZoneInfo
    import datetime as dt
    now = (now or dt.datetime.now(dt.timezone.utc)).astimezone(ZoneInfo("Europe/Paris"))
    h, m = map(int, st["expected"].split(":"))
    return (h * 60 + m) - (now.hour * 60 + now.minute) > timeout_min


def read(universe: str, fields=None, *, tickers=None, start=None, end=None, layer: str = "clean",
         pit: bool = False, as_of: str = "latest", wait_until_ready: bool = False, timeout_min: float = 45,
         consumer: str | None = None, wide: bool = True, http=None, base_url=None, poll_s: float = 60.0):
    if wait_until_ready:
        deadline = time.monotonic() + 60 * timeout_min
        while True:
            st = freshness(universe, http=http, base_url=base_url)
            if st.get("state") in READY_STATES | NO_WAIT_STATES or _too_far(st, timeout_min):
                break
            if time.monotonic() >= deadline:
                raise NotReadyError(universe, st)
            time.sleep(poll_s)

    params = {"universe": universe, "layer": layer, "pit": str(pit).lower(), "as_of": as_of, "format": "parquet"}
    if fields:
        params["fields"] = fields if isinstance(fields, str) else ",".join(fields)
    if tickers:
        params["tickers"] = ",".join(tickers)
    if start:
        params["start"] = str(start)
    if end:
        params["end"] = str(end)
    headers = {"X-Consumer": consumer} if consumer else {}
    try:
        r = _http(http).get(f"{_base(base_url)}/api/v2/data", params=params, headers=headers)
        if 400 <= r.status_code < 500:
            _raise_4xx(r)
        if r.status_code >= 500:
            raise _ServerError(f"HTTP {r.status_code}")
    except (httpx.TransportError, _ServerError) as e:
        return _from_share(universe, fields, tickers, start, end, layer, pit, as_of, consumer, wide, e)
    long = pd.read_parquet(io.BytesIO(r.content))
    long["date"] = pd.to_datetime(long["date"])
    return _shape(long, fields, wide, r.headers.get("X-Data-Version", ""), "api")


def _from_share(universe, fields, tickers, start, end, layer, pit, as_of, consumer, wide, err):
    from . import paths, reads, store, versions

    logger.warning("API DataLoader injoignable (%s) : repli sur le partage pour %s", err, universe)
    try:
        if not paths.univers_root().is_dir():
            raise FileNotFoundError(f"{paths.univers_root()} absent")
        version = store.version_for(universe, as_of)
        got = store.read(universe, fields, layer=layer, start=start, end=end, tickers=tickers, pit_members=pit,
                         as_of=version, wide=True)
    except (OSError, LookupError) as share_err:
        raise DataLoaderError(f"API injoignable ({err}) et partage illisible ({share_err})",
                              code="injoignable") from err
    got = {fields: got} if isinstance(fields, str) else got
    try:
        reads.log_fallback({"route": "partage", "consumer": consumer, "universe": universe, "fields": list(got),
                            "layer": layer, "as_of": as_of, "data_version": version or versions.INITIAL,
                            "error": str(err)})
    except OSError:
        pass
    parts = []
    for f, df in got.items():
        lo = df.rename_axis(index="date").reset_index().melt(id_vars="date", var_name="ticker", value_name="value")
        lo.insert(2, "field", f)
        parts.append(lo.dropna(subset=["value"]))
    long = pd.concat(parts, ignore_index=True) if parts else pd.DataFrame(columns=["date", "ticker", "field", "value"])
    long["date"] = pd.to_datetime(long["date"])
    return _shape(long, fields, wide, version or versions.INITIAL, "partage")
