"""Recherche transverse aux univers : « ce ticker existe-t-il déjà, et où ? »

Un index en mémoire, une entrée par ticker Bloomberg complet (clé jaune comprise), avec la
liste des univers qui le portent. Nom, secteur et devise viennent du référentiel du store
(``_refdata.parquet``) ; un ticker sans nom dans son univers prend celui qu'il a ailleurs.
La description vient du catalogue partagé (``dl.descriptions``).

Classement, du plus fort au plus faible : ticker exact (avec ou sans clé jaune), racine du
ticker (« MC » -> « MC FP », jamais « AMCR UN »), nom, mots de la description, du secteur
ou de l'univers, correspondance partielle, puis approchée (fautes de frappe, ``difflib``).
Un ISIN est cherché tel quel (les convertibles ont l'ISIN pour ticker) puis résolu en
ticker par EsgService.
"""

from __future__ import annotations

import difflib
import json
import logging
import re
import threading
import time
import unicodedata
import urllib.parse
import urllib.request

from . import descriptions, registry, store

logger = logging.getLogger(__name__)

YELLOW_KEYS = {"EQUITY", "INDEX", "CURNCY", "GOVT", "CORP", "COMDTY", "MTGE", "MUNI", "PFD"}
# mots vides des questions en langage naturel (français et anglais), une fois repliés
STOPWORDS = set("""
A AU AUX AVEC AVOIR AVONS AVEZ CE CES CET CETTE D DANS DE DEJA DES DONNEE DONNEES DU EN ET EST
EXISTE EXISTENT IL ILS L LA LE LES LEUR MA ME MES MON NOUS ON OU PAR PAS POUR QU QUE QUEL QUELLE
QUELS QUELLES QUI SA SE SERIE SERIES SES SI SON SUR T TICKER TICKERS UN UNE Y
AN AND ANY ARE DO DOES FOR HAVE IN IS IT OF ON THE WE
""".split())
FUND_LINE = re.compile(r"^([A-Z0-9_]{2,8}):(.+)$")
ISIN = re.compile(r"^[A-Z]{2}[A-Z0-9]{9}[0-9]$")
DEFAULT_esgservice_URL = "http://localhost:7003"


def fold(text: str | None) -> str:
    """Majuscules, sans accents ni ponctuation, espaces normalisés : 'Moët-Hennessy' -> 'MOET HENNESSY'."""
    s = unicodedata.normalize("NFKD", str(text or ""))
    s = "".join(c for c in s if not unicodedata.combining(c)).upper()
    return " ".join(re.sub(r"[^A-Z0-9]+", " ", s).split())


def _base(folded_ticker: str) -> str:
    """Ticker replié sans sa clé jaune : 'AIR FP EQUITY' -> 'AIR FP'."""
    parts = folded_ticker.split()
    return " ".join(parts[:-1]) if len(parts) > 1 and parts[-1] in YELLOW_KEYS else folded_ticker


def _tokens(folded_query: str) -> list[str]:
    return [t for t in folded_query.split() if t not in STOPWORDS and t not in YELLOW_KEYS]


# -- index -------------------------------------------------------------------

def build_index(config: dict | None = None) -> dict:
    """{'universes': {id: {...}}, 'tickers': [entrée par ticker], 'vocab': {mot: [indices]}, 'errors': [...]}."""
    descs = descriptions.load(config)
    universes, by_key, errors = {}, {}, []
    for name in registry.list_universes(config):
        try:
            u = registry.load(name, config)
            ref = store.read_refdata(name, config)
            fields = store.fields(name, "raw", config)
        except Exception as e:   # un univers illisible ne doit pas priver la recherche des autres
            errors.append(f"{name}: {type(e).__name__}: {e}")
            continue
        universes[name] = {"universe": name, "label": u.name or name, "description": u.description,
                           "kind": u.kind, "fields": fields}
        cols = set(ref.columns)
        for m in u.members:
            full = m.ticker + (u.ticker_suffix or "")
            key = fold(full)
            e = by_key.get(key)
            if e is None:
                e = by_key[key] = {"ticker": full, "key": key, "base": _base(key), "name": "", "sector": "",
                                   "currency": "", "asset_type": "", "description": descs.get(full, ""),
                                   "universes": []}
            if m.ticker in ref.index:
                row = ref.loc[m.ticker]
                for field, col in (("name", "name"), ("sector", "sector"), ("currency", "currency"),
                                   ("asset_type", "type_valeur")):
                    v = row[col] if col in cols else None
                    if not e[field] and isinstance(v, str) and v.strip():
                        e[field] = v.strip()
            p = m.periods[-1] if m.periods else None
            e["universes"].append({"universe": name, "label": u.name or name, "status": m.status,
                                   "fetch": bool(m.fetch and u.fetch_enabled), "ticker": m.ticker,
                                   "entry": p.entry if p else None, "exit": p.exit if p else None,
                                   "successor": m.successor, "predecessor": m.predecessor})
    entries = sorted(by_key.values(), key=lambda x: x["key"])
    # lignes de position de fund_data (« FUND_A:AIR FP ») : leur nom nomme aussi le ticker sous-jacent
    by_base = {}
    for e in entries:
        m = FUND_LINE.match(e["ticker"])
        e["fund"] = m.group(1) if m else None
        if not m:
            by_base.setdefault(e["base"], []).append(e)
    for e in entries:
        if e["fund"] and e["name"]:
            for under in by_base.get(fold(FUND_LINE.match(e["ticker"]).group(2)), []):
                under["name"] = under["name"] or e["name"]
    vocab: dict[str, list[int]] = {}
    for i, e in enumerate(entries):
        e["_name"] = fold(e["name"])
        labels = " ".join(x["label"] + " " + x["universe"] for x in e["universes"])
        e["_words"] = sorted(set(fold(" ".join((e["base"], e["name"], e["description"], e["sector"],
                                                e["asset_type"], labels))).split()))
        e["_name_words"] = e["_name"].split()
        for w in e["_words"]:
            vocab.setdefault(w, []).append(i)
    return {"universes": universes, "tickers": entries, "vocab": vocab, "errors": errors,
            "built_at": time.time()}


_cache: dict = {"index": None, "at": 0.0}
_lock = threading.Lock()


def cached_index(config: dict | None = None, ttl: float = 60.0) -> dict:
    """Index reconstruit au plus toutes les ``ttl`` secondes (~1,5 s à froid sur le partage)."""
    with _lock:
        if _cache["index"] is None or time.time() - _cache["at"] > ttl:
            _cache["index"], _cache["at"] = build_index(config), time.time()
        return _cache["index"]


def invalidate() -> None:
    with _lock:
        _cache["index"] = None


# -- recherche ---------------------------------------------------------------

def _prefix_hit(tok: str, words: list[str]) -> bool:
    return any(w == tok or (len(tok) >= 2 and w.startswith(tok)) for w in words)


def _score(e: dict, q: str, qbase: str, toks: list[str]) -> tuple[float, str]:
    if q in (e["key"], e["base"]) or qbase == e["base"]:
        return 100, "ticker"
    if e["base"].startswith(qbase + " "):
        return 80, "racine"
    if e["_name"] and e["_name"] == q:
        return 90, "nom"
    if not toks:
        return 0, ""
    if e["_name_words"] and all(_prefix_hit(t, e["_name_words"]) for t in toks):
        return 70, "nom"
    hit = [t for t in toks if _prefix_hit(t, e["_words"])]
    if len(hit) == len(toks):
        return 50, "description"
    if len(toks) >= 2 and len(hit) / len(toks) >= 0.5:
        return 20 + 20 * len(hit) / len(toks), "partiel"
    return 0, ""


def _fuzzy(index: dict, toks: list[str]) -> dict[int, float]:
    """{indice d'entrée: score} pour les entrées qui ont un mot proche de CHAQUE mot de la saisie."""
    toks = [t for t in toks if len(t) >= 4]
    if not toks:
        return {}
    vocab = index["vocab"]
    words = [w for w in vocab if len(w) >= 3]
    found = None
    for t in toks:
        close = difflib.get_close_matches(t, words, n=8, cutoff=0.8)
        ids = {}
        for w in close:
            r = difflib.SequenceMatcher(None, t, w).ratio()
            for i in vocab[w]:
                ids[i] = max(ids.get(i, 0), r)
        found = ids if found is None else {i: min(r, found[i]) for i, r in ids.items() if i in found}
        if not found:
            return {}
    return {i: 30 + 10 * r for i, r in found.items()}


def _hit(e: dict, score: float, match: str, index: dict, deprecated: bool) -> dict | None:
    unis = [dict(x, fields=index["universes"].get(x["universe"], {}).get("fields", []))
            for x in e["universes"] if deprecated or x["status"] == "active"]
    if not unis:
        return None
    if e["fund"]:
        score -= 5      # une position de fonds passe après le ticker lui-même
    return {"ticker": e["ticker"], "name": e["name"], "sector": e["sector"], "currency": e["currency"],
            "asset_type": e["asset_type"], "description": e["description"], "fund_line": e["fund"],
            "match": match, "score": round(score, 1), "universes": unis}


def _rank(index: dict, query: str, deprecated: bool, fuzzy: bool = True) -> list[dict]:
    q = fold(query)
    if not q:
        return []
    qbase, toks = _base(q), _tokens(q)
    scored = {}
    for i, e in enumerate(index["tickers"]):
        s, how = _score(e, q, qbase, toks)
        if s:
            scored[i] = (s, how)
    if fuzzy and not any(s >= 50 for s, _ in scored.values()):
        for i, s in _fuzzy(index, toks).items():
            if s > scored.get(i, (0, ""))[0]:
                scored[i] = (s, "approché")
    out = []
    for i, (s, how) in scored.items():
        h = _hit(index["tickers"][i], s, how, index, deprecated)
        if h:
            out.append(h)
    out.sort(key=lambda h: (-h["score"], -sum(x["status"] == "active" for x in h["universes"]), h["ticker"]))
    return out


def esgservice_resolver(config: dict | None = None, timeout: float = 3.0):
    """ISIN -> ticker Bloomberg via EsgService (table des sociétés : seule source qui donne l'ISIN de l'action)."""
    base = ((config or {}).get("search") or {}).get("esgservice_url", DEFAULT_esgservice_URL).rstrip("/")

    def resolve(isin: str) -> str | None:
        url = f"{base}/api/revenue/companies?search={urllib.parse.quote(isin)}&limit=5"
        with urllib.request.urlopen(url, timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8"))
        for row in data.get("data") or []:
            if str(row.get("isin") or "").strip().upper() == isin and row.get("bloomberg_ticker"):
                return " ".join(str(row["bloomberg_ticker"]).split())
        return None

    return resolve


def search(query: str, index: dict, *, limit: int = 20, deprecated: bool = True, isin_resolver=None) -> dict:
    """{'query', 'isin', 'n_hits', 'hits'} ; ``isin`` vaut None hors saisie ISIN."""
    compact = re.sub(r"\s+", "", str(query or "")).upper()
    is_isin = bool(ISIN.match(compact))
    # un ISIN proche d'un autre ISIN est un autre titre : pas de correspondance approchée
    isin_info, hits = None, _rank(index, query, deprecated, fuzzy=not is_isin)
    if is_isin:
        isin_info = {"isin": compact, "ticker": None}
        try:
            ticker = isin_resolver(compact) if isin_resolver else None
        except Exception as e:
            isin_info["error"] = f"résolution ISIN impossible, EsgService injoignable ({type(e).__name__})"
            ticker = None
        if ticker:
            isin_info["ticker"] = ticker
            seen = {h["ticker"] for h in hits}
            hits = hits + [h for h in _rank(index, ticker, deprecated, fuzzy=False)
                           if h["ticker"] not in seen and h["match"] in ("ticker", "racine")]
            hits.sort(key=lambda h: -h["score"])
    return {"query": query, "isin": isin_info, "n_hits": len(hits), "hits": hits[:max(1, limit)]}


def find(index: dict, ticker: str) -> dict | None:
    """Entrée d'un ticker, avec ou sans clé jaune ; None s'il n'est dans aucun univers."""
    q = fold(ticker)
    exact = [e for e in index["tickers"] if e["key"] == q]
    if exact:
        return exact[0]
    loose = [e for e in index["tickers"] if e["base"] == _base(q)]
    return loose[0] if len(loose) == 1 else None
