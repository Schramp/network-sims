# Web UI: area selection, reuse, merging, interactivity

Status: design discussion (2026-12-24). The first version is the static viewer from
`tools/area_rsrp` (pre-rendered PNGs, no backend). This document describes where the
UI goes and what the backend must offer to make it interactive.

## 1. Separate what is expensive from what is cheap

The pipeline has three steps with very different costs:

| Step | Depends on | Cost | Consequence for the UI |
|---|---|---|---|
| **Propagation** (path loss per radio source) | site position, antenna height, frequency (band), terrain, model, pixel size, range | 5–20 s per source per core | Run only when position, height, band or model change. Cache and reuse everywhere. |
| **Link budget** (RSRP per cell) | path loss + azimuth, tilt, pattern, power | milliseconds per cell | Can run on demand, per viewport or per click. No queue. |
| **Selection / LR** (strongest cell, P(serving), LR) | RSRP of all competing cells + behaviour model + evidence | milliseconds to seconds | On demand, per area or per hypothesis. |

Interactivity follows from this split: editing azimuth, tilt or power, choosing a
cell list version or an operator never needs a new simulation. Only new or moved
sites, changed heights, a new band or another model do.

## 2. Reuse: make simulations independent of the area

Today a job contains the whole area grid, so the same site in a slightly different
area is a different job (moving the Ypenburg centre by 950 m reused nothing).

Implemented 2026-12-24: each job gets its **own grid**: the
window around its site, snapped to the CRS lattice (`GridSpec.covering` of the site
± range). The lattice makes windows of different jobs line up pixel for pixel, so
composites can still be assembled. The job id then depends only on

    source (position, height, frequency) + terrain view + model options + pixel size + range

and is the same for every area, cell list or case that contains that source. The site
label inside the job is derived from the position (`pos:<lon>,<lat>`), so how a cell list
names its sites does not matter; the real site id stays in the area manifest. The area id
covers the request and the planned job ids, so a planning change gives a new area.
First check: two 5 km Ypenburg circles 950 m apart share 640 of 702 jobs.

Supporting rules:

- **Standard pixel sizes** per purpose (e.g. 10 m detail, 25 m default, 50 m overview)
  and a **range ladder** per band (e.g. 5 / 10 / 20 km), so requests fall on the same
  keys instead of 24 m vs 25 m or 4.9 vs 5 km.
- **Covering reuse**: a finished job with a larger range on the same lattice can be
  cropped for a request with a smaller range. The orchestrator looks this up before
  queueing (exact hash first, then "same source and lattice, range ≥ needed").
- Terrain views are already shared (10 km snapped extents, `view_id` = recipe hash).

## 3. Area = a view over cached sources, not a simulation

With area-independent sources an **area** becomes a cheap object:

    area = evaluation region + cell set (registry snapshot / synthetic list / override layer, date)
           + link-budget settings + simulator choice  →  set of source jobs (mostly cached)

**Selecting an area** in the UI:

1. Draw a circle or polygon, or type centre + radius (WGS84 or the dataset's grid).
2. The UI shows the **evaluation region** and a **margin** around it (default: the
   largest range in the ladder for the bands used). Cells inside region + margin take
   part, because cells just outside still compete for positions near the edge. Without
   the margin, serving probabilities near the edge are too optimistic.
3. Choose cell set and date, operators, simulator(s), pixel size.
4. Before submitting, the UI shows the **cost**: sources needed, how many are already
   cached, estimated time on the current workers.
5. Results stream in: the map fills in per source as jobs finish (progress via
   server-sent events).

## 4. Merging

Because sources are independent, "merging" reduces to combining source results.

| Kind | What it means | How |
|---|---|---|
| **Adjacent or overlapping areas** | Ypenburg + Delft | Union of the source sets; composites over the union. No recomputation. |
| **Cell list versions** | synthetic vs operator list vs analyst overrides | Same sources where position, height and band match; only the link budget differs. Show side by side or as a difference map. |
| **Simulators** | crc-covlib vs Signal-Server vs Sionna | Different source jobs (implementation is part of the key). Compare per cell (difference map, scatter), or combine in the radio-map fusion component (ensemble with between-simulator error covariance; `docs/architecture.md`, component 3b). |
| **Simulation + measurements** | case measurements, calibration surveys | Not a merge in the UI: the radio-map update component conditions the prior on measurements; the UI shows prior and posterior side by side. |

Rules: a merged view always records its parts (source job ids, cell list version,
simulator versions) so a result can be traced and reproduced. Different pixel sizes or
CRSs are not merged silently; the UI resamples only for display.

## 5. Interactivity: levels

| Level | What the analyst can do | Backend needed |
|---|---|---|
| **L1 static** (now) | Pan/zoom, switch operator and layer, click for strongest cell | none (static files) |
| **L2 dynamic layers** | Any cell's RSRP, strongest cell, margin, number of cells within X dB, per operator/band; cell table linked to the map (click cell ↔ highlight coverage); hover readout; swipe/side-by-side compare of two operators, cell lists or simulators | **tile endpoint** computing composites on the fly from cached per-source path loss COGs + current cell parameters (numpy; tiles cached by parameter hash) |
| **L3 editing** | Drag an azimuth handle, tilt/power sliders → map updates in < 1 s (link budget only); add or move a site / change height → new propagation job, shown as pending, filled in when done; export/import of edited cell settings (override layer, audited) | L2 + job submission and progress (SSE) from the UI |
| **L4 forensic** | Enter CDRs (time, cell); draw hypotheses (point with uncertainty, area, prior raster); LR for H1/H2 with uncertainty interval; LR map clearly labelled investigative (H1 chosen from the evidence, every LR ≥ 1); report export | network-behaviour and LR engine services; case store with access control |

L2 is the step that makes the UI genuinely interactive: replace pre-rendered PNGs by
a small tile service. It reuses `ns_linkbudget` and the per-source path loss rasters
that already exist; no new simulation work.

## 5a. Tile caching (gui-api)

Tiles are computed on demand; the cache is tied to what actually affects a tile:

- **Key per tile** = area + finished sources whose range overlaps the tile (job ids) +
  operator + overrides of those sources' cells (+ cell for the single-cell layer, threshold
  for the count layer). A finished job or an edit invalidates only tiles within range of it.
- **Composite cache**: strongest / second strongest RSRP and cell index per tile (float16 /
  int16, ~0.4 MB). Strongest cell, strongest RSRP and margin are colourings of one
  composite, so switching layers needs no computation.
- **HTTP**: the key is the ETag. Complete areas: `max-age=86400, immutable`; running areas:
  `no-cache`, so the browser revalidates and gets `304 Not Modified` when nothing nearby
  finished.
- **Link budget**: geometry (bearing, elevation angle) once per radio source; sectors only
  add their pattern.
- Remaining latency: SSH tunnel + 6 browser connections per host; goes away with HTTP/2
  behind Caddy.

## 5b. Planned feature: indoor toggle (building entry loss)

Status: documented for later (2026-12-25). Today the receiver is outdoors at street level
(1.5 m) with no building entry loss.

**What.** A GUI switch *outdoor / indoor traditional / indoor thermally efficient* plus a
probability slider, applied in the link budget, so no new simulation is needed.

**Model: ITU-R P.2109** (building entry loss), per cell from its frequency and the elevation
angle (already computed per source in `ns_linkbudget.geometry`):

- Building type: *traditional* vs *thermally efficient* (metallised glass, foil insulation).
- Probability P: loss not exceeded at P % of locations (median = 50 %).
- Indicative medians below 3 GHz (own calculation from the P.2109 formulas, to verify in the
  implementation): traditional ~14 dB at 800 MHz, ~15 dB at 2.6 GHz; thermally efficient
  ~31 dB at both. Spread between locations ~10 dB (σ), larger than the band difference.

**What it will and will not show.**

- Below 3 GHz P.2109 is only weakly frequency dependent; low band "wins" indoors mainly
  through lower path loss and because a uniform loss pushes high bands below usable level
  first.
- The *strongest cell* layer changes little (a near-uniform loss shifts all cells); the
  *RSRP* layer drops, and a new **"cells above X dBm"** layer shows indoor coverage holes and
  where only low band remains.
- Real band choice indoors follows idle-mode reselection priorities and thresholds; that
  belongs to the network-behaviour component (`network-behaviour.md`, indoor/outdoor row).

**Implementation sketch.**

1. `ns_linkbudget`: `building_entry_loss_db(f_mhz, theta_deg, kind, p)` per P.2109 (tests
   against the recommendation's example values).
2. gui-api: tile / point / cells parameters `indoor=traditional|efficient&p=50`, part of the
   tile key; new layer `above` with a threshold.
3. GUI: switch, P slider, threshold for the new layer.
4. Later: building footprints (BAG / OSM buildings) so indoor applies only to pixels inside
   buildings; floor height; indoor measurements, when available, to calibrate.

**Forensic use.** Indoor/outdoor is a hypothesis attribute (`lr-engine.md`): an explicit
choice or a prior mixture (e.g. 80 % indoor) with the P.2109 spread as uncertainty, never a
silent global setting. Drive-survey calibration does not cover indoor penetration
(`calibration-validation.md`, road bias).

## 6. Architecture of the UI

```
browser (MapLibre GL, TypeScript, Vite build; state in the URL)
   │  HTTPS, Google SSO
Caddy ─► oauth2-proxy ─► gui-api (FastAPI, backend for the frontend)
                            ├─► orchestrator   (areas, jobs, progress)
                            ├─► tile endpoint  (dynamic RSRP / selection tiles from the results store)
                            └─► static         (frontend build, basemap PMTiles)
```

- **gui-api** is the only service the browser talks to. It takes the user identity
  from oauth2-proxy headers, logs actions (audit trail for casework) and calls the
  internal services. Component APIs stay internal (see `docs/infrastructure.md`).
- **Map library: MapLibre GL.** WebGL raster and vector layers, custom layers for
  client-side colouring, good PMTiles support. `docs/architecture.md` (component 15)
  still names OpenLayers; its strength is native display in national grids, which we
  do not need (display in Web Mercator, computation stays in the analysis CRS).
- **Self-hosted basemap and libraries**: an OSM-based PMTiles extract of the country
  served by our own server, MapLibre bundled in the build, no CDN. Otherwise the
  browser tells third parties which area an analyst looks at (same reason as no live
  WFS queries in casework).
- **Raw values to the browser where useful**: for one selected cell or a small area,
  the gui-api can send float rasters (e.g. 400 × 400 path loss, ~0.6 MB) so azimuth
  and tilt sliders recompute RSRP in the browser without a round trip.

## 7. Proposed order

1. ~~**Area-independent source grids** in the orchestrator~~ (done; covering reuse later).
   Small change, large saving; prerequisite for everything below.
2. **gui-api + tile endpoint** (L2) on the compose stack, still localhost/tunnel only;
   static viewer becomes its first page.
3. **Area selection in the UI** (draw, margin, cost estimate, live progress).
4. **Cell editing** (L3) with override layer and export/import.
5. **Caddy + oauth2-proxy + hostname** when a persistent host is chosen.
6. Forensic screens (L4) once network-behaviour and the LR engine exist.
7. Indoor toggle (section 5b): P.2109 building entry loss in the link budget.

## Open questions

- Range ladder and standard pixel sizes per band (calibration data can tell how far
  cells really serve).
- Where the persistent GUI host lives (control host is small; worker is short-lived).
- Frontend framework on top of MapLibre (plain TypeScript vs Svelte): decide when L3
  forms need it.
