"""Versions du store : copie avant écrasement, scellement, lecture à une version, purge.

Une version ``AAAA-MM-JJ.N`` n'existe que pour une passe prête (``dl.freshness``) : date de Paris, rang de la
passe prête ce jour-là. Pendant une passe, le premier écrasement d'un fichier du store le copie sous
``_history/<V>/<chemin relatif>``, V = version prête au début de la passe. Au scellement de la nouvelle version,
``_history/<V'>/_files.json`` liste les fichiers présents et ``_registry.json`` garde le registre.

Lire à V : pour chaque fichier présent à V, la plus petite version W >= V qui en garde une copie (une copie sous
W est l'état du fichier à W ; aucune copie entre V et W prouve qu'il n'a pas changé entre les deux), sinon le
fichier courant. Une lecture pendant une passe rend donc l'état complet de la dernière version, jamais un mélange.
"""

from __future__ import annotations

import contextvars
import datetime as dt
import json
import os
import shutil
from contextlib import contextmanager
from pathlib import Path

from . import paths, smbio

HISTORY = "_history"
FILES = "_files.json"
REGISTRY = "_registry.json"
RETENTION_DAYS = 30
INITIAL = "initiale"

_active: contextvars.ContextVar[dict | None] = contextvars.ContextVar("dl_versions_active", default=None)


class VersionExpired(LookupError):
    def __init__(self, version: str, oldest: str):
        super().__init__(f"Version {version} purgée ; la plus ancienne gardée est {oldest}")
        self.version, self.oldest = version, oldest


def key(v: str) -> tuple[str, int]:
    d, _, n = v.partition(".")
    return d, int(n or 0)


def retention_days(config: dict | None) -> int:
    return int(((config or {}).get("versions") or {}).get("retention_days", RETENTION_DAYS))


def history_root(universe: str, config=None, test=False) -> Path:
    return paths.store_dir(universe, config, test) / HISTORY


def list_versions(universe: str, config=None, test=False) -> list[str]:
    root = history_root(universe, config, test)
    if not root.is_dir():
        return []
    return sorted((p.name for p in root.iterdir() if p.is_dir() and (p / FILES).is_file()), key=key)


def latest(universe: str, config=None, test=False) -> str | None:
    vs = list_versions(universe, config, test)
    return vs[-1] if vs else None


def next_version(universe: str, today: dt.date, config=None, test=False) -> str:
    day = today.isoformat()
    ranks = [key(v)[1] for v in list_versions(universe, config, test) if key(v)[0] == day]
    return f"{day}.{max(ranks, default=0) + 1}"


@contextmanager
def preserving(universe: str, version: str | None, config=None, test=False):
    """Pendant le bloc, tout fichier du store de ``universe`` est copié sous ``_history/<version>`` avant son
    premier écrasement. ``version`` None (aucune version prête) : rien à garder."""
    if version is None:
        yield
        return
    root = paths.store_dir(universe, config, test)
    token = _active.set({"root": root.resolve(), "dest": root / HISTORY / version, "done": set()})
    try:
        yield
    finally:
        _active.reset(token)


def preserve(path) -> None:
    """À appeler juste avant d'écraser ``path``. Sans passe active, fichier absent ou hors du store : rien.
    Une copie impossible lève l'erreur : pas d'écrasement sans copie."""
    ctx = _active.get()
    if ctx is None:
        return
    p = Path(path)
    if not p.is_file():
        return
    try:
        rel = p.resolve().relative_to(ctx["root"])
    except ValueError:
        return
    if rel.parts and rel.parts[0] == HISTORY or rel in ctx["done"]:
        return
    dest = ctx["dest"] / rel
    if not dest.exists():               # déjà copié par une passe en échec partie de la même version
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(dest.name + ".tmp")
        _copier(p, tmp)
        tmp.replace(dest)
    ctx["done"].add(rel)


def _copier(src: Path, dst: Path) -> None:
    """Copie du contenu et des dates, sans les attributs étendus : sur le partage cifs,
    listxattr d'un fichier fraîchement écrit peut répondre EIO durablement alors que son contenu
    se lit (shutil.copy2 échouait ainsi sur les fichiers d'un champ créé à la passe précédente)."""
    shutil.copyfile(src, dst)
    st = os.stat(src)
    os.utime(dst, ns=(st.st_atime_ns, st.st_mtime_ns))


def _data_files(root: Path) -> list[str]:
    out = []
    for p in root.rglob("*.parquet"):
        rel = p.relative_to(root)
        if rel.parts[0] != HISTORY:
            out.append(rel.as_posix())
    return sorted(out)


def seal(universe: str, version: str, registry_dict: dict | None, config=None, test=False) -> int:
    """Enregistre une version prête. ``_files.json`` est écrit en dernier : c'est lui qui fait exister la version."""
    root = paths.store_dir(universe, config, test)
    d = root / HISTORY / version
    d.mkdir(parents=True, exist_ok=True)
    if registry_dict is not None:
        smbio.atomic_write_json(d / REGISTRY, registry_dict)
    files = _data_files(root) if root.is_dir() else []
    smbio.atomic_write_json(d / FILES, files)
    return len(files)


def resolve(universe: str, version: str, config=None, test=False) -> dict[str, Path]:
    root = paths.store_dir(universe, config, test)
    hist = root / HISTORY
    vs = list_versions(universe, config, test)
    if version not in vs:
        if vs and key(version) < key(vs[0]):
            raise VersionExpired(version, vs[0])
        raise LookupError(f"Version inconnue pour {universe} : {version}")
    files = json.loads((hist / version / FILES).read_text(encoding="utf-8"))
    later = [v for v in vs if key(v) >= key(version)]
    kept = {w: {p.relative_to(hist / w).as_posix() for p in (hist / w).rglob("*.parquet")} for w in later}
    out = {}
    for rel in files:
        w = next((w for w in later if rel in kept[w]), None)
        out[rel] = hist / w / rel if w else root / rel
    return out


def registry_at(universe: str, version: str, config=None, test=False) -> dict | None:
    p = history_root(universe, config, test) / version / REGISTRY
    return smbio.read_json_retry(p) if p.is_file() else None


def purge(universe: str, today: dt.date, retention_days: int = RETENTION_DAYS, config=None, test=False) -> list[str]:
    """Supprime les versions de plus de ``retention_days`` jours. Une copie gardée sous V ne sert qu'à lire des
    versions <= V : la supprimer avec V ne touche pas les versions plus récentes."""
    limit = (today - dt.timedelta(days=retention_days)).isoformat()
    gone = []
    for v in list_versions(universe, config, test):
        if key(v)[0] < limit:
            shutil.rmtree(history_root(universe, config, test) / v)
            gone.append(v)
    return gone
