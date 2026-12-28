# network-sims: user manual (state 2026-12-25)

What works today, how to run it and how to read the results. The GUI serves this manual as
`/manual.html` (the ⓘ icons link to its sections); after editing this file run
`python services/gui-api/tools/build_manual.py` (CI checks that the HTML is current). Design documents are in
`docs/` (architecture, contracts, components); this manual covers only what is implemented.

> **Status warning.** Everything below runs on **synthetic cell lists** and **literature /
> expert priors**. Nothing is calibrated against measurements. Outputs are marked
> `literature-priors` and are **not for casework**.

## 1. What the system does

```
cell list ──► area simulation (path loss per radio source) ──► GUI: RSRP / strongest cell
                                                          └──► network behaviour (Monte Carlo)
                                                                 ├─ map: P(serving cell | x)
                                                                 └─ likelihood: P(E | H), LR
```

| Step | Component | Output |
|---|---|---|
| Cell list | `tools/synthetic_cells` (synthetic operators from a public antenna register) | sites + cells JSON (contract shapes) |
| Area simulation | orchestrator + runner + `prop-crc-covlib` (Longley-Rice, ITU-R P.1812 with DTM + DSM, …) | one isotropic path loss raster per radio source (site position × height × frequency) |
| Link budget | `libs/linkbudget`, `libs/area` | RSRP per cell = power + antenna pattern (azimuth, tilt) − path loss; computed on the fly |
| Network behaviour | `services/nb-mc` | P(serving cell \| x) maps; likelihoods and LRs for hypotheses |
| GUI | `services/gui-api` (MapLibre front end) | interactive map |

Path loss does not depend on azimuth, tilt or power, so those can be edited in the GUI without
a new simulation. Height, position and band changes need new propagation.

## 2. Running the stack

Everything runs in Docker Compose (`deploy/compose.yaml`); images come from GHCR (built by CI).
All ports bind to `127.0.0.1` only: there is no public access yet (later: Caddy + oauth2-proxy).

| Port (worker localhost) | Service |
|---|---|
| 8001 | orchestrator (queue, areas, job listing) |
| 8002 | geodata |
| 8080 | static dev viewer |
| 8090 | gui-api + GUI |

### 2.1 Worker (DigitalOcean, short-lived)

On the control host, from the repo copy (`~/network-sims`):

```sh
infra/scripts/worker.sh up s-8vcpu-16gb       # create, wait for cloud-init (TTL 4 h, watchdog destroys it)
infra/scripts/worker.sh extend 4              # keep it 4 more hours
infra/scripts/worker.sh sync                  # copy the repo copy to /work/network-sims on the worker
infra/scripts/worker.sh ssh [cmd]             # shell / command on the worker
infra/scripts/worker.sh status
infra/scripts/worker.sh backup                # save the stack's state on the control host
infra/scripts/worker.sh restore               # put the saved state into a fresh worker's running stack
infra/scripts/worker.sh down                  # back up, then destroy (droplet, firewall, ssh key)
```

**Persistence.** The stack's data lives on the worker. `backup` copies it to the control host
(`~/network-sims-data/worker-state`, override with `STATE_DIR`): a database dump (queue, areas,
job registry, labels; the previous dump kept as `.prev`) and the data volumes `results` (path
loss), `nbout` (maps), `geostore` (terrain cache) and `out` (viewers), incrementally and never
deleting (an empty fresh worker cannot wipe a backup). Derived work data under `/work` is kept too
(`BACKUP_WORK_DIRS`, default `survey/db rt`: survey database, ray-tracing results); raw inputs such
as the survey export are not, they stay on the control host. A worker that never ran the stack
(only used for `/work` jobs) has no database: the backup skips database and volumes and keeps the
previous ones. `down` and the watchdog back up before destroying; `NO_BACKUP=1 worker.sh down`
skips it. On a new worker: `up`, then `restore` copies the work dirs back; after the first start
below, `restore` again also stops the services, copies the volumes back, replaces the database and
restarts. The tile cache is not kept (rebuilt on demand).

First start on a new worker:

```sh
cd /work/network-sims/deploy
printf 'POSTGRES_PASSWORD=%s\nORCH_WORKER_TOKEN=%s\nTAG=latest\n' "$(openssl rand -hex 16)" "$(openssl rand -hex 16)" > .env
docker compose pull && docker compose up -d
```

Optional: PostGIS. Add `POSTGRES_IMAGE=postgis/postgis:16-3.5` to `deploy/.env` (Debian tag, not
`-alpine`) and `docker compose up -d postgres`; the data volume stays as it is. The two images
may sit on different Debian releases (glibc), so rebuild the text indexes once after switching:
`docker compose exec postgres psql -U networksims -c 'REINDEX DATABASE networksims'` (the
database is small). See `docs/architecture.md`, Storage.

Restoring earlier work (areas, path loss, maps): `infra/scripts/worker.sh restore` on the control
host once the stack runs (section 2.1, Persistence). The stored artefact URIs are
`file:///data/results/...`, so the volumes keep their names and mount paths.
Updating after a CI build: `docker compose pull <service> && docker compose up -d <service>`.

### 2.2 Opening the GUI

From a laptop, through the control host (which forwards to the worker's localhost):

```sh
ssh -t -L 8090:127.0.0.1:18090 <control-host> '~/network-sims/infra/scripts/worker.sh tunnel 18090 8090'
```

Then open <http://localhost:8090/>. The GUI state (area, operator, layer, cell, edits, map job)
is kept in the URL after `#`, so a URL can be bookmarked or shared.

Privacy note: the GUI still loads OpenStreetMap tiles and MapLibre from public CDNs, which
reveals the viewed area to those parties. Self-hosting is required before case data is used.

## 3. Area simulations

An **area** = all radio sources of a cell list, each simulated on its own grid (site ± range).
Jobs are content-addressed and area-independent: overlapping areas reuse finished jobs.

```sh
# synthetic operators (internal output; never commit generated lists)
python3 tools/synthetic_cells/generate.py --register antennes.gpkg --mapping nl-antenneregister.yaml \
    --profile profile-nl-lte.yaml --circle <x>,<y>,5000 --seed 1 --out <prefix>

# submit (on the worker), follow progress
python3 deploy/scripts/submit_area.py <prefix>.truth.json --name <name> --pixel 25 --range 5000 \
    --model LONGLEY_RICE            # or ITU_R_P_1812 (uses the surface model DSM)
```

`GET /areas` on the orchestrator lists areas with job counts; the GUI shows them in the
**Area** drop-down. A typical 5 km area (702 radio sources) takes ~1 h for P.1812 on 8 vCPUs.

## 4. The GUI

### 4.1 Side panel

| Control | Meaning |
|---|---|
| **Area** | area simulation to show (name; implementation, model, pixel size and job counts below it) |
| **Operator (MNC)** | operator whose cells compete; a phone only uses its own operator's cells |
| **Layer** | what the map colours (see 4.2) |
| **X dB** | threshold for the "cells within X dB" layer |
| **Map job** | finished network-behaviour map for this area (drop-down) |

The Area and Map job lists reload when you point at or touch them, every minute while the page is
visible; the current selection is kept.
| **Opacity** | of the coloured layer |
| **Sector azimuths** | lines from each site in the cell's direction and colour; longer = lower frequency band |

### 4.2 Layers

Simulation layers (mean RSRP, no fading, no cell-selection rules):

| Layer | Shows |
|---|---|
| Strongest cell | cell with the highest mean RSRP (cell colour) |
| Strongest RSRP | that RSRP in dBm |
| Margin to 2nd strongest | dB between best and second best; small = border region, several cells plausible |
| Cells within X dB | number of cells within X dB of the strongest |
| Selected cell RSRP | RSRP of the selected cell everywhere |

P(serving) layers (need a **Map job**; only for that job's operator):

| Layer | Shows |
|---|---|
| Most likely serving cell | cell with the highest P(serving); more opaque = more probable |
| P(most likely cell) | 0–1: how decisive a location is (yellow ≈ one cell, purple ≈ several compete) |
| P(selected cell) | probability that the selected cell serves, per location = **likelihood surface** of one record with that cell (see 6) |
| P(no service) | probability of no suitable cell |

Differences between "Strongest cell" and "Most likely serving cell" come from the cell-selection
rules: band priorities (a weaker cell on a preferred band can win), hysteresis, fading.

### 4.3 Clicking the map (Point)

- **P(serving)** table (when a map job of this operator is selected): the most likely cells with
  their probability, mean RSRP, rank by RSRP (#) and band; listed cells + P(other) +
  P(no service) = 1. A weaker cell (high #) can be the most likely one: idle phones first pick
  the highest-priority band whose cell is good enough (TS 36.304), not the strongest cell. The
  band priorities are a prior until calibrated per operator, so these probabilities depend on it.
- **RSRP** table: the operator's cells at that point, strongest first, with distance.
- Click a row to select the cell (the map flies to it).

### 4.4 Cells and edits

The **Cells** list shows the operator's cells (colour, key `mcc-mnc-eci`, EARFCN, azimuth,
tilt). Selecting a cell (list, sector line or point table) opens the **Cell** panel:

- Edit **azimuth, tilt, power** and press **Apply**: the map recomputes immediately (no new
  simulation). Edits are stored server-side under an id (`ov` in the URL); **Reset** removes them.
- **Show this cell's RSRP** / **Show P(this cell)** switch to the matching layer.

Edits apply to the simulation layers only; P(serving) maps are fixed job results (rerun the map
job to include changed parameters).

## 5. Network behaviour jobs

Both job types take finished areas (one per propagation model; several = model ensemble), a
**statistics profile** (priors for shadowing, model bias, idle / connected rules, device
offset, ε floor) and a **usage profile**. Bundled defaults:
`services/nb-mc/src/nb_mc/profiles/literature-lte-v0.json` (every prior has a source note) and
`usage-presets.json` with `data-heavy`, `chat-only`, `idle-only`.

### 5.1 Map: P(serving cell | x)

```sh
python3 deploy/scripts/submit_behaviour.py map --name "Ypenburg · op 01 · chat-only" \
    --area <area-id>=crc-covlib:LONGLEY_RICE --area <area-id>=crc-covlib:ITU_R_P_1812 \
    --mcc 001 --mnc 01 --usage chat-only --pixel 50 [--record-type sms|voice_start|voice_end|data] \
    [--bbox lon_min,lat_min,lon_max,lat_max] [--sampling '{"outer_draws": 20, "inner_draws": 10}']
```

- `--name` is a label shown in the GUI drop-down; it is not part of the job id (resubmitting
  the same job with another name renames it, no recomputation).
- Default extent: the operator's sites plus 1 km. Ypenburg, 50 m, 47 k pixels, 744 cells,
  20 × 10 draws: ~13 min on 8 vCPUs.
- Output: a raster with the top-8 cells and probabilities per pixel + P(other) + P(no service),
  and a JSON with the cell table and every parameter draw.

### 5.2 Likelihood: P(E | H) and LR

Evidence and hypotheses are JSON files in contract shapes (`contracts/schemas/Evidence.json`,
`Hypothesis.json`):

```json
{"records": [{"cell": {"mcc": "001", "mnc": "01", "technology": "lte", "eci": 247367936},
              "record_type": "sms"}]}
```

```json
[{"id": "H1", "label": "address A", "location": {"kind": "point",
   "position": {"lon": 4.3626, "lat": 52.0369}, "sigma_m": 25}},
 {"id": "H2", "label": "area B", "location": {"kind": "area", "polygon": [
   {"lon": 4.37, "lat": 52.04}, {"lon": 4.38, "lat": 52.04}, {"lon": 4.38, "lat": 52.045}]}}]
```

```sh
python3 deploy/scripts/submit_behaviour.py likelihood --name "test case" \
    --area <area-id>=crc-covlib:LONGLEY_RICE --evidence ev.json --hypotheses hyps.json --usage chat-only
```

Result (`likelihood.json`): per hypothesis log10 P(E | H) and per pair log10 LR, each as
median, mean, 5–95 % interval over the parameter draws and Monte Carlo standard error; plus
every draw's parameters and likelihoods (for sensitivity analysis). Several records under one
hypothesis share the shadowing realisation (not a naive product). Default sampling for
likelihoods is 200 × 50 draws; only the hypotheses' pixels are computed.

v0 supports **static** hypotheses (point ± σ, polygon) only; semi-static (crime scene with
approach paths) and moving (trajectory) hypotheses are designed but not implemented.

## 6. Reading the results

- **A map is not an LR.** P(cell | x) is the forward model: if the phone were at x (static,
  long dwell, given usage profile and record type), which cell would appear in a record. It
  sums to 1 over cells at one location.
- **Evidence turns it into a likelihood.** For an observed cell c, P(c | x) over x is the
  likelihood surface ("P(selected cell)" layer). It does not sum to 1 over the map; "probability
  per m²" only exists after normalising (flat prior).
- **Evaluative LR** = likelihood ratio between hypotheses fixed *before* seeing the evidence:
  use the likelihood job.
- **Investigative LR map** (H1 = best location chosen from the evidence): every value ≤ 1
  relative to the best point; for finding where to look, never for evaluating. Not in the GUI yet.
- **Several records**: do not multiply single-record maps (shared fading); use the likelihood job.
- **Assumptions to state** with every number: operator, usage profile, record type, dynamics
  (static), outdoor at 1.5 m, models in the ensemble, profile name and its calibration status.

## 7. Known limitations (v0)

- Priors are literature / expert values; no calibration lane yet (survey ingest, two-phone
  experiment: `docs/components/calibration-validation.md`).
- Simplified rules: higher-priority layers measured at the 36.304 minimum rate; connected mode
  only A3 within the layer and A4 steering to one preferred layer; no carrier aggregation.
- No spatially correlated shadowing; no indoor / vehicle loss; heights not varied.
- Cells outside the configured LTE layers (e.g. supplemental downlink) cannot be camped on; no 5G.
- GUI: no evidence / hypothesis panel; P(serving) maps per operator and per usage profile are
  separate jobs.
- Third-party map tiles and CDN in the GUI (see 2.2).

Full list of simplifications: `docs/components/network-behaviour-mc.md` §9.
