# data_loader — market data loader, point-in-time universes and parquet store

A production data pipeline for quantitative research. It keeps **universes of tickers** with dated membership,
pulls their history from Bloomberg every night **incrementally**, and writes a **versioned parquet store**
(raw → EUR-converted → clean layers). A **FastAPI dashboard and read API** serve that store and track
data freshness, quality alerts and who reads what.

This is a public edition of an internal tool I built and run at an asset management firm. Internal sources,
fund data and infrastructure details have been removed. **Bloomberg is replaced by a deterministic synthetic
provider**, so the whole pipeline runs on any machine.

![Universe page of the dashboard, demo data](docs/screenshot.png)

## Quick start

```bash
make demo      # venv + synthetic data (50 fictitious stocks since 2022) + dashboard on http://localhost:7016
make test      # full test suite, no network, no Bloomberg
```

Python 3.11+. The demo writes everything under `demo_share/` (`make clean` removes it).

## What it does

```
 tickers/*.csv ──seed──▶ ┌────────────────────────────┐ ◀── dashboard edits (add, deprecate, rename,
                         │ registry (dl/registry)     │      refresh from index), optimistic `rev`
                         │ dated membership + events  │
                         └─────────────┬──────────────┘
                                       │ members at t
 xbbg.blp | DemoBlp ──bdh/bdp──▶ bloomberg_loader.py ──▶ dl/store/writer ──▶ layer=raw/field=<f>/<year>.parquet
                          (watermarks per ticker × field,                │
                           batch → per-ticker fallback)                  ▼ dl/store/derive
                                                              layer=fx_eur ──▶ layer=clean
                                                                         │
                          run manifests, "ready" signal, alerts ◀────────┤
                                                                         ▼
                                     dashboard (FastAPI): registry, catalog, search, /api/v2/data, /api/v2/snapshot
                                     dl.client.read(...): same DataFrame as dl.store.read, over HTTP
```

- **Universes as data, not code.** A universe is a list of members with membership periods
  (`dl/registry/model.py`). Every change is a pure operation (`dl/registry/ops.py`) that returns the new state
  and an event log. Saves use optimistic concurrency on a `rev` number. `dl/registry/pit.py` builds the
  point-in-time membership mask that keeps survivorship bias out of backtests.
- **Incremental, resumable pulls.** One universe = one field list = one nightly pass. Watermarks per ticker and
  field let a new field backfill from the start date while the others fetch only the missing days. A failing
  batch falls back to per-ticker requests, and tickers that are silently missing are recorded in the run
  manifest.
- **Layered parquet store.** `raw` is what the vendor returned. `fx_eur` converts the currency fields.
  `clean` removes holidays and stale tails. Only the year partitions touched by a pass are rewritten, atomically
  (`dl/store/writer.py`). Every overwrite keeps a sealed copy (`dl/versions.py`), so a reader can pin an exact
  data version.
- **Built for a shared SMB drive.** The Windows Bloomberg box writes and the Linux services read. `dl/smbio.py`
  provides atomic replace with retries, tolerant JSON reads and `mkdir`-based locks, with no appends and no
  SQLite on the share. The dashboard never calls Bloomberg: it drops a request file that the Bloomberg box picks
  up (`dl/requests_queue.py`).
- **Operations.**
  - Each universe has a "ready" signal and an expected time (`dl/freshness.py`).
  - Quality alerts run before the ready marker is set (`dl/alerts.py`).
  - The downstream consumers are declared in `config/consumers.yaml` and checked against the fields actually
    collected (`dl/consumers.py`).
  - A read journal spots undeclared readers (`dl/reads.py`).
  - A Bloomberg usage counter is rebuilt from the manifests (`dl/consumption.py`).
- **Non-Bloomberg sources** write to the same store under the same contract, for example public INSEE series
  (`dl/sources/insee_bdm.py`).

## Using the data

```python
from dl import store
px = store.read("demo", "price", layer="clean")              # DataFrame: dates × tickers

from dl.client import read                                    # same thing over HTTP, waits for "ready"
px = read("demo", ["price", "EPS"], wait_until_ready=True, base_url="http://localhost:7016")
```

```bash
python bloomberg_loader.py --universe demo --demo --daily     # nightly incremental pass (demo provider)
python bloomberg_loader.py --universe sxxr --dry-run          # validate the config, no API calls
python -m dl.consumers check                                  # consumers expecting a field that is not collected
python -m dl.store info --universe demo                       # partitions per layer and field
```

On a machine with a Bloomberg terminal, install the `bbg` extra (`pip install -e '.[bbg]'`) and drop `--demo`.

## Layout

| Path | Role |
|---|---|
| `bloomberg_loader.py` | CLI and extraction pass (BDH/BDP, batching, fallbacks, manifests) |
| `dl/registry/` | dated universe registry: model, pure operations, persistence, point-in-time masks |
| `dl/store/` | parquet store: layout, incremental writer, reader, FX and derived layers, legacy xlsx bridge |
| `dl/demo_blp.py` | synthetic provider with the `xbbg.blp` interface (geometric random walks seeded per ticker × field) |
| `dashboard/` | FastAPI app: registry pages, data catalog, readers, alerts, request queue, v2 read API |
| `config/` | loader configuration, field and ticker descriptions, consumers, label vocabulary |
| `tests/` | pytest suite, including an end-to-end demo pass |

## Notes

- Code comments and the dashboard are in French, the team's working language. Identifiers are in English.
- The lists under `tickers/` are public index compositions. The `demo` universe is fictitious.
- Every figure shown by the demo is synthetic.

---

## Français

**data_loader** est le pipeline de données de marché d'une équipe de gestion quantitative, ici en version
publique. Il tient des **univers de tickers à composition datée** et fait chaque soir une collecte Bloomberg
**incrémentale**. Il écrit un **store parquet versionné** en couches (brute → convertie en euros → nettoyée).
Un **dashboard FastAPI** sert ce store avec une API de lecture, un signal « prêt », des alertes qualité et le
suivi des lecteurs.

L'outil d'origine tourne en production dans une société de gestion. Cette édition en retire les sources
internes, les données des fonds et l'infrastructure. **Bloomberg y est remplacé par un fournisseur synthétique
déterministe** (`dl/demo_blp.py`), si bien que tout fonctionne sans terminal.

```bash
make demo   # données fictives (50 titres depuis 2022) puis dashboard sur http://localhost:7016
make test   # suite de tests complète, sans réseau
```

Points d'architecture :

- **Registre d'univers** : membres et périodes d'appartenance, opérations pures journalisées, concurrence
  optimiste, masque point-in-time contre le biais du survivant.
- **Collecte incrémentale** : filigranes par ticker et par champ, repli ticker par ticker quand un lot échoue,
  manifeste à chaque passe.
- **Store parquet en couches** : seules les partitions-année touchées sont réécrites, de façon atomique, et
  chaque écrasement garde une version scellée.
- **Partage SMB** entre le poste Bloomberg (Windows) et les services (Linux) : écritures atomiques, verrous par
  `mkdir`, file de requêtes par fichiers.
- **Exploitation** :
  - un signal « prêt » par univers ;
  - des alertes qualité avant publication ;
  - une carte des consommateurs, contrôlée contre les champs collectés ;
  - un journal des lectures ;
  - un compteur de consommation Bloomberg.

Les commentaires du code et l'interface sont en français. Les données de la démo sont fictives.
