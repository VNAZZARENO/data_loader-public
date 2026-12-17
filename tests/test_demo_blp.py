import subprocess
import sys
from pathlib import Path

import numpy as np

from dl.demo_blp import DEMO_TICKERS, DemoBlp


def test_bdh_deterministe_et_plausible():
    flds = ["PX_LAST", "PX_TO_BOOK_RATIO", "IS_EPS"]
    a = DemoBlp().bdh(["ACM1 FP Equity"], flds, "2024-01-01", "2024-12-31")
    b = DemoBlp().bdh(["ACM1 FP Equity"], flds, "2024-01-01", "2024-12-31")
    assert a.equals(b)
    px = a[("ACM1 FP Equity", "PX_LAST")]
    assert len(px) == 262 and (px > 0).all()
    assert np.abs(np.log(px).diff().dropna()).max() < 0.2
    assert (a[("ACM1 FP Equity", "PX_TO_BOOK_RATIO")] > 0).all()


def test_fenetre_coherente_entre_deux_appels():
    full = DemoBlp().bdh(["ACM2 GY Equity"], ["PX_LAST"], "2024-01-01", "2024-12-31")
    part = DemoBlp().bdh(["ACM2 GY Equity"], ["PX_LAST"], "2024-06-03", "2024-06-28")
    assert full.loc[part.index].equals(part)


def test_bds_et_bdp():
    blp = DemoBlp()
    m = blp.bds("DEMO Index", "INDX_MEMBERS")
    assert list(m["member_ticker_and_exchange_code"]) == DEMO_TICKERS
    ref = blp.bdp(["ACM1 FP Equity"], ["CRNCY", "NAME"])
    assert ref.loc["ACM1 FP Equity", "crncy"] == "EUR"
    assert ref.loc["ACM1 FP Equity", "name"].startswith("Demo ")


def test_passe_demo_ecrit_le_store(tmp_path):
    repo = Path(__file__).resolve().parents[1]
    env = {"DL_SHARE_ROOT": str(tmp_path), "PATH": "/usr/bin:/bin", "HOME": str(tmp_path)}
    r = subprocess.run([sys.executable, "bloomberg_loader.py", "--universe", "demo", "--demo",
                        "--start-date", "2024-01-01", "--end-date", "2024-03-29"],
                       cwd=repo, env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr[-3000:]
    assert list((tmp_path / "univers" / "store" / "demo").rglob("*.parquet"))
    assert (tmp_path / "MKT_data_demo_static.xlsx").exists()
    assert not [p for p in repo.iterdir() if p.suffix == ".xlsx" or ":" in p.name]


def test_change_proche_de_un():
    fx = DemoBlp().bdh(["EURGBP Curncy"], ["PX_LAST"], "2022-01-03", "2026-12-31")[("EURGBP Curncy", "PX_LAST")]
    assert 0.5 < fx.min() and fx.max() < 2.0
