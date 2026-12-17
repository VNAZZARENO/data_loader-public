# tests/test_versions.py
import datetime as dt

import pytest

from dl import paths, versions


def _store(share, u="u"):
    root = paths.store_dir(u)
    (root / "layer=raw" / "field=price").mkdir(parents=True)
    return root


def _write(root, rel, text):
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    versions.preserve(p)
    p.write_text(text)


def test_next_version_counts_per_day(share):
    root = _store(share)
    assert versions.next_version("u", dt.date(2026, 12, 4)) == "2026-12-04.1"
    versions.seal("u", "2026-12-04.1", None)
    assert versions.next_version("u", dt.date(2026, 12, 4)) == "2026-12-04.2"
    assert versions.next_version("u", dt.date(2026, 12, 5)) == "2026-12-05.1"


def test_key_sorts_runs_numerically():
    assert sorted(["2026-12-04.10", "2026-12-04.2"], key=versions.key) == ["2026-12-04.2", "2026-12-04.10"]


def test_preserve_copies_once_per_pass_and_resolves(share):
    root = _store(share)
    rel = "layer=raw/field=price/2026.parquet"
    _write(root, rel, "v1")                                    # hors passe : pas de copie
    versions.seal("u", "2026-12-03.1", {"rev": 4})
    with versions.preserving("u", "2026-12-03.1"):
        _write(root, rel, "v2")
        _write(root, rel, "v2bis")                             # 2e écrasement : la copie garde v1
        _write(root, "layer=raw/field=EPS/2026.parquet", "new")  # fichier créé pendant la passe
    assert (root / "_history/2026-12-03.1" / rel).read_text() == "v1"
    versions.seal("u", "2026-12-04.1", {"rev": 5})
    old = versions.resolve("u", "2026-12-03.1")
    assert old[rel].read_text() == "v1"
    assert "layer=raw/field=EPS/2026.parquet" not in old      # n'existait pas à cette version
    new = versions.resolve("u", "2026-12-04.1")
    assert new[rel].read_text() == "v2bis" and new["layer=raw/field=EPS/2026.parquet"].read_text() == "new"
    assert versions.registry_at("u", "2026-12-03.1") == {"rev": 4}


def test_resolve_picks_smallest_later_copy(share):
    root = _store(share)
    rel = "layer=raw/field=price/2026.parquet"
    _write(root, rel, "a")
    versions.seal("u", "2026-12-01.1", None)
    with versions.preserving("u", "2026-12-01.1"):
        _write(root, rel, "b")
    versions.seal("u", "2026-12-02.1", None)
    with versions.preserving("u", "2026-12-02.1"):
        _write(root, rel, "c")
    versions.seal("u", "2026-12-03.1", None)
    assert versions.resolve("u", "2026-12-01.1")[rel].read_text() == "a"
    assert versions.resolve("u", "2026-12-02.1")[rel].read_text() == "b"
    assert versions.resolve("u", "2026-12-03.1")[rel].read_text() == "c"


def test_copy_failure_stops_before_overwrite(share, monkeypatch):
    root = _store(share)
    rel = "layer=raw/field=price/2026.parquet"
    _write(root, rel, "a")
    versions.seal("u", "2026-12-01.1", None)
    monkeypatch.setattr(versions.shutil, "copyfile", lambda *a, **k: (_ for _ in ()).throw(OSError("disque plein")))
    with versions.preserving("u", "2026-12-01.1"), pytest.raises(OSError):
        _write(root, rel, "b")
    assert (root / rel).read_text() == "a"


def test_preserve_ignore_les_attributs_etendus_illisibles(share, monkeypatch):
    root = _store(share)
    rel = "layer=raw/field=brut/2013.parquet"
    _write(root, rel, "a")
    versions.seal("u", "2026-12-01.1", None)

    def eio(*a, **k):
        raise OSError(5, "Input/output error")

    monkeypatch.setattr(versions.os, "listxattr", eio, raising=False)
    monkeypatch.setattr(versions.shutil, "copystat", eio)
    with versions.preserving("u", "2026-12-01.1"):
        _write(root, rel, "b")
    versions.seal("u", "2026-12-02.1", None)
    assert versions.resolve("u", "2026-12-01.1")[rel].read_text() == "a"
    assert (root / rel).read_text() == "b"


def test_purge_and_expired(share):
    _store(share)
    for v in ("2026-10-01.1", "2026-11-20.1", "2026-12-04.1"):
        versions.seal("u", v, None)
    assert versions.purge("u", dt.date(2026, 12, 4)) == ["2026-10-01.1"]
    assert versions.list_versions("u") == ["2026-11-20.1", "2026-12-04.1"]
    with pytest.raises(versions.VersionExpired) as e:
        versions.resolve("u", "2026-10-01.1")
    assert e.value.oldest == "2026-11-20.1"
    with pytest.raises(LookupError):
        versions.resolve("u", "2026-12-25.1")


def test_preserve_outside_context_or_store_is_noop(share, tmp_path):
    other = tmp_path / "ailleurs.parquet"
    other.write_text("x")
    versions.preserve(other)                       # aucun contexte
    _store(share)
    with versions.preserving("u", "2026-12-01.1"):
        versions.preserve(other)                   # hors du store de u
    assert not (paths.store_dir("u") / "_history").exists()
