# Architecture (high level)

Status: draft, first pass. Describes components and their contracts, not implementations.

## Principles

1. **One big component = one container**, talking over a documented API (OpenAPI). No shared code paths between components except the shared contract schemas.
2. **Drop-in replacements.** Every component has a *role* (e.g. "propagation model"). Several *implementations* may fill a role (e.g. 3GPP closed-form, crc-covlib, Sionna RT). Implementations of one role share the same API and data contracts, so they can be swapped, run side by side and compared against measurements.
3. **Bulk data by reference, not inline.** APIs exchange small JSON (job specs, IDs, metadata). Rasters, measurement tables and model files live in a shared object store and are passed as URIs.
4. **Forensic provenance.** Every artefact records which component, which implementation version and which inputs (by content hash) produced it. Same inputs + same versions = same result. Cached by that hash.
5. **Licence isolation.** GPL or restrictively licensed engines (SPLAT!, Signal-Server, pycraf, …) run only inside their own container behind the API, never linked into platform code.
6. **Data stays local.** Case data (CDRs, measurements) never leaves the deployment. No external calls at analysis time.

## Component map

```mermaid
flowchart LR
    subgraph Inputs
        CDB[Cell registry]
        GEO[Geodata]
        MEAS[Measurement store]
        EVI[Evidence / CDR ingest]
    end

    subgraph Radio model
        PROP[Propagation model<br/>mean RSRP per cell]
        FUS[Radio-map fusion<br/>prediction + measurements]
        SEL[Serving-cell model<br/>P(cell | x, context)]
        MOB[Network / mobility simulator<br/>handover, synthetic CDRs]
    end

    subgraph Evaluation
        LR[LR engine]
        VAL[Validation & calibration]
    end

    subgraph Platform
        ORC[Orchestrator / API gateway<br/>jobs, cache, provenance]
        OBJ[(Object store)]
        TILE[Raster / tile server]
        CASE[Case & audit store]
        UI[Web UI<br/>map, hypotheses, LR]
    end

    CDB --> PROP
    GEO --> PROP
    PROP --> FUS
    MEAS --> FUS
    FUS --> SEL
    CDB --> SEL
    MEAS --> SEL
    SEL --> LR
    EVI --> LR
    SEL --> MOB
    MOB --> VAL
    MEAS --> VAL
    LR --> VAL
    UI --> ORC
    ORC --> CASE
    ORC -.jobs.-> PROP & FUS & SEL & MOB & LR & VAL
    PROP & FUS & SEL & LR --> OBJ
    OBJ --> TILE --> UI
```

## Components

| # | Role | Responsibility | Main input → output | Candidate implementations (drop-ins) |
|---|---|---|---|---|
| 1 | **Cell registry** | Time-versioned cell plan: site, sector, cell ID (ECI/NCI), technology, band/EARFCN, azimuth, tilt, height, power, antenna pattern, validity period | importers → `Cell[]` query by bbox/time/operator | Operator-supplied cell data; Antenneregister + measurement-inferred sectors; OpenCelliD (test only); synthetic |
| 2 | **Geodata** | Terrain, surface, clutter and building layers on demand for a grid | grid spec → DEM/DSM/clutter/buildings | AHN + 3D BAG + WorldCover (NL); Copernicus DEM/SRTM; flat earth (tests) |
| 3 | **Propagation model** | Predicted mean RSRP (and model uncertainty σ) per cell per grid pixel | `Cell` + grid + geodata → RSRP raster(s) | 3GPP 38.901 / COST-231 Hata closed-form; crc-covlib (P.1812, Ext-Hata, P.2108); SPLAT!/Signal-Server (ITM); Sionna RT (ray tracing, GPU); ML surrogate |
| 4 | **Measurement store** | Ingest and normalise drive-test / survey data | raw logs → `Measurement` table (GPS, cell, RSRP/RSRQ/TA, serving flag, neighbours) | Network Survey importer; NFI Cellscanner importer; commercial scanner formats |
| 5 | **Radio-map fusion** | Correct predicted RSRP with measurements; estimate shadow-fading σ and spatial correlation | RSRP rasters + measurements → corrected mean + σ + correlation params | Pass-through (prediction only); kriging / Gaussian process on residuals; ML correction |
| 6 | **Serving-cell model** | P(serving cell = c \| phone at x, context), context = technology, idle/connected, event type, time | radio map (+ cell plan, measurements) → probability rasters per cell | Strongest-server + correlated shadowing (Monte Carlo); signal dominance (mobloc-style); empirical geometry classifier (NFI cellsite-style); RSRP-feature classifier; 3GPP rule-based selection (priorities, offsets, hysteresis) |
| 7 | **Network / mobility simulator** | Dynamic behaviour over time: movement, reselection, handover, CDR generation. Used for dependence modelling and for synthetic ground truth | trajectory + serving model → synthetic CDR sequences | Simple Markov/hysteresis estimator; 3GPP event-based (A3, reselection) simulator; ns-3 LENA wrapper (research) |
| 8 | **Evidence / CDR ingest** | Parse and normalise CDRs, resolve cell IDs against the registry at event time | operator CDR files → `Evidence` (events with cell, time, type) | Per-operator / per-format parsers |
| 9 | **LR engine** | Compute P(E \| H) for hypotheses and the LR; LR maps; dependence between records; bounded LRs | `Evidence` + serving model + hypotheses → LR value / LR raster + report data | Independent-records baseline; shadowing-integrated (handles same-place dependence); trajectory-aware (uses simulator) |
| 10 | **Validation & calibration** | Measure LR system performance on held-out ground truth; produce calibration mappings | synthetic CDRs from held-out measurements → Cllr, ECE, Tippett, calibrator | Built on NFI `lir` (single implementation, versioned) |
| 11 | **Orchestrator / API gateway** | Single entry point; job queue; dependency graph between jobs; cache by content hash; provenance records | UI/API calls → jobs on components | One implementation |
| 12 | **Object store** | Rasters (Float32 COG), tables (Parquet), models | — | MinIO (S3 API) or plain volume |
| 13 | **Raster / tile server** | Serve COGs to the browser (range requests) | COG URIs → tiles/bytes | Static file server; TiTiler |
| 14 | **Case & audit store** | Cases, hypotheses, evidence sets, results, who/when/what | — | PostgreSQL (+ PostGIS) |
| 15 | **Web UI** | Map of coverage, serving probabilities, LR maps; define hypotheses; compare implementations; export report | REST to orchestrator, COGs from tile server | OpenLayers (WebGL tiles, RD New) |

## Shared contracts (the part that makes drop-ins possible)

Defined once in a `contracts/` package (JSON Schema / OpenAPI), versioned:

- **GridSpec**: CRS (default EPSG:28992), origin, pixel size, width/height. Every raster component accepts and returns this.
- **Cell**: cell identity (MCC, MNC, ECI/NCI, PCI, EARFCN/ARFCN), site position, height, azimuth, tilt, pattern ref, power, technology, validity interval.
- **Raster artefact**: URI to Float32 COG + GridSpec + band meaning (e.g. RSRP dBm, σ dB, probability, log10 LR) + provenance.
- **Measurement**: time, position + accuracy, device, cell identity, RSRP/RSRQ/SNR/TA, serving flag.
- **Evidence**: list of events (time, cell identity, event type, source).
- **Hypothesis**: point, polygon, or prior raster over the grid, with time window. "LR map" mode is a separate request type, flagged investigative.
- **Provenance**: component role, implementation name + version, parameters, input hashes, output hash, timestamp.

Every component container exposes the same management endpoints:

- `GET /info`: role, implementation, version, contract version, capabilities (e.g. supports σ output, supports 5G, needs GPU).
- `POST /jobs`: start a job with a role-specific spec → job ID.
- `GET /jobs/{id}`: status, progress, output artefact refs, provenance.
- `GET /health`.

## Main flows

1. **Build radio model** (per area, per operator, per cell-plan date): cell registry → propagation → fusion → serving-cell model → probability rasters stored and cached.
2. **Evaluate case**: CDR ingest → evidence; user defines H1/H2 (or LR map) in UI → LR engine reads cached serving-probability rasters → LR / LR map → UI and case store.
3. **Validate**: measurement store splits held-out data → mobility simulator / sampler makes synthetic CDRs with known true location → LR engine → validation computes Cllr, ECE, Tippett per implementation combination. This is also how drop-ins are compared.

## Phasing (proposal)

1. **Contracts + skeleton**: contracts package, orchestrator stub, object store, one trivial implementation per role (synthetic cells, flat-earth closed-form propagation), docker-compose.
2. **Measurement-driven baseline**: Network Survey importer; empirical geometry serving model (NFI cellsite-style); independent-records LR engine; validation with `lir`. Gives a first Cllr without any propagation engine.
3. **Physics**: crc-covlib propagation, fusion with measurements, shadowing-based serving model; compare against baseline on Cllr.
4. **Web UI**: map, hypotheses, LR / LR map, implementation comparison.
5. **Dynamics and 5G**: network/mobility simulator, dependence and trajectories, NR cells.
