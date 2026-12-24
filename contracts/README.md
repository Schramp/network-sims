# network-sims-contracts

Shared data contracts for all network-sims components: pydantic v2 models, and JSON Schema generated from them in `schemas/`. Design and rationale: `../docs/contracts.md`.

| Module | Content |
|---|---|
| `grid` | `Position` (WGS84), `GridSpec` / `Extent` in an explicit projected CRS on its lattice, `Window`, `utm_epsg` |
| `cells` | `Site`, `Cell`, `CellId`, `Estimate` (value + distribution + source), antenna patterns |
| `artefacts` | `ArtefactRef` (content-addressed), `RasterMeta`, `Band`, `Provenance` |
| `geodata` | `TerrainDataset` (any country: CRS, vertical datum, coverage), `analysis_crs`, `select_dataset`; terrain views: `TerrainViewRecipe` (view id = recipe hash), `TerrainViewRef`, `TerrainInput` declared by adapters |
| `jobs` | job envelope (`JobRequest`, `JobState`, `job_id`), `ComponentInfo` (`/info`), queue messages (`ClaimRequest`, `Lease`, `Heartbeat`, `Completion`) |
| `propagation` | job type `propagation.v1`: `RadioSource`, targets (grid / points), `GeodataInputs`, `PropagationInputs` |
| `hashing` | canonical JSON and `sha256:` content ids |

## Develop

```sh
cd contracts
python3 -m venv .venv && .venv/bin/pip install -e '.[test]'
# (no ensurepip on this machine: python3 -m venv --without-pip .venv && pip3 --python .venv/bin/python install -e '.[test]')
.venv/bin/python -m pytest                         # all tests
.venv/bin/python -m pytest tests/test_grid.py -k lattice   # one test
.venv/bin/python -m ns_contracts.export            # regenerate schemas/ after changing a model
```

Rules: no country-specific constants or names in code (CRS, datasets and registers come from data/configuration; tests may use Dutch-shaped examples). Ids hash canonical JSON with `None` fields dropped, so a new optional field must default to `None` (otherwise existing ids change). Bump `CONTRACT_VERSION` in `src/ns_contracts/version.py`: minor for added optional fields, major for anything else.
