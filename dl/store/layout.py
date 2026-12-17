from __future__ import annotations

from pathlib import Path

from .. import paths

LAYERS = ("raw", "fx_eur", "clean")
BENCHMARK = "_benchmark"
# Valeurs texte datées (libellé brut, secteur d'une ligne, notation moyenne, statut d'une feuille...),
# hors des couches numériques : _textes/field=<champ>/<annee>.parquet, colonnes date, ticker, value.
TEXTES = "_textes"


def field_dir(universe: str, layer: str, field: str, config=None, test=False) -> Path:
    if layer not in LAYERS and layer != BENCHMARK:
        raise ValueError(f"Couche inconnue: {layer} (attendu: {', '.join(LAYERS)})")
    sub = BENCHMARK if layer == BENCHMARK else f"layer={layer}"
    return paths.store_dir(universe, config, test) / sub / f"field={field}"


def text_dir(universe: str, field: str, config=None, test=False) -> Path:
    return paths.store_dir(universe, config, test) / TEXTES / f"field={field}"


def list_text_fields(universe: str, config=None, test=False) -> list[str]:
    root = paths.store_dir(universe, config, test) / TEXTES
    if not root.is_dir():
        return []
    return sorted(p.name[len("field="):] for p in root.iterdir() if p.is_dir() and p.name.startswith("field="))


def state_path(universe: str, config=None, test=False) -> Path:
    return paths.store_dir(universe, config, test) / "_state.json"


def refdata_path(universe: str, config=None, test=False) -> Path:
    return paths.store_dir(universe, config, test) / "_refdata.parquet"


def snapshot_path(universe: str, config=None, test=False) -> Path:
    return paths.store_dir(universe, config, test) / "_snapshot.parquet"


def list_fields(universe: str, layer: str = "raw", config=None, test=False) -> list[str]:
    d = field_dir(universe, layer, "x", config, test).parent
    if not d.is_dir():
        return []
    return sorted(p.name.split("=", 1)[1] for p in d.glob("field=*") if p.is_dir())


def list_years(directory: Path) -> list[int]:
    if not directory.is_dir():
        return []
    return sorted(int(p.stem) for p in directory.glob("[0-9][0-9][0-9][0-9].parquet"))
