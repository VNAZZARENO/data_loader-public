import pandas as pd
import pytest

from dl import descriptions, registry, search
from dl.registry import ops
from dl.store import writer


@pytest.fixture
def catalog(share):
    """Trois univers : un indice actions, une liste macro sans suffixe, des convertibles en ISIN."""
    u = ops.create("eq", ["AIR FP", "MC FP", "AMCR UN", "OLD GY"], label="Actions Europe", date="2025-01-02")
    u, _ = ops.deprecate(u, "OLD GY", date="2025-06-30")
    registry.save(u, None)
    registry.save(ops.create("macro", ["GTDEM10Y Govt", "VIX Index", "AIR FP Equity"], label="Macro",
                             ticker_suffix="", date="2025-01-02"), None)
    registry.save(ops.create("cb", ["XX0000000012"], label="Convertibles", ticker_suffix=" Corp",
                             date="2025-01-02"), None)
    writer.write_refdata("eq", pd.DataFrame({"name": ["Airbus SE", "LVMH Moët Hennessy", "Amcor PLC", "Oldco AG"],
                                             "sector": ["Industrials", "Consumer Discretionary", "Materials", None],
                                             "currency": ["EUR", "EUR", "USD", "EUR"]},
                                            index=["AIR FP", "MC FP", "AMCR UN", "OLD GY"]))
    descriptions.set_many({"GTDEM10Y Govt": "Taux souverain allemand 10 ans (Bund)",
                           "VIX Index": "Volatilité implicite du S&P 500"})
    return search.build_index()


def tickers(res):
    return [h["ticker"] for h in res["hits"]]


def test_exact_ticker_with_or_without_yellow_key(catalog):
    for q in ("AIR FP", "air fp equity", "  AIR   FP "):
        res = search.search(q, catalog)
        assert tickers(res)[0] == "AIR FP Equity" and res["hits"][0]["match"] == "ticker"


def test_ticker_shared_by_two_universes_is_one_hit(catalog):
    hit = search.search("AIR FP", catalog)["hits"][0]
    assert sorted(x["universe"] for x in hit["universes"]) == ["eq", "macro"]
    assert hit["name"] == "Airbus SE"                     # macro n'a pas de refdata : nom repris de eq


def test_root_does_not_catch_other_roots(catalog):
    res = search.search("MC", catalog)
    assert tickers(res)[0] == "MC FP Equity"
    assert "AMCR UN Equity" not in tickers(res)[:1]


def test_name_with_accents_and_typo(catalog):
    assert tickers(search.search("lvmh moet", catalog))[0] == "MC FP Equity"
    assert tickers(search.search("Airbuss", catalog))[0] == "AIR FP Equity"


def test_description_and_natural_language(catalog):
    assert tickers(search.search("bund 10 ans", catalog))[0] == "GTDEM10Y Govt"
    assert tickers(search.search("est-ce qu'on a la volatilité implicite ?", catalog))[0] == "VIX Index"


def test_deprecated_filter(catalog):
    assert "OLD GY Equity" in tickers(search.search("oldco", catalog))
    assert "OLD GY Equity" not in tickers(search.search("oldco", catalog, deprecated=False))
    st = search.search("OLD GY", catalog)["hits"][0]["universes"][0]
    assert st["status"] == "deprecated" and st["exit"] == "2025-06-30"


def test_isin_matches_ticker_and_resolution(catalog):
    res = search.search("XX0000000012", catalog, isin_resolver=lambda isin: None)
    assert tickers(res) == ["XX0000000012 Corp"]
    res = search.search("XX0000000011", catalog, isin_resolver=lambda isin: "AIR FP Equity")
    assert res["isin"] == {"isin": "XX0000000011", "ticker": "AIR FP Equity"}
    assert tickers(res)[0] == "AIR FP Equity"


def test_isin_resolver_down_is_reported(catalog):
    def down(isin):
        raise OSError("refused")
    res = search.search("XX0000000015", catalog, isin_resolver=down)
    assert res["hits"] == [] and "injoignable" in res["isin"]["error"]


def test_no_match_and_limit(catalog):
    assert search.search("zzzz qqqq", catalog)["hits"] == []
    assert search.search("", catalog)["hits"] == []
    assert len(search.search("FP", catalog, limit=1)["hits"]) == 1


def test_find_ticker(catalog):
    assert search.find(catalog, "air fp")["ticker"] == "AIR FP Equity"
    assert search.find(catalog, "GTDEM10Y Govt")["ticker"] == "GTDEM10Y Govt"
    assert search.find(catalog, "NOPE FP") is None


def test_fund_lines_rank_after_ticker_and_lend_their_name(share):
    registry.save(ops.create("eq", ["AAPL US"], date="2025-01-02"), None)
    registry.save(ops.create("fund_data", ["FUND_A:AAPL US"], ticker_suffix="", date="2025-01-02"), None)
    writer.write_refdata("fund_data", pd.DataFrame({"name": ["Apple Inc"]}, index=["FUND_A:AAPL US"]))
    res = search.search("apple", search.build_index())
    assert tickers(res) == ["AAPL US Equity", "FUND_A:AAPL US"]
    assert res["hits"][0]["name"] == "Apple Inc" and res["hits"][1]["fund_line"] == "FUND_A"


def test_isin_resolution_keeps_only_the_resolved_ticker(catalog):
    res = search.search("XX0000000011", catalog, isin_resolver=lambda isin: "MC FP Equity")
    assert tickers(res) == ["MC FP Equity"]
