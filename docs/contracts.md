# Shared contracts (design)

Status: 2026-12-24. Package started in `contracts/` (`network-sims-contracts`, import `ns_contracts`): pydantic v2 models from which the JSON Schema files in `contracts/schemas/` are generated, so there is one source of truth for every container. Implemented so far: grid, cells, artefacts, geodata (terrain views), job envelope + queue messages, `propagation.v1`. Measurement, Evidence, Hypothesis and StatisticsProfile follow when their components start.

This document covers:

1. principles shared by all contracts,
2. spatial reference and grids,
3. core data types,
4. the job envelope every component uses,
5. the **propagation pool**: many simulator containers computing in parallel,
6. **sharing terrain (LiDAR) and other geodata over the pool**,
7. storage layout, versioning and contract tests.

## 1. Principles

- **References, not bytes.** Requests carry references to artefacts (terrain, rasters, profiles) by content hash. Bytes move through the artefact store and local caches, never through JSON bodies.
- **Content-addressed and immutable.** Every artefact and every job result has an id derived from the hash of its canonical inputs. The same inputs give the same id, so results are cached and reused, and a report can name exactly what it used (forensic reproducibility).
- **One canonical grid.** All rasters that meet in the LR engine sit on one lattice (section 2). Simulators that compute in other CRSs resample back in their adapter, and the adapter is responsible for that step.
- **Implementation options pass through.** Common fields are typed; simulator-specific options go in `options` (free JSON validated by the adapter's own schema, published in `/info`) and are recorded in provenance.
- **Additive evolution.** Contract versions follow semver. Minor versions only add optional fields; containers ignore unknown fields. Every container reports the contract version it implements in `/info`.

## 2. Spatial reference and grids

The contracts work world wide (decision 2026-12-24): every coordinate states its datum, and there are only two kinds of coordinates.

- **Points are WGS84** (`Position {lon, lat, accuracy_m}`, EPSG:4326): sites, measurements, hypotheses, evidence. That is what GPS, operators and foreign data deliver, and it needs no case-specific choice.
- **Grids and extents are in a stated projected CRS** (`crs: "EPSG:<code>"`, metres), the **analysis CRS** of a case. No CRS is built into the code: it **comes from the terrain dataset** chosen for the case (`select_dataset`, `analysis_crs`): the dataset's own CRS when it is projected (a national LiDAR grid, so no resampling of the LiDAR; in our current Dutch data that happens to be RD New), otherwise the UTM zone of the case centre (`utm_epsg(lat, lon)`). A case that crosses a border uses one CRS for all its grids. Ray tracers and LR maps need metres, so a lat/lon grid is never an analysis grid.
- **Lattice per CRS**: a grid is valid only if its origin is a multiple of its pixel size in its CRS. Grids in the same CRS and resolution align pixel for pixel; 5, 10, 25 m nest.
- **Heights**: antenna and receiver heights are **above ground** (`height_agl_m`), so no vertical datum is needed in cells or jobs; the adapter adds the ground height from its terrain view. Terrain views state their **vertical datum** (`native` = as the source, e.g. NAP EPSG:5709 for AHN; an EPSG vertical CRS such as EGM2008 EPSG:3855; or `ellipsoid`). Simulators that compare heights between sources (e.g. GPS ellipsoidal height vs terrain) must request a view in a known datum.
- **Datum realisations**: WGS84 and ETRS89 differ by ~0.9 m in Europe in 2026 (plate motion). Below the 5 m grid and GPS accuracy, so EPSG:4326 positions are taken as is; transformations into the analysis CRS use pyproj with the official grids (NL: RDNAPTRANS 2018) inside the geodata library. The contracts package itself does no transformations and stays dependency-free.
- **GridSpec**: `{crs, pixel_size_m, x_min, y_max, width, height}` (north-up, pixel edges, not centres).
- **Window**: a sub-rectangle of a GridSpec (`col_off, row_off, width, height`). Per-cell outputs cover only the window around their site (out to `max_range_m`) instead of the whole case grid.

## 3. Core data types

| Type | Content | Notes |
|---|---|---|
| `Site` | WGS84 `Position`, ground height (optional, informative), site id | Several cells share one site |
| `Cell` | identity (MCC, MNC, ECI/NCI, PCI, EARFCN/NR-ARFCN, technology), `site` ref, `height_agl_m`, `azimuth_deg`, `tilt_deg` (electrical + mechanical), `pattern` ref, `rs_power_dbm` (per reference signal), validity interval | Every estimated attribute is a **distribution** `{value, spread, dist, source}` (see `docs/components/cell-registry.md`). Simulators receive one draw or the point value; the draw is part of the job inputs |
| `AntennaPattern` | id + either parametric (3GPP TR 36.814: `phi3db_deg`, `theta3db_deg`, `a_max_db`, `sla_v_db`) or tabulated (H/V cuts, 1° steps) | Content-addressed; the link-budget step applies it |
| `GridSpec`, `Window` | section 2 | |
| `ArtefactRef` | `{id: "sha256:…", uri, media_type, bytes, kind}` | `kind`: `raster`, `terrain_view`, `scene`, `table`, `profile`, `report` |
| `RasterMeta` | GridSpec + window, band list with `quantity` (`path_loss_db`, `rx_power_dbm`, `sigma_db`, `probability`, `log10_lr`, `elevation_m`, `class`), unit, nodata, provenance | Rasters are Float32 COG (deflate, predictor 3, 512 × 512 blocks) |
| `StatisticsProfile` | parameters by environment class × band × technology (× operator), valid simulator implementation + version, source campaigns, validation report ref | From the calibration lane |
| `Measurement` | time, position + accuracy, device, cell identity, RSRP/RSRQ/SNR, serving flag, purpose `calibration` / `case` | Same schema for calibration and case data |
| `Evidence` | time-ordered events `(time, cell identity)`, source `cdr` / `intercept` | Scope now: one CDR |
| `Hypothesis` | point (+ uncertainty), polygon, or prior raster, with time window; LR-map request is a separate type flagged investigative | |
| `Provenance` | role, implementation + version, image digest, contract version, parameters, input artefact ids, output ids, start/end time, host class | Attached to every result |

## 4. Job envelope

Every component exposes `GET /info`, `GET /health`, `POST /jobs`, `GET /jobs/{id}`, `DELETE /jobs/{id}`.

```
POST /jobs
{
  "type": "propagation.v1",            // job type; a container lists the types it accepts in /info
  "inputs": { ... },                    // typed per job type, only references for large data
  "options": { ... },                   // implementation-specific, validated against /info schema
  "priority": "interactive" | "batch"
}
→ 202 { "job_id": "sha256:…", "status": "queued" }      // or 200 with the result if cached
```

- **job_id = hash** of canonical JSON of `type + inputs + options + implementation + version`. Submitting the same job twice returns the existing job or the cached result.
- `GET /jobs/{id}` → `{status: queued|running|done|failed, progress 0–1, result?, error?}`. A result is a list of `ArtefactRef` + `Provenance`.
- Errors carry a stable `code` (`invalid_input`, `unsupported_option`, `input_unavailable`, `out_of_area`, `internal`) and are recorded like results, so failures are reproducible too.

## 5. Propagation pool

### Unit of work

The unit is a **radio source**, not a cell: `(site position, height_agl, frequency, rx height, model + options, terrain view, grid window)`. With adapters that return isotropic `path_loss_db`, the three sectors of a site on one band share one computation; antenna pattern, tilt and power are applied afterwards in the shared link-budget step. This cuts compute by about 3× for sectorised sites and keeps the antenna model identical across simulators.

Adapters that need the pattern internally (ray tracers, `quantity: rx_power_dbm`) declare `needs_pattern: true` in `/info`; the orchestrator then sends one job per cell.

### Job type `propagation.v1`

```
inputs:
  source:      { site: {x, y}, height_agl_m, frequency_mhz, cells?: [Cell] }   // cells only if needs_pattern
  receiver:    { height_agl_m: 1.5 }
  target:      { grid: GridSpec, window: Window }            // grid mode
             | { points: ArtefactRef }                        // points mode (calibration): CSV id,lon,lat (WGS84)
  geodata:     { terrain: TerrainViewRef, surface?: TerrainViewRef, clutter?: ..., buildings?: SceneRef }
  max_range_m: 15000
result:
  raster (or table in points mode) with bands path_loss_db | rx_power_dbm [, sigma_db], on exactly the requested window
```

Points outside `max_range_m` are nodata (not computed), which is different from "very high loss". The LR engine treats nodata of a competitor cell as "below every relevant level", and the window must be large enough for that to be true (checked against the profile's minimum RSRP).

### Dispatch: pull, not push

Workers come and go (short-lived droplets, firewall with no inbound ports), so the pool **pulls** work:

```
orchestrator (queue)                       worker node
  POST /queue/claim  {capabilities} ◄────── runner sidecar
  → job + lease (e.g. 10 min)                │  resolve inputs into node cache (section 6)
  POST /queue/{id}/heartbeat ◄────────────── │  call local adapter POST /jobs (same contract as section 4)
  POST /queue/{id}/complete {result} ◄────── │  upload outputs to artefact store
```

- The **runner** is a generic sidecar (one image, shared library), so a simulator adapter only implements the local `/jobs` contract and stays usable on its own in development.
- Matching uses `/info` capabilities: job type, models, needed terrain view format, CPU/GPU, memory per job.
- An expired lease (worker destroyed by TTL) puts the job back in the queue. Results are idempotent by job id, so a double completion is harmless.
- Concurrency per node = cores / `cpu_per_job` from `/info` (crc-covlib: 1 core per job; Signal-Server: multi-threaded, fewer jobs per node).
- Grouping: the orchestrator orders the queue by terrain view, so one node gets the jobs that share a view and warms its cache once.

### Queue in PostgreSQL (decision 2026-12-24)

The orchestrator keeps the queue in PostgreSQL; no separate broker. Sketch (owned by the orchestrator, not part of the contracts package):

```sql
CREATE TABLE job (
  job_id        text PRIMARY KEY,              -- sha256:… = job_id(request, implementation, version)
  type          text NOT NULL,
  implementation text NOT NULL,
  version       text NOT NULL,
  request       jsonb NOT NULL,                -- JobRequest
  view_ids      text[] NOT NULL DEFAULT '{}',  -- terrain views used, for cache-aware claiming
  priority      smallint NOT NULL,             -- 0 interactive, 1 batch
  status        text NOT NULL,                 -- queued | running | done | failed | cancelled
  attempt       int  NOT NULL DEFAULT 0,
  lease_id      uuid, lease_expires timestamptz, worker_id text,
  progress      real NOT NULL DEFAULT 0,
  result        jsonb, error jsonb,            -- JobResult / JobError
  created_at    timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX job_claim ON job (type, implementation, version, priority, created_at) WHERE status = 'queued';

-- claim (one statement, safe with many workers):
UPDATE job SET status='running', attempt=attempt+1, lease_id=gen_random_uuid(),
       lease_expires=now()+interval '10 minutes', worker_id=$worker
WHERE job_id IN (
  SELECT job_id FROM job
  WHERE status='queued' AND type = ANY($types) AND implementation=$impl AND version=$version
  ORDER BY priority, (view_ids && $cached_views) DESC, created_at
  LIMIT $max_jobs FOR UPDATE SKIP LOCKED)
RETURNING job_id, lease_id, lease_expires, attempt, request;
```

A periodic sweep returns expired leases to `queued` (or `failed` after N attempts). Submitting a job whose id already exists is an `INSERT … ON CONFLICT DO NOTHING`, which gives the result cache for free.

## 6. Sharing terrain (LiDAR) over the simulators

### The problem

Every simulator wants the same terrain in a different shape:

| Simulator | What it reads | CRS / format | Notes |
|---|---|---|---|
| crc-covlib | elevation grid in memory (our loader) or GeoTIFF | regular lat/lon grid (EPSG:4326), Float32 | In-memory load: ~3 s for 15 × 15 km at 5 m (benchmark) |
| Signal-Server | LiDAR ASCII grid (`signalserverLIDAR -lid`) | EPSG:4326, square cells, ESRI ASCII | Text format, large (~5000 × 3000 cells for the 15 km benchmark box) |
| SPLAT! | SDF tiles (1° × 1°) | 1 or 3 arc-seconds | 1″ ≈ 30 m: loses most of the 5 m detail |
| Sionna RT | 3D scene (terrain mesh + buildings) | local metric CRS, Mitsuba XML + PLY | Built from AHN DTM + 3D BAG |
| Quadriga-Lib, 3GPP 38.901 | no terrain; scenario per environment class | class raster | Uses the geodata class layer only |
| ns-3 + 5G-LENA | optional buildings, no terrain | local metric | Reference runs only |

Converting AHN per job is slow and wasteful, while copying a national dataset to every worker is too big (AHN 5 m DTM for NL ≈ 6.6 GB raw, AHN 0.5 m ≈ 100× that).

### Design: canonical tiles + materialised views + node cache

```
            PDOK (AHN WCS/ATOM), 3D BAG, WorldCover
                           │  geodata service (only writer of canonical data)
                           ▼
   ┌──────────── artefact store (S3-compatible: DO Spaces, MinIO locally) ────────────┐
   │ canonical/  <dataset-id>/<tile>.tif   e.g. ahn5-dtm-5m/, copernicus-glo30-2024-dtm/ │
   │             (native CRS + vertical datum, COG; buildings as .fgb)                 │
   │ views/      sha256:<recipe-hash>.{tif,asc,sdf,xml}  (derived, immutable, cached)  │
   └───────────────────────────────────────────────────────────────────────────────────┘
                           │  HTTP range reads / whole-file GET
                           ▼
   worker node: /var/cache/network-sims/geodata  (one cache per node, content-addressed)
                           │  read-only bind mount
              ┌────────────┼────────────┐
          crc-covlib   Signal-Server   Sionna RT …   (containers on the same node)
```

1. **Datasets and canonical layers.** The geodata service publishes the datasets it holds (`GET /datasets` → `TerrainDataset[]`: id, generic layer `dtm`/`dsm`/`ndsm`/`buildings`/`landcover`/`env-class`, CRS, vertical datum, resolution, WGS84 coverage, licence, priority). Per case, the highest-priority dataset covering the site is used (national LiDAR beats a global DEM). Datasets are configuration, not code: adding a country means adding dataset entries and a fetcher. For the current Dutch work it fetches AHN (DTM and DSM), 3D BAG, WorldCover and derived layers (nDSM = DSM − DTM as obstacle height, environment class) once, fills nodata, and stores them as COG tiles in the source's native CRS and vertical datum (AHN: RD/NAP; Copernicus DEM outside NL: EPSG:4326/EGM2008) on a fixed tile grid: tile size = 2000 px × pixel size (5 m → 10 km tiles, 0.5 m → 1 km tiles), aligned to the global lattice. Each layer has a **release** (`ahn4`, `ahn5`, `3dbag-2026.10`), and tiles are never overwritten: a new AHN release is a new path. A manifest per layer release lists tiles and their hashes.

2. **Terrain views (recipes).** A simulator does not ask for "AHN" but for a **view**: a small, deterministic recipe

   ```
   TerrainViewRecipe {
     dataset: "ahn5-dtm-5m", layer: "dtm",                    // TerrainDataset.id (release + resolution in the id)
     extent: {crs: <analysis CRS>, x_min, y_min, x_max, y_max}, // snapped outward to the 10 km lattice of that CRS
     target: {crs: "EPSG:4326", res: "0.000045deg", square: true, vertical_datum: "native"},
     resampling: "bilinear", nodata_fill: "fillnodata-100",
     format: "esri-ascii" | "cog" | "sdf" | "npy" | "mitsuba",
     tool_versions: {gdal: "3.8.4"}
   }
   view id = sha256(canonical JSON of the recipe)
   ```

   The recipe hash is the key, so the first job that needs a view builds it, and every later job anywhere in the pool reuses it. Snapping extents to the tile lattice means all cells of a site, and neighbouring sites, share the same few views instead of each job having its own box.

3. **Who builds views.** Default: the geodata service builds a view on request (`POST /views {recipe}` → `ArtefactRef`, single-flight: concurrent requests for one hash wait for one build). For speed, the runner may also build a view locally with the shared `geoview` library and upload it; because the id depends on the recipe, both paths give the same id. Provenance records both the recipe hash and the byte hash of the output (bytes can differ across GDAL versions, which is why `tool_versions` is part of the recipe).

4. **Node cache.** Each worker keeps one content-addressed cache directory, bind-mounted read-only into every simulator container on that node. The runner resolves all `ArtefactRef`s of a job into the cache before calling the adapter, and the adapter receives local paths. LRU eviction by size. Cloud-init can **pre-warm** a node for a case or calibration area by pulling the views listed in the job batch.

5. **Simulators read the view they declared.** `/info` of each adapter lists `terrain_inputs` (layer, format, CRS, preferred resolution). The orchestrator builds the recipe from that declaration plus the job extent, so adding a simulator with a new format means adding one recipe format to `geoview`, nothing else.

6. **Same ground for every simulator.** All views derive from the same canonical tiles, and adapters convert `height_agl_m` using the view they read. Differences between simulators are then differences in propagation, not in terrain handling, which is what the ensemble (`docs/components/propagation.md`) needs.

### DTM, DSM and buildings

The recipe chooses the layer, and the choice is a model option recorded in provenance:

- **DTM** (bare earth) for models that add clutter loss themselves or through the statistics profile (ITM, Hata, crc-covlib with clutter).
- **DTM + DSM as a pair** (`terrain` + `surface` roles) for models that separate ground from obstacles, e.g. ITU-R P.1812 in crc-covlib: the DSM forms the path profile (buildings and trees shadow), the DTM gives ground level at both ends so the receiver stays at street level. An adapter declares the surface input with `only_for_options` (e.g. only for `model: ITU_R_P_1812`), so jobs of other models do not carry or fetch it.
- **DSM alone** as an alternative terrain for ITM-type models; known to over-predict obstruction for receivers at street level (the receiver ends up on rooftops), so it is an ensemble member to calibrate, not a default.
- **Buildings** (3D BAG) as a scene for ray tracers, built per extent like any other view (`format: mitsuba`).

### Data protection

AHN, 3D BAG and WorldCover are open data, so canonical tiles and terrain views may live in a cloud bucket. Job inputs that contain **operator cell data** (positions of case cells), and every raster derived from them, are case data: in phase 1 the pool runs only on public or synthetic cells (Antenneregister, test sets). Sending case cells to cloud workers needs the explicit decision noted in `docs/infrastructure.md`; until then, case jobs run on a local pool with the same contracts and a local MinIO store.

## 7. Storage layout

One S3-compatible store with prefixes; MinIO in docker-compose locally, DO Spaces for cloud workers (open data only, see above):

```
canonical/<layer>/<release>/<res>/<tile>        open geodata, immutable
views/<sha256>.<ext>                            derived terrain/scene views
results/<job-sha256>/…                          job outputs (rasters, tables) + provenance.json
profiles/<profile-id>/…                         statistics profiles + validation reports (internal)
```

Volume estimate: AHN 5 m DTM + DSM for NL ≈ 5 GB compressed; 0.5 m only for areas actually used. One 5 m path-loss window of 30 × 30 km ≈ 36 M px ≈ 50–100 MB compressed per source, so results are kept per case and expire, while the job id lets them be recomputed exactly.

## 8. Versioning and contract tests

- `contracts/` publishes the package version = contract version; JSON Schema files are generated in CI and checked into the package.
- Every adapter image runs the **contract test suite**: a synthetic flat-earth case plus a small synthetic hill, checking output grid alignment, nodata handling, units, `height_agl` conversion and a free-space sanity bound (path loss ≥ FSPL − 6 dB: a ground reflection can at most double the field, so models with two-ray terms go up to 6 dB below free space).
- A **golden case** per adapter (fixed small public area, fixed view) records reference outputs; a change beyond tolerance after an image update fails CI and must be acknowledged, because it changes LR results.

## Open questions

1. Default `max_range_m` per band and environment, and the check that nodata competitors are truly negligible.
2. Whether Signal-Server should get numeric output (patch in our fork) or a GeoTIFF writer, instead of parsing its image output.
3. AHN release per case date: use the release closest to the case date, or always the newest? Buildings change between releases.
4. Store results in the bucket long term, or only job ids + recompute on demand.
