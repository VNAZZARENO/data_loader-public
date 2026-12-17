# tests/test_xlsx_layout.py
import pandas as pd

from dl import registry
from dl.registry import ops
from dl.store import legacy_xlsx, writer


def test_columns_follow_registry_order_and_fingerprint_is_stable(share, tmp_path):
    registry.save(ops.create("u", ["ZZZ FP", "AAA FP", "MMM GY"], date="2025-01-02"), None)
    px = pd.DataFrame({"AAA FP": [1.0, 2.0], "MMM GY": [3.0, 4.0], "ZZZ FP": [5.0, 6.0]},
                      index=pd.bdate_range("2025-01-01", periods=2))
    writer.upsert_long("u", "raw", "price", px)
    out = tmp_path / "u.xlsx"
    legacy_xlsx.export("u", out, ["price"], {"start_date": "2025-01-01"}, tickers=["ZZZ FP", "AAA FP", "MMM GY"])
    fp = legacy_xlsx.fingerprint(out)
    assert fp["layout"]["price"] == ["ZZZ FP", "AAA FP", "MMM GY"]
    legacy_xlsx.export("u", out, ["price"], {"start_date": "2025-01-01"}, tickers=["ZZZ FP", "AAA FP", "MMM GY"])
    assert legacy_xlsx.fingerprint(out)["layout_sha"] == fp["layout_sha"]


def test_compare_layout():
    old = {"price": ["A", "B"]}
    assert legacy_xlsx.compare_layout(old, {"price": ["A", "B"]}) is None
    assert legacy_xlsx.compare_layout(old, {"price": ["B", "A"]})["ordre"] is True
    ch = legacy_xlsx.compare_layout(old, {"price": ["A", "B", "C"], "EPS": ["A"]})
    assert ch["ajoutees"] == ["C"] and ch["feuilles"] == "ajoutées : EPS"
