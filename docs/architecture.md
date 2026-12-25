# Architecture (high level)

Status: draft, third pass. Describes components and their contracts, not implementations.

## Core design decision: simulation first

In case work the hypothesis locations are usually not known until after the fact, so **measurements of the case area usually do not exist**. The platform therefore treats **simulation plus general statistics as the prior / baseline** that always works on its own, and **case measurements, when available, as an optional Bayesian update** of that prior:

- **Simulation**: propagation models and network-behaviour models driven by the cell plan and geodata.
- **General statistics**: parameters that are *not* tied to one location, learned beforehand from measurement campaigns: propagation bias and shadow-fading σ per environment class and band, spatial correlation distance, cell-selection offsets/hysteresis, LR calibration mappings.

Measurements play two roles:

1. **Offline calibration and validation**: produce and check the general statistics. Validation must hold out whole areas (not random points), because the claim to defend in court is "the model works in places it has never seen measurements from".
2. **Case update (optional)**: measurements taken in or near the case area *shift the simulated field towards the measured values*. The simulation stays the structure; measurements correct it locally. No measurements → posterior equals prior.

One Bayesian model ties both together. The simulated RSRP field per cell is a Gaussian-process prior: mean = bias-corrected simulation, variance = σ², spatial covariance = shadowing correlation. The general statistics (bias, σ, correlation length, selection parameters) are its *hyperparameters*, learned offline across many areas. Case measurements are *observations* that condition the GP. The result is a posterior mean and posterior σ that are sharper near measurements and fall back to the prior away from them.

```
            OFFLINE (calibration & validation lane)                    CASE (evaluation lane)
 measurement campaigns ──► calibration ──► statistics profiles ──┐
                              ▲                                   ├──► simulator ──► P(cell | x) ──► LR engine ──► LR / LR map
                              └── validation (spatial hold-out) ◄─┘        │
                                                                             ▼
                                                     case measurements ─► radio-map update (optional, Bayesian)
                                                                             ▲                            ▲
                                                                  cell plan + geodata            CDR evidence + hypotheses
```

## Decisions

| Date | Decision |
|---|---|
| 2026-12-24 | Simulation first: simulation + general statistics form the prior; measurements calibrate offline and, when present, update the prior in case work. |
| 2026-12-24 | Component APIs: **REST + JSON** (OpenAPI per component), async job pattern for long work. |
| 2026-12-24 | Propagation: **no own simulator**; integrate existing ones, one container each, behind one adapter contract. Shortlist and ensemble design in `docs/components/propagation.md`. |
| 2026-12-24 | Network behaviour owns the randomness (RSRP realisations) and returns P(E \| x) jointly for an evidence set, not only per-cell marginals. Design in `docs/components/network-behaviour.md`. |
| 2026-12-24 | Evidence: CDRs carry only time + cell ID (no event type, no TA). Wiretap location info gives every cell change while active → sequence (HMM) model. Timing advance not used in the case lane. |
| 2026-12-24 | **Scope now: single CDR points** (one record: time + cell ID → LR for location hypotheses). Multiple-record dependence and wiretap sequences are deferred; their designs stay as notes. |
| 2026-12-24 | A CDR is the outcome of a user action: one cell out of all operator cells active at t (the CDR exists, so there was coverage). Likelihood is categorical: the signals of the cells *not* used count as much as that of the used cell, not a coverage footprint. Design in `docs/components/lr-engine.md`. |
| 2026-12-24 | Cell registry: operator gives cell ID, X, Y, azimuth. Height, power, band from Antenneregister match or priors; generic 3GPP pattern (120° sector); down-tilt by geometric rule (beam hits ground at f × distance to nearest neighbouring site, f calibrated). Design in `docs/components/cell-registry.md`. |
| 2026-12-24 | Analyst can export inferred cell settings, correct them (spreadsheet or GUI) and re-import; corrections are a versioned, audited override layer with highest precedence; report lists overrides and LR with/without them. |
| 2026-12-24 | Calibration & validation lane: spatial block folds (FIT / CALIBRATE-LR / TEST), simulation at measurement points, profile fits per environment × band, synthetic single-CDR cases with x₀ placed randomly inside H1, metrics at propagation / serving / LR level. Design in `docs/components/calibration-validation.md`. |
| 2026-12-24 | Heavy batch compute (calibration, large simulations, GPU ray tracing) on short-lived DigitalOcean workers created and destroyed with Terraform/OpenTofu; token from environment only; case data not sent to cloud without explicit decision. Design in `docs/infrastructure.md`. |
| 2026-12-24 | **CPU first**: all shortlisted simulators except ray tracing are CPU-only; Sionna RT runs on CPU (LLVM) for small areas. GPU workers only if CPU proves too slow (GPU ≥ ~$0.76–4/h vs CPU $0.07–0.29/h). |
| 2026-12-24 | **Repo is the single source of code**: infra part (OpenTofu, `worker.sh`) is deployed to the control host; runtime part (compose files, job scripts) to workers. **Docker images are built by GitHub Actions** and pulled by workers from a registry. |
| 2026-12-24 | Shared contracts: content-addressed artefacts and jobs; propagation as a pull-based worker pool with the radio source (not the cell) as unit of work; terrain shared as canonical tiles + recipe-keyed views + per-node cache. Design in `docs/contracts.md`. |
| 2026-12-24 | Contracts are **world wide**: points WGS84 (EPSG:4326); grids in an explicit projected analysis CRS per case, taken from the terrain dataset (its own CRS if projected, else UTM); no country-specific constants or names in code, datasets are configuration; heights above ground, terrain views declare vertical datum. |
| 2026-12-24 | Work queue in **PostgreSQL** (`FOR UPDATE SKIP LOCKED`, leases), no separate broker. |
| 2026-12-24 | Deployment: **docker-compose** for now. Keep components stateless and configured via environment so a later move to Kubernetes stays possible. |
| 2026-12-25 | **Storage split**: dense rasters (path loss per radio source, P(serving) maps) stay files (Float32 COG / GeoTIFF, content-addressed); PostgreSQL is the index (queue, jobs, areas, result URIs). PostGIS for vector and point data (cells, register, hypotheses, evidence, survey measurements), optional via the Postgres image. Not a row per (pixel, source). See "Storage" below. |

## Principles

1. **One big component = one container**, talking over a documented API (OpenAPI). No shared code paths between components except the shared contract schemas.
2. **Drop-in replacements.** Every component has a *role*. Several *implementations* may fill a role (e.g. propagation: 3GPP closed-form, crc-covlib, Sionna RT). Implementations of one role share API and data contracts, so they can be swapped, run side by side and scored in the validation lane.
3. **Case lane needs no measurements, but can use them.** Every case-lane component must work from cell plan, geodata and statistics profiles alone. Case measurements enter only through the radio-map update component, which updates the prior and never replaces it.
4. **Statistics are versioned artefacts.** A statistics profile records which measurement campaigns, which simulator implementations and which validation results it came from. A case result references the profile it used.
5. **Bulk data by reference.** APIs exchange small JSON (job specs, IDs, metadata). Rasters, tables and model files live in a shared object store and are passed as URIs.
6. **Forensic provenance.** Every artefact records component, implementation version, parameters and input hashes. Same inputs + same versions = same result. Cached by that hash.
7. **Licence isolation.** GPL or restrictively licensed engines run only inside their own container behind the API.
8. **Data stays local.** Case data and measurement data never leave the deployment.

## Component map

```mermaid
flowchart LR
    subgraph Inputs["Inputs (case lane)"]
        CDB[Cell registry]
        GEO[Geodata + environment classes]
        EVI[Evidence / CDR ingest]
    end

    subgraph Sim["Simulator"]
        PROP[Propagation model<br/>mean RSRP per cell]
        UPD[Radio-map fusion<br/>N simulator outputs + optional case measurements<br/>→ posterior mean + σ]
        NET[Network-behaviour model<br/>cell selection, handover<br/>→ P(cell | x, context)]
    end

    subgraph Eval["Evaluation"]
        LR[LR engine]
    end

    subgraph Offline["Calibration & validation lane (offline)"]
        MEAS[Measurement store]
        CAL[Calibration]
        STAT[(Statistics profiles)]
        VAL[Validation]
    end

    subgraph Platform
        ORC[Orchestrator / API gateway<br/>jobs, cache, provenance]
        OBJ[(Object store)]
        TILE[Raster / tile server]
        CASE[Case & audit store]
        UI[Web UI]
    end

    CDB --> PROP
    GEO --> PROP
    PROP --> UPD
    UPD --> NET
    CMEAS[Case measurements<br/>optional] --> UPD
    STAT --> UPD
    CDB --> NET
    STAT --> PROP
    STAT --> NET
    STAT --> LR
    NET --> LR
    EVI --> LR

    MEAS --> CAL
    PROP --> CAL
    NET --> CAL
    CAL --> STAT
    MEAS --> VAL
    NET --> VAL
    LR --> VAL
    STAT --> VAL

    UI --> ORC
    ORC --> CASE
    ORC -.jobs.-> PROP & NET & LR & CAL & VAL
    PROP & NET & LR --> OBJ
    OBJ --> TILE --> UI
```

## Components

### Case lane

| # | Role | Responsibility | Input → output | Candidate implementations (drop-ins) |
|---|---|---|---|---|
| 1 | **Cell registry** | Time-versioned cells: operator ID, X, Y, azimuth; estimated height, power, band, pattern and tilt as distributions with provenance per attribute; completeness checks. Details: `docs/components/cell-registry.md` | operator list + Antenneregister + geodata + profile → `Cell[]` by bbox/date/operator | Operator import + enrichment (one implementation; enrichment rules versioned) |
| 2 | **Geodata** | Terrain, surface, clutter, buildings, and an **environment class** per pixel (dense urban / urban / suburban / rural / water …), the key that general statistics are indexed by | grid spec → layers + class raster | AHN + 3D BAG + WorldCover (NL); Copernicus DEM; flat earth (tests) |
| 3 | **Propagation model** | Existing simulators wrapped by adapters; predicted path loss or RSRP per cell per pixel. Several may run per case. Details: `docs/components/propagation.md` | `Cell` + grid + geodata → path loss / RSRP raster (+ optional σ) | crc-covlib; Sionna / Sionna RT; Quadriga-Lib; SPLAT!; Signal-Server; ns-3 + 5G-LENA |
| 3b | **Radio-map fusion** | Bayesian combination of one or more bias-corrected simulator outputs (ensemble, with between-simulator error covariance from the profile) and, when present, case measurements. One simulator and no measurements: pass-through (posterior = prior). Corrects for device offset between measuring handset and suspect handset (from profile) | RSRP prior (mean + σ) + profile + optional `Measurement[]` → posterior mean + σ rasters | Pass-through; constant shift per cell (bias only); GP / kriging on residuals (linear-Gaussian, uses profile covariance); hierarchical Bayesian model / Bayesian network (e.g. PyMC) jointly over propagation and selection parameters |
| 4 | **Network-behaviour model** | From fusion output to the likelihood of observed cells: P(c \| x, context) and joint P(E \| x) for an evidence set (handles same-place dependence), plus event-sequence sampling along trajectories. Models layer priorities, offsets, hysteresis, RRC state per CDR event type, 5G NSA anchor, ε floor. Details: `docs/components/network-behaviour.md` | fusion rasters + profile + evidence/context → probability / likelihood rasters, or synthetic sequences | Geometry classifier (NFI cellsite pattern, baseline); mobloc signal dominance (EUPL, R); rule-based Monte Carlo (own, main); learned selection model; ns-3 LENA (reference) |
| 5 | **Evidence ingest** | Parse CDRs (time + cell ID) and lawful-interception location updates (every cell change), resolve cell IDs against the registry at event time | operator CDR files, wiretap location exports → `Evidence` | Per-source / per-format parsers |
| 6 | **LR engine** | P(E \| H) = Σ_x P(c \| x) p(x \| H) with a complete categorical P over all competing cells; hypotheses as spatial densities (point with uncertainty, area, prior raster, indoor/outdoor); model-uncertainty interval; `lir` calibration and bounds; LR map flagged investigative. Details: `docs/components/lr-engine.md` | categorical probability rasters + hypotheses + profile → LR + report data | Grid integration (single CDR); joint / sequence variants deferred |

### Calibration & validation lane (offline)

| # | Role | Responsibility | Input → output | Candidate implementations |
|---|---|---|---|---|
| 7 | **Measurement store** | Ingest and normalise drive-test / survey data, tag with environment class | raw logs → `Measurement` table | Network Survey importer; Cellscanner importer; scanner formats |
| 8 | **Calibration** | Compare simulation with measurements; fit general (location-independent) parameters per environment class, band, technology, operator | measurements + simulator outputs → **statistics profile** | Per-class bias/σ regression; spatial-correlation (variogram) fit; selection-parameter fit (offsets, hysteresis) from serving flags; LR calibrator (via `lir`) |
| 9 | **Statistics profiles** | Versioned store of profiles; a profile is valid for a given simulator implementation + version | — | Files in object store + index in case store |
| 10 | **Validation** | Score simulator + profile + LR engine combinations on **spatially held-out** areas: synthetic CDRs sampled from held-out measurements with known true location → LR → Cllr, ECE, Tippett; also RSRP error and serving-cell accuracy per class | → validation report attached to profile | Built on NFI `lir` |

### Platform

| # | Role | Implementation |
|---|---|---|
| 11 | Orchestrator / API gateway: entry point, job queue, job graph, cache by content hash, provenance | one |
| 12 | Object store: rasters (Float32 COG), tables (Parquet), models, profiles | MinIO (S3 API) or volume |
| 13 | Raster / tile server | static file server or TiTiler |
| 14 | Case & audit store: cases, hypotheses, evidence, results, profile refs, audit log | PostgreSQL + PostGIS |
| 15 | Web UI: cell editor (table + map, export / re-import of inferred settings), coverage, serving probabilities, LR / LR map, hypotheses, implementation comparison, report export | OpenLayers |

## What the measurements calibrate (examples)

| Statistic | Measured from | Used by |
|---|---|---|
| Propagation bias and σ per environment class × band | RSRP of serving **and neighbour** cells vs simulated RSRP | Propagation model |
| Shadowing correlation distance (and cross-site correlation) | Spatial variogram of RSRP residuals | Network-behaviour model, LR engine (dependence) |
| Cell-selection parameters (layer priority, offsets, hysteresis) | Serving flag vs RSRP of all visible cells | Network-behaviour model |
| LR calibration mapping and bounds | Validation runs | LR engine |

### Case-measurement caveats

- **Time mismatch**: case measurements are taken after the event. The cell plan may have changed in between; the registry must confirm the measured cells match the plan at the event date, otherwise those measurements are excluded or down-weighted.
- **Device mismatch**: the survey handset is not the suspect's handset. The profile carries a device-offset distribution that the update adds to the observation noise.
- **No double counting**: measurements used to fit a profile must not also be used to validate it. Case measurements condition the case only and are not fed back into the profile without an explicit decision.
- **Sharper LRs near measurements**: posterior σ shrinks near measurements, so LRs there become stronger. Validation must cover the "with case measurements" setting separately (simulate a later survey on held-out areas) so this strength is earned, not assumed.

Known gap to handle explicitly: survey apps log the cell the handset camps on or uses, while CDRs record network events. The difference (idle vs connected mode, event types) is modelled in the network-behaviour component and must be a documented assumption until validated.

## Storage

What the computations read decides the layout:

| Data | Access pattern | Storage |
|---|---|---|
| Path loss per radio source | write once per source; maps and LR read, per pixel, *all* sources in range, then do array math | file per source (Float32 COG, tiled), content-addressed; volume `results` |
| P(serving) maps | per pixel top-K cells and P; tiles for the GUI | GeoTIFF bands + JSON; volume `nbout` |
| Queue, jobs, areas, labels, result URIs | transactional, small | PostgreSQL (`pgdata`) |
| Cells / sites, register, hypotheses, evidence | spatial queries, joins | PostgreSQL + PostGIS (when moved into the database) |
| Survey measurements (millions of points), cell matching, path loss at measurement points | selection by distance / quality, joins with cells | PostGIS tables; Parquet for bulk export |

A row per (pixel, source) in PostGIS was considered and rejected for the dense rasters: for a
5 km test area at 25 m (~1,300 sources × ~125k pixels in range) that is ~160M rows, roughly
10× the compressed raster size, and every map or LR run would pull them through SQL into
arrays. Reading tiles straight into numpy is faster, and the present runtime is dominated by the
Monte Carlo compute, not by I/O.

If I/O becomes the bottleneck (large areas, many LR queries), add a derived, pixel-major cache
per area instead: a chunked cube (Zarr: source × y × x, chunks of all sources × 64 × 64 pixels)
or a **candidate table** (per pixel the ~20 relevant cells after pruning with their mean RSRP,
~12M rows for the test area; Parquet or Zarr). The files remain the source of truth; the cache
is rebuildable.

The database is the index to the files: without it the files remain but are no longer
attributed to areas, cells or maps. Worker state is therefore backed up as database dump plus
volumes (`worker.sh backup`, see the manual).

**PostGIS option.** The compose file takes the Postgres image from `POSTGRES_IMAGE` (default
`postgres:16`). Set `POSTGRES_IMAGE=postgis/postgis:16-3.5` in `deploy/.env` to get PostGIS: the
same PostgreSQL major version on the same data volume, with the extension available
(`CREATE EXTENSION postgis` when a component first needs it). Switching back is possible as long
as no PostGIS types are in use. Use the Debian-based tag, not `-alpine`: the official
`postgres:16` image is Debian (glibc); a musl-based image on the same data volume changes text
collation and can corrupt existing indexes. Even between Debian tags the glibc release can
differ, so run `REINDEX DATABASE` once after a switch.

## Shared contracts

Defined once in a `contracts/` package (pydantic models → JSON Schema / OpenAPI), versioned. Full design: `docs/contracts.md`. In short:

- **World wide**: points in WGS84; grids in a stated projected analysis CRS per case, taken from the terrain dataset (its own CRS if projected, else UTM); no country built into the code, on that CRS's lattice; antenna heights above ground; terrain views state their vertical datum. **Window** for per-source outputs.
- **Cell / Site / AntennaPattern**, estimated attributes as distributions; **ArtefactRef** (content hash + URI); **RasterMeta**; **StatisticsProfile**; **Measurement**; **Evidence**; **Hypothesis**; **Provenance**.
- Job envelope: job id = hash of inputs, so results are cached and reproducible.
- **Propagation pool**: unit of work is a radio source (site × height × frequency; isotropic path loss shared by the sectors); workers pull jobs with leases.
- **Terrain sharing**: canonical AHN/3D BAG tiles in an object store, simulator-specific **terrain views** keyed by recipe hash, one read-only cache per worker node.

Every component container exposes: `GET /info` (role, implementation, version, contract version, capabilities), `POST /jobs`, `GET /jobs/{id}`, `GET /health`.

## Main flows

1. **Calibrate** (offline, periodic): measurement campaigns → simulate same cells and positions → calibration fits profile → validation on held-out areas → profile published with its report.
2. **Simulate case area**: cell registry (case date, operator) + geodata → propagation (with profile) = prior → radio-map update with case measurements if present = posterior → network-behaviour model → serving-probability rasters, cached. The UI can show prior and posterior side by side.
3. **Evaluate case**: CDR ingest → evidence; H1/H2 (or LR map) in UI → LR engine → LR / LR map, stored with references to profile and simulator versions.

## Phasing (proposal)

Phases 1–4 cover **single CDR points** only.


1. **Contracts + skeleton**: contracts package, orchestrator stub, object store, trivial implementation per role (synthetic cells, closed-form propagation, strongest-server selection), docker-compose.
2. **First calibrated simulator**: Network Survey importer, environment classes from WorldCover/3D BAG, closed-form propagation, calibration of bias/σ/correlation, strongest-server + shadowing network model, independent-records LR engine, validation on held-out areas → first Cllr (prior only).
2b. **Radio-map update**: GP update with case-style measurements; validate the "prior + sparse survey" setting on held-out areas and compare Cllr with prior only.
3. **Better physics**: crc-covlib (and others) as drop-ins; each scored in the validation lane against the baseline.
4. **Web UI**: map, hypotheses, LR / LR map, comparison of implementations.
5. **Later**: multiple CDRs with dependence (`joint_likelihood`), wiretap sequences (`sequence_likelihood`, HMM), movement, 5G NR.
