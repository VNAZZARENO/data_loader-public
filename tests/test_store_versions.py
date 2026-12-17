# tests/test_store_versions.py
import numpy as np
import pandas as pd

from dl import registry, store, versions
from dl.registry import ops
from dl.store import writer


def _px(base, start="2026-11-02", n=10, tickers=("AAA FP", "BBB GY")):
    idx = pd.bdate_range(start, periods=n)
    return pd.DataFrame({t: base + i + np.arange(n, dtype=float) for i, t in enumerate(tickers)}, index=idx)


def test_read_as_of_returns_state_of_that_version(share):
    registry.save(ops.create("u", ["AAA FP", "BBB GY"], date="2026-01-02"), None)
    writer.upsert_long("u", "raw", "price", _px(100))
    versions.seal("u", "2026-11-13.1", registry.load("u").to_dict())
    with versions.preserving("u", "2026-11-13.1"):
        writer.upsert_long("u", "raw", "price", _px(500, start="2026-11-13", n=3))   # écrase 2026.parquet
    versions.seal("u", "2026-11-17.1", registry.load("u").to_dict())

    old = store.read("u", "price", as_of="2026-11-13.1")
    new = store.read("u", "price", as_of="latest")
    assert old.index.max() == pd.Timestamp("2026-11-13") and old.loc["2026-11-13", "AAA FP"] == 109.0
    assert new.index.max() == pd.Timestamp("2026-11-17") and new.loc["2026-11-13", "AAA FP"] == 500.0
    pd.testing.assert_frame_equal(new, store.read("u", "price"))           # latest = courant hors passe


def test_latest_during_a_pass_is_the_previous_version(share):
    writer.upsert_long("u", "raw", "price", _px(100))
    versions.seal("u", "2026-11-13.1", None)
    with versions.preserving("u", "2026-11-13.1"):
        writer.upsert_long("u", "raw", "price", _px(500, start="2026-11-13", n=3))
        during = store.read("u", "price", as_of="latest")
    assert during.index.max() == pd.Timestamp("2026-11-13") and during.loc["2026-11-13", "AAA FP"] == 109.0


def test_pit_at_a_version_uses_the_registry_of_that_version(share):
    registry.save(ops.create("u", ["AAA FP", "BBB GY"], date="2026-01-02"), None)
    writer.upsert_long("u", "raw", "price", _px(100))
    versions.seal("u", "2026-11-13.1", registry.load("u").to_dict())
    u = registry.load("u")
    gone, o = ops.deprecate(u, "BBB GY", "2026-11-05")
    registry.save(gone, u.rev, o)
    at_v = store.read("u", "price", pit_members=True, as_of="2026-11-13.1")
    now = store.read("u", "price", pit_members=True)
    assert at_v["BBB GY"].notna().all()
    assert now.loc["2026-11-10", "BBB GY"] != now.loc["2026-11-10", "BBB GY"]   # NaN après la sortie


def test_version_for(share):
    assert store.version_for("u", None) is None
    assert store.version_for("u", "latest") is None                       # aucune version prête
    versions.seal("u", "2026-11-13.1", None)
    assert store.version_for("u", "latest") == "2026-11-13.1"
    assert store.version_for("u", "2026-11-13.1") == "2026-11-13.1"


def test_refdata_and_snapshot_are_preserved(share):
    writer.write_refdata("u", pd.DataFrame({"currency": ["EUR"]}, index=["AAA FP"]))
    versions.seal("u", "2026-11-13.1", None)
    with versions.preserving("u", "2026-11-13.1"):
        writer.write_refdata("u", pd.DataFrame({"currency": ["USD"]}, index=["AAA FP"]))
    kept = versions.resolve("u", "2026-11-13.1")["_refdata.parquet"]
    assert pd.read_parquet(kept).at["AAA FP", "currency"] == "EUR"


def test_read_benchmark_as_of(share):
    from dl.store import layout
    d = layout.field_dir("u", layout.BENCHMARK, "price", None, False)
    d.mkdir(parents=True)
    writer._write_year(d / "2026.parquet", pd.DataFrame(
        {"date": pd.to_datetime(["2026-11-02"]), "ticker": ["SXXR"], "value": [1.0]}))
    versions.seal("u", "2026-11-13.1", None)
    with versions.preserving("u", "2026-11-13.1"):
        writer._write_year(d / "2026.parquet", pd.DataFrame(
            {"date": pd.to_datetime(["2026-11-02"]), "ticker": ["SXXR"], "value": [2.0]}))
    assert store.read_benchmark("u", as_of="2026-11-13.1")["price"].iloc[0] == 1.0
    assert store.read_benchmark("u")["price"].iloc[0] == 2.0
