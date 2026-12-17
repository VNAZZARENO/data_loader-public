"""Alertes qualité, contrôlées à la fin de chaque passe, avant le marqueur prêt, sur la couche raw.

Une alerte reste ouverte tant que la passe suivante la reproduit ; acquittée, elle se rouvre si son détail change ;
non reproduite, elle passe close (gardée 30 jours). État : <partage>/univers/alerts/<u>.json.
"""

from __future__ import annotations

import datetime as dt
import logging

import numpy as np
import pandas as pd

from . import manifests, paths, quality, registry, smbio, store

logger = logging.getLogger(__name__)
ABSENT_PASSES, FROZEN_DAYS, JUMP_SIGMA, JUMP_MIN, JUMP_WINDOW, EMPTY_DAYS, KEEP_CLOSED_DAYS = 3, 5, 6.0, 0.20, 60, 30, 30
FROZEN_MAX = 20      # figé depuis plus longtemps : état connu (délisté, suspendu), déjà dans la qualité du registre
ABSENT_LOOKBACK = 120  # jours : un ticker « absent » doit avoir eu une valeur dans le champ sur cette fenêtre
_EMPTY = {"alerts": {}, "currencies": {}}


def _path(universe, config=None):
    return paths.univers_root(config) / "alerts" / f"{universe}.json"


def load(universe: str, config=None) -> dict:
    p = _path(universe, config)
    return smbio.read_json_retry(p) if p.is_file() else {"alerts": {}, "currencies": {}}


def _alert(universe, type_, gravite, sujet, titre, detail, tickers=()):
    return {"id": f"{type_}:{universe}:{sujet}", "universe": universe, "type": type_, "gravite": gravite,
            "titre": titre, "detail": detail, "tickers": sorted(tickers)}


def _sparse(universe, config) -> set[str]:
    return set(((config or {}).get("universe_overrides") or {}).get(universe, {}).get("sparse_fields", []))


def _absent(universe, config) -> list[dict]:
    hist = [m for m in manifests.history(universe, limit=ABSENT_PASSES, config=config) if m.get("profile") != "funds_api"]
    if len(hist) < ABSENT_PASSES:
        return []
    out = []
    for field in hist[0].get("per_field", {}):
        if field in _sparse(universe, config):
            continue
        common = set.intersection(*[set((m.get("per_field", {}).get(field) or {}).get("missing") or []) for m in hist])
        if common:                        # seulement les tickers qui rendaient ce champ : un champ jamais servi n'est pas une panne
            start = (pd.Timestamp.today() - pd.Timedelta(days=ABSENT_LOOKBACK)).date().isoformat()
            had = store.read(universe, field, start=start, tickers=sorted(common), splice_renames=False, config=config)
            common = {t for t in had.columns if had[t].notna().any()}
        if common:
            out.append(_alert(universe, "absent", "crit", field,
                              f"{universe} · {len(common)} ticker(s) absent(s) de {field} depuis {ABSENT_PASSES} passes",
                              "Bloomberg ne rend rien pour ces tickers. Probable changement de code (fusion, transfert de cotation).",
                              common))
    return out


def _active(universe, config) -> list[str] | None:
    return registry.load(universe, config).fetch_tickers() if registry.exists(universe, config) else None


def _frozen_and_jumps(universe, config, today) -> list[dict]:
    out, frozen_by_field = [], {}
    ov = ((config or {}).get("universe_overrides") or {}).get(universe, {})
    start = (pd.Timestamp(today) - pd.Timedelta(days=150)).date().isoformat()
    active = _active(universe, config)
    for field in store.fields(universe, "raw", config):
        df = store.read(universe, field, start=start, splice_renames=False, config=config)
        if active is not None:
            df = df[[c for c in df.columns if c in active]]
        if df.empty:
            continue
        if ov.get("stale_tail", True) and field not in _sparse(universe, config) \
                and quality.update_frequency(df) == "quotidienne":
            tail = df.tail(FROZEN_MAX + 2)
            frozen = [t for t in df.columns if FROZEN_DAYS <= quality._flat_tail(tail[t]) <= FROZEN_MAX]
            if frozen:
                frozen_by_field[field] = frozen
        if field == "price":
            lr = np.log(df.where(df > 0)).diff()
            for t in df.columns:
                s = lr[t].dropna()
                if len(s) < JUMP_WINDOW + 1:
                    continue
                last, sd = s.iloc[-1], s.iloc[-JUMP_WINDOW - 1:-1].std()
                if sd > 0 and abs(last) > JUMP_SIGMA * sd and abs(np.expm1(last)) > JUMP_MIN:
                    day = s.index[-1].date().isoformat()
                    out.append(_alert(universe, "saut", "warn", f"{t}:{day}",
                                      f"{universe} · {t} · price {np.expm1(last):+.0%} le {day}",
                                      f"Hors de {JUMP_SIGMA:.0f} écarts-types sur {JUMP_WINDOW} jours.", [t]))
    if frozen_by_field:                  # une alerte par univers : les champs d'un titre figé se figent ensemble
        tickers = sorted({t for ts in frozen_by_field.values() for t in ts})
        fields = sorted(frozen_by_field)
        detail = " ; ".join(f"{f} : {len(frozen_by_field[f])}" for f in fields[:12]) + (" ; …" if len(fields) > 12 else "")
        out.append(_alert(universe, "fige", "warn", "quotidien",
                          f"{universe} · {len(tickers)} ticker(s) figé(s) depuis {FROZEN_DAYS} jours ou plus",
                          f"Viennent de se figer (entre {FROZEN_DAYS} et {FROZEN_MAX} jours sans variation) sur un "
                          f"champ quotidien. Par champ : {detail}.", tickers))
    return out


def _empty(universe, config, today, collected: list[str] | None = None) -> list[dict]:
    """Champ sans valeur sur les 30 jours qui précèdent la dernière date de l'univers (pas d'aujourd'hui : un
    univers en retard n'a pas tous ses champs vides, il est en retard, ce que montre déjà le registre)."""
    start = (pd.Timestamp(today) - pd.Timedelta(days=EMPTY_DAYS + 400)).date().isoformat()
    recent = {f: store.read(universe, f, start=start, splice_renames=False, config=config)
              for f in store.fields(universe, "raw", config)}
    lasts = [df.dropna(how="all").index.max() for df in recent.values() if not df.dropna(how="all").empty]
    if not lasts:
        return []
    lo = max(lasts) - pd.Timedelta(days=EMPTY_DAYS)
    out = []
    for field, df in recent.items():
        if collected and field not in collected:      # reste au store d'un champ qui n'est plus collecté
            continue
        if not df[df.index >= lo].notna().any().any():
            out.append(_alert(universe, "vide", "warn", field, f"{universe} · {field} vide sur tout l'univers",
                              f"Aucune valeur depuis {EMPTY_DAYS} jours. Champ à valider dans FLDS ou à retirer de la liste."))
    return out


def _currencies(universe, config, state) -> tuple[list[dict], dict]:
    ref = store.read_refdata(universe, config)
    now = {} if ref.empty or "currency" not in ref.columns else {str(t): str(c) for t, c in ref["currency"].dropna().items()}
    before = state.get("currencies") or {}
    out = [_alert(universe, "devise", "info", t, f"{universe} · {t} : devise changée",
                  f"{before[t]} → {c} dans le référentiel ; la couche fx_eur suit à la prochaine dérivation.", [t])
           for t, c in now.items() if t in before and before[t] != c]
    return out, now


def _xlsx_alerts(universe, check: dict | None) -> list[dict]:
    if not check:
        return []
    out = []
    if check.get("rewritten"):
        out.append(_alert(universe, "classeur_reecrit", "crit", "xlsx", f"{universe} · classeur réécrit par un autre programme",
                          f"{check.get('path')} a changé depuis la dernière passe sans que le DataLoader l'écrive. Un seul écrivain par classeur."))
    ch = check.get("layout_changed")
    if ch:
        parts = [f"colonnes ajoutées : {', '.join(ch['ajoutees'][:8])}" if ch.get("ajoutees") else "",
                 f"retirées : {', '.join(ch['retirees'][:8])}" if ch.get("retirees") else "",
                 "ordre des colonnes changé" if ch.get("ordre") else "",
                 f"feuilles : {ch['feuilles']}" if ch.get("feuilles") else ""]
        out.append(_alert(universe, "disposition", "warn", "xlsx", f"{universe} · disposition du classeur changée",
                          " ; ".join(p for p in parts if p) + ". Les lecteurs qui lisent par position peuvent casser."))
    return out


def find(universe: str, manifest: dict, config=None, today: dt.date | None = None,
         xlsx_check: dict | None = None, state: dict | None = None) -> list[dict]:
    today = today or dt.date.today()
    state = state if state is not None else load(universe, config)
    cur, _ = _currencies(universe, config, state)
    collected = list((manifest or {}).get("per_field") or {}) or None
    return (_absent(universe, config) + _frozen_and_jumps(universe, config, today)
            + _empty(universe, config, today, collected)
            + cur + _xlsx_alerts(universe, xlsx_check))


def update(universe: str, found: list[dict], config=None, now: dt.datetime | None = None,
           currencies: dict | None = None) -> dict:
    now_iso = (now or dt.datetime.now(dt.timezone.utc)).isoformat()
    state = load(universe, config)
    al = state.setdefault("alerts", {})
    seen = set()
    for a in found:
        seen.add(a["id"])
        old = al.get(a["id"])
        if old is None or old["statut"] == "close":
            al[a["id"]] = {**a, "premiere": now_iso, "derniere": now_iso, "n_passes": 1, "statut": "ouverte"}
        else:
            statut = "ouverte" if old["statut"] == "acquittee" and old["detail"] != a["detail"] else old["statut"]
            al[a["id"]] = {**old, **a, "derniere": now_iso, "n_passes": old["n_passes"] + 1, "statut": statut}
    limit = ((now or dt.datetime.now(dt.timezone.utc)) - dt.timedelta(days=KEEP_CLOSED_DAYS)).isoformat()
    for k in list(al):
        if k not in seen and al[k]["statut"] != "close":
            al[k] = {**al[k], "statut": "close", "fermee": now_iso}
        elif al[k]["statut"] == "close" and al[k].get("fermee", now_iso) < limit:
            del al[k]
    if currencies is not None:
        state["currencies"] = currencies
    smbio.atomic_write_json(_path(universe, config), state)
    return state


def check_after_pass(universe: str, manifest: dict, config=None, xlsx_check: dict | None = None) -> dict:
    try:
        state = load(universe, config)
        found = find(universe, manifest, config, xlsx_check=xlsx_check, state=state)
        _, currencies = _currencies(universe, config, state)
        return update(universe, found, config, currencies=currencies)
    except Exception as e:                    # un contrôle en panne n'empêche jamais le marqueur prêt
        logger.warning("alertes %s : %s: %s", universe, type(e).__name__, e)
        return {**_EMPTY}


def list_alerts(universe: str | None = None, status: str | None = None, config=None) -> list[dict]:
    names = [universe] if universe else sorted(p.stem for p in (paths.univers_root(config) / "alerts").glob("*.json"))
    out = [a for u in names for a in load(u, config).get("alerts", {}).values() if status in (None, a["statut"])]
    order = {"crit": 0, "warn": 1, "info": 2}
    return sorted(out, key=lambda a: (order.get(a["gravite"], 3), a["universe"], a["id"]))


def ack(universe: str, alert_id: str, config=None) -> dict:
    state = load(universe, config)
    a = state.get("alerts", {}).get(alert_id)
    if a is None:
        raise KeyError(alert_id)
    a["statut"] = "acquittee"
    smbio.atomic_write_json(_path(universe, config), state)
    return a
