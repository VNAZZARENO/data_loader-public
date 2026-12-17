"""Vocabulaire fermé des étiquettes d'univers (config/labels.yaml) : id -> libellé."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

import yaml

from .registry.model import RegistryError

PATH = Path(__file__).resolve().parents[1] / "config" / "labels.yaml"


@lru_cache(maxsize=4)
def _lire(path: str) -> dict[str, str]:
    with open(path, encoding="utf-8") as f:
        return {str(k): str(v) for k, v in (yaml.safe_load(f) or {}).items()}


def load(path: str | Path | None = None) -> dict[str, str]:
    return dict(_lire(str(path or PATH)))


def check(ids: list[str], vocab: dict | None = None) -> list[str]:
    vocab = load() if vocab is None else vocab
    if len(set(ids)) != len(ids):
        raise RegistryError(f"Étiquette en double : {ids}")
    inconnues = [i for i in ids if i not in vocab]
    if inconnues:
        raise RegistryError(f"Étiquette inconnue : {', '.join(inconnues)} (voir config/labels.yaml)")
    return list(ids)
