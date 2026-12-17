"""API de lecture du store : ce que les consommateurs aval doivent utiliser a la place de read_excel."""

from __future__ import annotations

import pandas as pd
import pyarrow.parquet as pq

from .. import paths, registry, versions
from ..registry import pit
from ..registry.model import Universe
from . import layout


def _years(directory, files: dict | None, root) -> dict:
    """{annee: fichier}. ``files`` None : fichiers courants du dossier ; sinon fichiers resolus a une version."""
    if files is None:
        return {y: directory / f"{y}.parquet" for y in layout.list_years(directory)}
    prefix = directory.relative_to(root).as_posix() + "/"
    out = {}
    for rel, p in files.items():
        rest = rel[len(prefix):] if rel.startswith(prefix) else ""
        if rest.endswith(".parquet") and "/" not in rest and rest[:-8].isdigit():
            out[int(rest[:-8])] = p
    return dict(sorted(out.items()))


def _read_dir(directory, start=None, end=None, tickers=None, files=None, root=None) -> pd.DataFrame:
    """Large (dates x tickers). Seules les annees demandees sont ouvertes."""
    lo = pd.Timestamp(start) if start is not None else None
    hi = pd.Timestamp(end) if end is not None else None
    frames = []
    for y, path in _years(directory, files, root).items():
        if (lo is not None and y < lo.year) or (hi is not None and y > hi.year):
            continue
        frames.append(pq.read_table(path).to_pandas())
    if not frames:
        return pd.DataFrame(index=pd.DatetimeIndex([], name="date"))
    long = pd.concat(frames, ignore_index=True)
    long["date"] = pd.to_datetime(long["date"])
    if tickers is not None:
        long = long[long["ticker"].isin(list(tickers))]
    wide = long.pivot(index="date", columns="ticker", values="value").sort_index()
    wide.columns.name = None
    if lo is not None:
        wide = wide[wide.index >= lo]
    if hi is not None:
        wide = wide[wide.index <= hi]
    return wide


def fields(universe: str, layer: str = "raw", config=None, test=False) -> list[str]:
    return layout.list_fields(universe, layer, config, test)


def years(universe: str, layer: str = "raw", field: str = "price", config=None, test=False) -> list[int]:
    return layout.list_years(layout.field_dir(universe, layer, field, config, test))


def _splice(wide: pd.DataFrame, u) -> pd.DataFrame:
    """Recolle les renommages sous le ticker final (le successeur prime la ou il a une valeur)."""
    out = wide.copy()
    for final, chain in pit.spliced_columns(u).items():
        if len(chain) == 1:
            continue
        present = [t for t in chain if t in out.columns]
        if not present:
            continue
        s = out[present[0]]
        for t in present[1:]:
            s = s.combine_first(out[t])
        out = out.drop(columns=present)
        out[final] = s
    return out


def membership_mask(universe: str, index, config=None, test=False, splice_renames=True) -> pd.DataFrame:
    u = registry.load(universe, config)
    return pit.membership_mask(u, index, first_valid(universe, config=config, test=test), splice_renames)


def version_for(universe: str, as_of, config=None, test=False) -> str | None:
    """``None`` -> None (fichiers courants) ; ``"latest"`` -> derniere version prete, None s'il n'y en a pas ;
    sinon la version demandee, controlee (``versions.VersionExpired`` si purgee, ``LookupError`` si inconnue)."""
    if as_of is None:
        return None
    if as_of == "latest":
        return versions.latest(universe, config, test)
    versions.resolve(universe, as_of, config, test)
    return as_of


def _files_for(universe, as_of, config, test):
    v = version_for(universe, as_of, config, test)
    return (None, None) if v is None else (versions.resolve(universe, v, config, test), v)


def first_valid(universe: str, field: str = "price", config=None, test=False, as_of=None) -> pd.Series:
    files, _ = _files_for(universe, as_of, config, test)
    wide = _read_dir(layout.field_dir(universe, "raw", field, config, test), files=files,
                     root=paths.store_dir(universe, config, test))
    return wide.apply(lambda c: c.first_valid_index())


def _registry(reg_name, version, config, test):
    if version is not None:
        d = versions.registry_at(reg_name, version, config, test) if reg_name else None
        if d is not None:
            return Universe.from_dict(d)
    return registry.load(reg_name, config) if registry.exists(reg_name, config) else None


def read(universe: str, fields=None, layer: str = "raw", start=None, end=None, tickers=None,
         pit_members: bool = False, splice_renames: bool = True, wide: bool = True,
         config=None, test: bool = False, registry_universe: str | None = None, as_of: str | None = None):
    """Lit le store.

    ``wide=True``  -> ``{champ: DataFrame dates x tickers}``
    ``wide=False`` -> DataFrame long (date, ticker, field, layer, value)
    ``pit_members`` -> NaN hors des periodes d'appartenance du registre.
    ``registry_universe`` : univers du registre si different du nom du store (ex. option_europe_bt).
    ``as_of`` : None = fichiers courants ; "latest" = derniere version prete ; "AAAA-MM-JJ.N" = cette version
    (registre de cette version pour ``pit_members`` et les renommages).
    """
    files, version = _files_for(universe, as_of, config, test)
    root = paths.store_dir(universe, config, test)
    single = isinstance(fields, str)
    if single:
        names = [fields]
    elif fields:
        names = list(fields)
    elif files is None:
        names = layout.list_fields(universe, layer, config, test)
    else:
        pre = f"layer={layer}/field="
        names = sorted({rel[len(pre):].split("/", 1)[0] for rel in files if rel.startswith(pre)})
    reg_name = registry_universe or universe
    u = _registry(reg_name, version, config, test) if (pit_members or splice_renames) else None
    if pit_members and u is None:
        raise FileNotFoundError(f"pit_members=True mais '{reg_name}' est absent du registre")

    out: dict[str, pd.DataFrame] = {}
    fv = None
    for f in names:
        df = _read_dir(layout.field_dir(universe, layer, f, config, test), start, end, tickers, files, root)
        if u is not None and splice_renames:
            df = _splice(df, u)
        if pit_members and not df.empty:
            if fv is None:
                fv = first_valid(universe, config=config, test=test, as_of=version)
            mask = pit.membership_mask(u, df.index, fv, splice_renames)
            df = df.where(mask.reindex(columns=df.columns, fill_value=False))
        out[f] = df

    if wide:
        return out[names[0]] if single else out
    parts = []
    for f, df in out.items():
        long = df.rename_axis(index="date").reset_index().melt(
            id_vars="date", var_name="ticker", value_name="value").dropna(subset=["value"])
        long.insert(2, "field", f)
        long.insert(3, "layer", layer)
        parts.append(long)
    return pd.concat(parts, ignore_index=True) if parts else pd.DataFrame(
        columns=["date", "ticker", "field", "layer", "value"])


def read_benchmark(universe: str, fields=None, start=None, end=None, config=None, test=False,
                   as_of=None) -> pd.DataFrame:
    files, _ = _files_for(universe, as_of, config, test)
    root = paths.store_dir(universe, config, test)
    if fields:
        names = list(fields)
    elif files is None:
        names = layout.list_fields(universe, layout.BENCHMARK, config, test)
    else:
        pre = f"{layout.BENCHMARK}/field="
        names = sorted({rel[len(pre):].split("/", 1)[0] for rel in files if rel.startswith(pre)})
    cols = {}
    for f in names:
        df = _read_dir(layout.field_dir(universe, layout.BENCHMARK, f, config, test), start, end,
                       files=files, root=root)
        if not df.empty:
            cols[f] = df.iloc[:, 0]
    return pd.DataFrame(cols)


def text_fields(universe: str, config=None, test=False) -> list[str]:
    return layout.list_text_fields(universe, config, test)


def read_texts(universe: str, fields=None, tickers=None, start=None, end=None, config=None, test=False,
               as_of=None) -> pd.DataFrame:
    """Textes datés, en long : colonnes date, ticker, field, value (texte tel qu'écrit). ``as_of`` comme
    ``read`` (None = fichiers courants, "latest", "AAAA-MM-JJ.N")."""
    files, _ = _files_for(universe, as_of, config, test)
    root = paths.store_dir(universe, config, test)
    if fields is None:
        if files is None:
            fields = layout.list_text_fields(universe, config, test)
        else:
            pre = f"{layout.TEXTES}/field="
            fields = sorted({rel[len(pre):].split("/", 1)[0] for rel in files if rel.startswith(pre)})
    elif isinstance(fields, str):
        fields = [fields]
    lo = pd.Timestamp(start) if start is not None else None
    hi = pd.Timestamp(end) if end is not None else None
    parts = []
    for f in fields:
        directory = layout.text_dir(universe, f, config, test)
        for y, path in _years(directory, files, root).items():
            if (lo is not None and y < lo.year) or (hi is not None and y > hi.year):
                continue
            df = pq.read_table(path, columns=["date", "ticker", "value"]).to_pandas()
            df.insert(2, "field", f)
            parts.append(df)
    if not parts:
        return pd.DataFrame(columns=["date", "ticker", "field", "value"])
    out = pd.concat(parts, ignore_index=True)
    out["date"] = pd.to_datetime(out["date"])
    if tickers is not None:
        out = out[out["ticker"].isin(list(tickers))]
    if lo is not None:
        out = out[out["date"] >= lo]
    if hi is not None:
        out = out[out["date"] <= hi]
    return out.sort_values(["field", "date", "ticker"], ignore_index=True)


def read_fx(ccys=None, start=None, end=None, config=None, test=False) -> pd.DataFrame:
    """Taux ``EUR{CCY}`` (unites de CCY pour 1 EUR), close du jour. Colonnes = codes devise."""
    return _read_dir(paths.fx_dir(config, test), start, end, ccys)


def read_snapshot(universe: str, config=None, test=False) -> pd.DataFrame:
    """Valeurs du jour demandées en BDP (universe_overrides.<u>.snapshot_fields), indexées par ticker, avec asof."""
    p = layout.snapshot_path(universe, config, test)
    return pd.read_parquet(p) if p.is_file() else pd.DataFrame()


def read_refdata(universe: str, config=None, test=False) -> pd.DataFrame:
    p = layout.refdata_path(universe, config, test)
    if not p.is_file():
        return pd.DataFrame(columns=["currency", "name", "sector"])
    return pd.read_parquet(p)
