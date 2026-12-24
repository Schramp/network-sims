# Build plan

Status: 2026-12-24. The platform is mostly **existing open-source projects in docker images**, held together by a small amount of glue. The part we really write is the forensic core (network behaviour, LR engine, calibration), because prior art exists as methods and papers but not as reusable code.

Architecture and contracts: `docs/architecture.md`, `docs/contracts.md`. Component designs: `docs/components/`.

## Images

### A. Open source as-is (configuration only)

| Image | Project | Role |
|---|---|---|
| `postgres` | PostgreSQL + PostGIS | Job queue, cell registry, metadata |
| `minio` | MinIO (local) / DigitalOcean Spaces (cloud) | Artefact store: canonical tiles, terrain views, rasters |
| `caddy` | Caddy | TLS (Let's Encrypt), reverse proxy |
| `oauth2-proxy` | oauth2-proxy | Google SSO with allowlist |
| `titiler` | TiTiler | COG rasters → map tiles for the web UI |

### B. Simulators: open source + thin adapter

Each adapter (~200–400 lines) translates `propagation.v1` into the tool's own input, runs it, and resamples the result onto the requested grid. GPL tools run as separate processes in their own image, so the GPL does not extend to our code.

| Image | Project (licence) | Adapter work | When |
|---|---|---|---|
| `prop-crc-covlib` | crc-covlib (MIT) | Terrain view in memory, run, resample | Milestone 1 |
| `prop-signalserver` | Signal-Server, Schramp fork (GPL-2.0) | ESRI ASCII view, CLI, read numeric output (small patch in our fork) | Milestone 2 |
| `prop-splat` | SPLAT! (GPL-2.0) | SDF tiles; 30 m terrain only | Low priority |
| `prop-sionna` | Sionna RT (Apache-2.0) | 3D scene from DTM + buildings, CPU (LLVM) | Later |
| `prop-quadriga` | Quadriga-Lib (Apache-2.0) | Statistical channel per environment class | Later |

### C. Glue (small, Python)

| Image / library | Content | Builds on |
|---|---|---|
| `contracts` (library) | Shared models, JSON Schema | pydantic |
| `geodata` | Dataset catalogue, canonical tiles, terrain views (`docs/contracts.md` §6) | GDAL, pyproj, FastAPI |
| `runner` (sidecar) | Claim/heartbeat/complete, resolve inputs into node cache, call local adapter, upload | contracts, boto3 |
| `orchestrator` | REST API, PostgreSQL queue, split a case into jobs | FastAPI, PostgreSQL |
| `linkbudget` (library, `libs/linkbudget`) | Antenna pattern (3GPP TR 36.814), tilt, power: path loss → RSRP, for grids and point lists | numpy |

Orchestrator is our own (FastAPI + the PostgreSQL queue in `docs/contracts.md`), not a workflow engine such as Temporal or Prefect: workers only need claim / heartbeat / complete over HTTP, and an engine adds a service to run and secure.

### D. Forensic core (own code; this is where tests and validation go)

| Image | Content | Builds on |
|---|---|---|
| `cell-registry` | Import operator list, enrich (public register, priors, tilt rule), analyst override layer | PostGIS, pandas |
| `network-behaviour` | P(serving cell \| x) as a categorical over competing cells, Monte Carlo over shadowing | numpy; ideas from mobloc and NFI work, reimplemented |
| `lr-engine` | LR for H1/H2, LR map (investigative), bounds | NFI `lir` (Apache-2.0) for calibration and metrics |
| `calibration` | Statistics profiles from measurements, spatial hold-out validation | numpy/scipy, lir |
| `web-ui` | Map, cell editor (export/import), case screens | MapLibre GL, static frontend |

Images are built by GitHub Actions and pushed to GHCR (requires pushing the repo; on hold until agreed).

## Milestones

1. **Skeleton, one simulator end to end.** Contracts (done) → `geodata` → orchestrator + PostgreSQL queue → runner → `prop-crc-covlib` → linkbudget. Output: RSRP raster per cell for a synthetic site list, viewable through TiTiler. docker-compose on the dev worker.
2. **Second simulator.** `prop-signalserver` with the numeric output patch. Shows drop-in replacement and gives a first ensemble comparison.
3. **Forensic core v0.** Cell registry (public register + priors), network-behaviour (single CDR), LR engine (point/area hypotheses, LR map). First LRs on synthetic cases.
4. **Calibration lane.** Profiles from the reference measurement set, spatial block hold-out, Cllr / Tippett on synthetic cases. Calibrated LRs.
5. **Web UI and access.** MapLibre UI, cell editor with export/import, Caddy + oauth2-proxy, GUI hostname via the DNS provider's API while the worker runs.
6. **Later.** Sionna RT, radio-map update with case measurements, multiple CDRs, wiretap sequences, 5G.

## Rules that hold throughout

- Code is country-neutral; datasets, CRSs and registers are configuration (current data is Dutch).
- Open data (terrain, buildings, land cover) may go to cloud workers; operator cell data of real cases does not, without an explicit decision.
- Tests use synthetic data only.
