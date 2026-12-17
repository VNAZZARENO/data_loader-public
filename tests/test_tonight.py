# tests/test_tonight.py
import datetime as dt

import pytest

from dl import freshness, tonight
from dl.consumers import Doc


def _p(h, m, day=3):
    return dt.datetime(2026, 12, day, h, m, tzinfo=freshness.PARIS).astimezone(dt.timezone.utc)


@pytest.mark.parametrize("text,expected", [
    ("18:30 lun-ven", ("18:30", {0, 1, 2, 3, 4})),
    ("09:00 mar-sam", ("09:00", {1, 2, 3, 4, 5})),
    ("8:05 lun", ("08:05", {0})),
    ("à la demande", None),
    ("18:00 quotidien", ("18:00", {0, 1, 2, 3, 4})),
    ("09:00 mardi", ("09:00", {1})),
    ("08:50 et 08:55 lun-ven", ("08:50", {0, 1, 2, 3, 4})),
    ("10:00 lun-ven (rsync du book vers le lab a 10:05)", ("10:00", {0, 1, 2, 3, 4})),
    ("14h-18h et 20h, a :05 et :15, lun-ven", None),
    ("hebdomadaire, lundi, manuel (cron commente)", None),
    (None, None),
])
def test_parse_schedule(text, expected):
    assert tonight.parse_schedule(text) == expected


def test_planned_reads_today():
    doc = Doc({"attr": {"label": "Attribution", "schedule": "18:00 lun-ven",
                        "reads": [{"universe": "sxxr", "artefact": "xlsx"}]},
               "sat": {"schedule": "09:00 sam", "reads": [{"universe": "sxxr"}]},
               "dup": {"schedule": "18:30 lun-ven", "reads": [{"universe": "u", "artefact": "xlsx"},
                                                              {"universe": "u", "artefact": "refdata"}]}})
    got = tonight.planned_reads(doc, dt.date(2026, 12, 3))
    assert got == [{"consumer": "attr", "label": "Attribution", "universe": "sxxr", "time": "18:00", "artefact": "xlsx"},
                   {"consumer": "dup", "label": "dup", "universe": "u", "time": "18:30", "artefact": "xlsx, refdata"}]


@pytest.mark.parametrize("st,read_at,now,expected", [
    ({"ready_today": True, "ready": {"ready_at": _p(18, 25).isoformat()}}, "18:00", "19:00", "trop_tot"),
    ({"ready_today": True, "ready": {"ready_at": _p(18, 25).isoformat()}}, "18:30", "19:00", "ok"),
    ({"ready_today": False, "expected": "18:40"}, "18:00", "17:00", "trop_tot"),
    ({"ready_today": False, "expected": "18:40"}, "19:00", "17:00", "a_venir"),
    ({"ready_today": False, "expected": "18:40"}, "18:50", "18:55", "trop_tot"),
    ({"ready_today": False, "expected": None, "state": "hors_cadence"}, "18:50", "17:00", "a_venir"),
    ({"ready_today": False, "expected": None, "state": "hors_cadence"}, "09:00", "17:00", "ok"),
    ({"ready_today": False, "expected": "18:40"}, "09:40", "17:00", "veille"),
    ({"ready_today": True, "ready": {"ready_at": _p(18, 25).isoformat()}}, "09:00", "19:00", "veille"),
    ({"ready_today": False, "expected": None, "state": "sans_historique"}, "18:00", "19:00", "inconnu"),
    ({"ready_today": False, "expected": None, "state": "en_cours"}, "18:00", "19:00", "trop_tot"),
])
def test_verdict(st, read_at, now, expected):
    assert tonight.verdict(read_at, st, now) == expected


def test_build(share):
    for i in range(5):
        freshness.mark_ready("sxxr", run_id=f"r{i}", status="ok",
                             now=dt.datetime(2026, 11, 23 + i, 18, 10, tzinfo=freshness.PARIS))
    doc = Doc({"attr": {"label": "Attribution", "schedule": "18:00 lun-ven", "reads": [{"universe": "sxxr"}]}})
    from dl import registry
    from dl.registry import ops
    registry.save(ops.create("sxxr", ["AAA FP"], date="2025-01-02"), None)
    out = tonight.build({}, now=_p(17, 30), doc=doc)
    assert out["now"] == "17:30" and out["reads"][0]["verdict"] == "trop_tot"
    assert out["universes"][0]["state"] == "attendu"
