"""Demo data provider with the xbbg.blp interface: deterministic synthetic series, no Bloomberg needed.

Each (ticker, field) follows a geometric random walk seeded by crc32(ticker, field), drawn on a fixed
calendar: two overlapping windows return the same values, like a real historical database.

Fournisseur de démonstration au format xbbg.blp : séries synthétiques déterministes, sans Bloomberg.
"""
from __future__ import annotations

import zlib

import numpy as np
import pandas as pd

_EXCH = ["FP", "GY", "NA", "IM", "SQ", "LN", "SE", "BB"]
_CCY = {"FP": "EUR", "GY": "EUR", "NA": "EUR", "IM": "EUR", "SQ": "EUR", "BB": "EUR", "LN": "GBp", "SE": "CHF"}
DEMO_TICKERS = [f"ACM{i} {_EXCH[(i - 1) % len(_EXCH)]}" for i in range(1, 51)]
_CALENDAR = pd.bdate_range("2010-01-01", "2030-12-31")
# initial level, annual drift, annual volatility
_PROFILES = {"PX_LAST": (50.0, 0.06, 0.25), "PX_TO_BOOK_RATIO": (2.0, 0.0, 0.15), "IS_EPS": (3.0, 0.04, 0.10)}


def _seed(*parts: str) -> int:
    return zlib.crc32("|".join(parts).encode())


class DemoBlp:
    def __init__(self, seed: int = 7):
        self.seed = seed
        self._cache: dict[tuple[str, str], np.ndarray] = {}

    def _path(self, ticker: str, field: str) -> np.ndarray:
        key = (ticker, field)
        if key not in self._cache:
            level, mu, sigma = _PROFILES.get(field, (100.0, 0.0, 0.20))
            rng = np.random.default_rng(_seed(str(self.seed), ticker, field))
            if ticker.endswith(" Curncy"):  # FX rate: close to 1, low volatility
                level, mu, sigma = 0.8 + rng.random() * 0.4, 0.0, 0.06
            else:
                level *= 0.5 + rng.random() * 1.5
            dt = 1 / 252
            shocks = rng.standard_normal(len(_CALENDAR)) * sigma * np.sqrt(dt) + (mu - sigma**2 / 2) * dt
            self._cache[key] = level * np.exp(np.cumsum(shocks))
        return self._cache[key]

    def bdh(self, tickers, flds, start_date, end_date, **kw):
        mask = (_CALENDAR >= pd.Timestamp(start_date)) & (_CALENDAR <= pd.Timestamp(end_date))
        idx = _CALENDAR[mask]
        cols = {(t, f): self._path(t, f)[mask] for t in tickers for f in flds}
        if not cols:
            return pd.DataFrame()
        df = pd.DataFrame(cols, index=idx)
        df.columns = pd.MultiIndex.from_tuples(df.columns)
        return df

    def bds(self, index, field, **kw):
        return pd.DataFrame({"member_ticker_and_exchange_code": DEMO_TICKERS})

    def bdp(self, tickers, flds, **kw):
        def val(t, f):
            parts = t.split()
            exch = parts[1] if len(parts) > 1 else "FP"
            return {"CRNCY": _CCY.get(exch, "EUR"), "NAME": f"Demo {parts[0]}"}.get(f)
        return pd.DataFrame.from_dict({t: {f.lower(): val(t, f) for f in flds} for t in tickers}, orient="index")
