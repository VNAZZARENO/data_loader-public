# tests/test_reads.py
import datetime as dt

from dl import paths, reads


def test_log_flush_and_read_back(share):
    reads.log({"route": "data", "consumer": "strategy_a_shadow", "universe": "sxxr", "fields": ["price"],
               "ts": "2026-12-03T17:45:00+00:00"})
    reads.log({"route": "data", "consumer": None, "client": "203.0.113.37", "universe": "sxxr",
               "ts": "2026-12-03T17:41:00+00:00"})
    assert reads.flush() == 2 and reads.flush() == 0
    assert (paths.univers_root() / "reads" / "2026-12.jsonl").is_file()
    got = reads.journal(since=dt.datetime(2026, 12, 1, tzinfo=dt.timezone.utc))
    assert [r["consumer"] for r in got] == [None, "strategy_a_shadow"]      # trié par heure


def test_fallback_lines_are_read_too(share):
    reads.log_fallback({"route": "partage", "consumer": "x", "universe": "u", "ts": "2026-12-03T10:00:00+00:00"})
    assert [r["route"] for r in reads.journal()] == ["partage"]


def test_since_filters_and_purge(share):
    reads.log({"route": "data", "ts": "2025-10-01T10:00:00+00:00"})
    reads.log({"route": "data", "ts": "2026-12-01T10:00:00+00:00"})
    reads.flush()
    assert len(reads.journal(since=dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc))) == 1
    assert reads.purge(today=dt.date(2026, 12, 4)) == ["2025-10.jsonl"]


def test_flush_failure_keeps_the_queue(share, monkeypatch):
    reads.log({"route": "data", "ts": "2026-12-03T10:00:00+00:00"})
    real = reads._append
    monkeypatch.setattr(reads, "_append", lambda *a: (_ for _ in ()).throw(OSError("partage absent")))
    import pytest
    with pytest.raises(OSError):
        reads.flush()
    monkeypatch.setattr(reads, "_append", real)
    assert reads.flush() == 1


from dl.consumers import Doc

NOW = dt.datetime(2026, 12, 4, 12, 0, tzinfo=dt.timezone.utc)


def _doc():
    return Doc({
        "v5": {"label": "Strategy A", "reads": [{"universe": "sxxr", "artefact": "api", "fields": ["price"]}]},
        "vigie": {"reads": [{"universe": "sxxr", "artefact": "api", "fields": ["price"]}]},
        "conv": {"reads": [{"universe": "sxxr", "artefact": "api", "fields": ["EPS"]}]},
        "attr": {"reads": [{"universe": "sxxr", "artefact": "xlsx", "fields": ["benchmark"], "migration": "en_cours"},
                           {"universe": "igv", "artefact": "xlsx"}]},
    })


def test_summary_findings(share):
    for r in ({"consumer": "v5", "universe": "sxxr", "fields": ["price"]},
              {"consumer": "vigie", "universe": "sxxr", "fields": ["price", "shares_out"]},
              {"consumer": None, "client": "203.0.113.37", "universe": "sxxr", "fields": ["price", "EPS"]},
              {"consumer": "v5", "universe": "igv", "fields": ["price"]},
              {"consumer": "dashboard", "universe": "sxxr", "fields": ["price"]}):
        reads.log({"route": "data", "ts": "2026-12-03T17:41:00+00:00", "data_version": "2026-12-03.1", "ready": True, **r})
    reads.flush()
    s = reads.summary(_doc(), now=NOW)
    kinds = {(f["kind"], f["who"], f["universe"]) for f in s["findings"]}
    assert ("non_declare", "203.0.113.37", "sxxr") in kinds
    assert ("non_declare", "v5", "igv") in kinds
    assert ("champ_non_declare", "vigie", "sxxr") in kinds
    assert ("jamais_vu", "conv", "sxxr") in kinds
    assert ("champ_non_declare", "v5", "sxxr") not in kinds
    assert not [f for f in s["findings"] if f["who"] == "dashboard"]      # le dashboard ne compte pas
    t = s["tiles"]
    assert t["declared"] == 5 and t["seen"] == 2 and t["off_api"] == 2 and t["never_seen"] == 1
    assert t["migration"] == {"total": 2, "migre": 0, "en_cours": 1, "a_faire": 1}
    ip = next(f for f in s["findings"] if f["who"] == "203.0.113.37")
    assert "artefact: api" in ip["yaml"] and "fields: [EPS, price]" in ip["yaml"]
    assert s["since"].startswith("2026-12-03") and s["window_full"] is False


def test_summary_ignores_old_lines(share):
    reads.log({"route": "data", "consumer": "zzz", "universe": "sxxr", "ts": "2026-11-01T10:00:00+00:00"})
    reads.flush()
    s = reads.summary(_doc(), now=NOW)
    assert not [f for f in s["findings"] if f["who"] == "zzz"]
    assert s["window_full"] is True
