# tests/test_catalog.py
import datetime as dt

import numpy as np
import pandas as pd

from dl import catalog, freshness, registry
from dl.consumers import Doc
from dl.registry import ops
from dl.store import writer


def test_build_and_refresh(share):
    registry.save(ops.create("u", ["AAA FP", "BBB GY"], date="2025-01-02"), None)
    idx = pd.bdate_range("2024-01-01", "2026-12-03")
    writer.upsert_long("u", "raw", "price", pd.DataFrame({"AAA FP": 100 + np.arange(len(idx), dtype=float)}, index=idx))
    cfg = {"fields": {"price": "PX_LAST"}}
    doc = Doc({"v5": {"reads": [{"universe": "u", "fields": ["price"]}]}})
    rows = catalog.build("u", cfg, doc, today=dt.date(2026, 12, 3))
    r = next(x for x in rows if x["field"] == "price" and x["layer"] == "raw")
    assert r["source"] == "PX_LAST" and r["first"] == "2024-01-01" and r["last"] == "2026-12-03"
    assert r["coverage"] == 0.5 and r["n_active"] == 2 and r["cost"] == 1 and r["readers"] == ["v5"]
    assert r["description"]                                    # price est décrit dans field_descriptions.yaml


def test_mark_ready_refreshes_catalog(share):
    writer.upsert_long("u", "raw", "price", pd.DataFrame({"A": [1.0]}, index=pd.bdate_range("2026-12-01", periods=1)))
    freshness.mark_ready("u", run_id="r", status="ok")
    assert [r["field"] for r in catalog.load("u")] == ["price"]
