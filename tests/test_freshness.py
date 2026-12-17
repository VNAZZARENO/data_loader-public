# tests/test_freshness.py
import datetime as dt
import json

import pandas as pd
import pytest

from dl import freshness, manifests, paths, versions
from dl.store import writer

UTC = dt.timezone.utc


def _paris(y, m, d, h, mi):
    return dt.datetime(y, m, d, h, mi, tzinfo=freshness.PARIS).astimezone(UTC)


def _px():
    return pd.DataFrame({"A": [1.0, 2.0]}, index=pd.bdate_range("2026-12-01", periods=2))


def test_run_marks_ready_and_versions(share):
    with freshness.run("u", run_id="r1", fields_total=2, now=_paris(2026, 12, 3, 18, 25)) as p:
        writer.upsert_long("u", "raw", "price", _px())
        p.progress(1)
        assert json.loads((paths.runs_dir("u") / "current.json").read_text())["fields_done"] == 1
        p.status = "ok"
    ready = freshness.read_ready("u")
    assert ready["data_version"] == "2026-12-03.1" and ready["status"] == "ok" and ready["files"] == 1
    assert not (paths.runs_dir("u") / "current.json").exists()
    assert versions.list_versions("u") == ["2026-12-03.1"]
    assert [h["data_version"] for h in freshness.history("u")] == ["2026-12-03.1"]


def test_failed_or_raising_pass_writes_no_marker(share):
    with freshness.run("u", run_id="r1") as p:
        p.status = "failed"
    with pytest.raises(RuntimeError), freshness.run("u", run_id="r2"):
        raise RuntimeError("boum")
    assert freshness.read_ready("u") is None and not (paths.runs_dir("u") / "current.json").exists()


def test_expected_time_median_override_and_min_history(share):
    cfg = {}
    assert freshness.expected_time("u", cfg) is None
    for i, (h, m) in enumerate([(18, 20), (18, 25), (18, 30), (18, 22), (18, 40)]):
        freshness.mark_ready("u", run_id=f"r{i}", status="ok", now=_paris(2026, 11, 23 + i, h, m))   # lun -> ven
    assert freshness.expected_time("u", cfg) == "18:40"               # médiane 18:25 + 15 min
    cfg = {"universe_overrides": {"u": {"ready_by": "19:00"}}}
    assert freshness.expected_time("u", cfg) == "19:00"


def _five_days(u="u"):
    for i in range(5):
        freshness.mark_ready(u, run_id=f"r{i}", status="ok", now=_paris(2026, 11, 23 + i, 18, 10))


@pytest.mark.parametrize("hour,state", [(17, "attendu"), (19, "en_retard")])
def test_status_waiting_or_late(share, hour, state):
    _five_days()
    s = freshness.status("u", {}, now=_paris(2026, 12, 3, hour, 0))
    assert s["state"] == state and s["expected"] == "18:25"


def test_status_ready_partial_running_failed(share):
    _five_days()
    now = _paris(2026, 12, 3, 18, 30)
    freshness.mark_ready("u", run_id="p", status="partial", now=_paris(2026, 12, 3, 18, 20))
    assert freshness.status("u", {}, now=now)["state"] == "partiel"
    with freshness.run("u", run_id="c", fields_total=4, now=now) as p:
        p.progress(2)
        s = freshness.status("u", {}, now=now)
        assert s["state"] == "en_cours" and s["current"]["fields_done"] == 2
        p.status = "failed"


def test_status_failed_today(share):
    _five_days()
    m = manifests.RunManifest(universe="u", profile="default")
    m.started_at = _paris(2026, 12, 3, 17, 50).isoformat()
    m.finish("boum")
    manifests.write(m)
    assert freshness.status("u", {}, now=_paris(2026, 12, 3, 19, 0))["state"] == "echec"


def test_status_off_schedule_and_no_history(share):
    assert freshness.status("u", {}, now=_paris(2026, 12, 3, 19, 0))["state"] == "sans_historique"
    cfg = {"universe_overrides": {"u": {"ready_schedule": "manual"}}}
    assert freshness.status("u", cfg, now=_paris(2026, 12, 3, 19, 0))["state"] == "hors_cadence"
    _five_days()
    assert freshness.status("u", {}, now=_paris(2026, 12, 5, 19, 0))["state"] == "hors_cadence"   # samedi


def test_abandoned_pass_is_not_running(share):
    _five_days()
    d = paths.runs_dir("u")
    (d / "current.json").write_text(json.dumps({"run_id": "x", "updated_at": _paris(2026, 12, 3, 8, 0).isoformat(),
                                               "fields_done": 1, "fields_total": 3}))
    assert freshness.status("u", {}, now=_paris(2026, 12, 3, 19, 0))["state"] == "en_retard"


def test_manifest_history_ignores_freshness_files(share):
    m = manifests.RunManifest(universe="u", profile="default")
    m.finish()
    manifests.write(m)
    freshness.mark_ready("u", run_id=m.run_id, status="ok")
    (paths.runs_dir("u") / "current.json").write_text("{}")
    assert [h["run_id"] for h in manifests.history("u")] == [m.run_id]
