# Component: cell registry

Status: draft. Scope: LTE (and later NR) cells of one operator at a given date.

## What casework provides

The operator delivers per cell: **cell ID, X, Y, azimuth** (plus validity dates where available). Everything else a simulator needs (antenna height, pattern, tilt, band, power) is **estimated**, and the estimate is a statistical parameter with a prior, not a fixed value. Its uncertainty flows into the LR's model-uncertainty interval.

## Cell model

| Attribute | Source | Default / estimate | Calibrated? |
|---|---|---|---|
| Cell ID (ECGI: MCC, MNC, ECI) | Operator | — | — |
| Site position X, Y | Operator | — | — |
| Azimuth | Operator | Missing azimuth → omni (small / indoor cells) | — |
| Site grouping | Derived | Cells with same position (and same eNB ID = ECI >> 8) form a site; same azimuth on one site = one sector across bands | — |
| Band / EARFCN | Operator if given; else Antenneregister match; else survey data (ECI ↔ EARFCN) | Prior over the operator's bands | — |
| Antenna height | Antenneregister match (height per antenna); else building height at X, Y (3D BAG) + mast offset; else prior per environment class | | Yes (prior width) |
| Transmit power (RS power / ERP) | Antenneregister match (ERP per main beam); else prior per band | | Yes |
| Horizontal pattern | Generic, per band group ([antenna-priors.md](antenna-priors.md)) | 3GPP TR 36.814 shape `A(φ) = −min(12 (φ/φ₃dB)², A_m)`, φ₃dB 58–71° (85%) or 79–90° (15%), A_m 15–30 dB | Yes: φ₃dB |
| Vertical pattern | Generic, per band group | 3GPP shape, θ₃dB ≈ 10° low band, ≈ 6° 1800/2100, ≈ 5° 2600; side-lobe floor 13–20 dB | Yes: θ₃dB |
| Down-tilt | **Geometric rule (below)** | κ lognormal, median 1.5 (from real networks) | **Yes: κ** |
| Validity interval | Operator; else delivery date | | — |

## Down-tilt rule

First-order assumption: the operator aims the main beam at the ground at a fraction f of the distance to the nearest neighbouring site. Literature values and the implemented form (f = κ, g = 1, κ median 1.5, truncated, per band group): [antenna-priors.md](antenna-priors.md).

```
d_nn   = distance to the nearest other site of the same operator (and band layer),
         searched inside the sector's beam (azimuth ± 60°); fallback: nearest site in any direction
d_aim  = f · d_nn
tilt   = atan( (h_antenna − h_ground(d_aim)) / d_aim ) + ½·θ₃dB·g      (total: mechanical + electrical)
```

- f is the key parameter: prior f ~ distribution around 1.0 (first order) with 0.5 as alternative hypothesis; calibrated per environment class × band from measurements.
- g ∈ {0, 1} selects whether the beam *centre* (g = 0) or the *upper −3 dB edge* (g = 1) points at d_aim; a design choice to test in calibration.
- h_ground from the terrain model (AHN); in the Netherlands mostly flat, but it matters near dikes and in hilly areas.
- Searching "inside the beam" matches how sectors are planned: the cell faces the neighbour it hands over to.

## Calibration from measurements

The survey data gives, per ECI, RSRP at many GPS points. With a propagation model fixed, the residual pattern versus angle off boresight and versus distance identifies the horizontal beamwidth, vertical beamwidth, tilt (and so f) and power offset. Fitted hierarchically:

- per cell: f_i, power offset_i (only where that cell has enough measurements)
- per environment class × band: distribution of f, φ₃dB, θ₃dB, power offset → **prior for cells without measurements** (the normal casework situation)

Requirement: for the survey area and dates we need the **operator cell list (ID, X, Y, azimuth)**. Without it, sites can be estimated from the survey itself (cluster ECIs by eNB ID, locate by RSRP/TA) plus the Antenneregister, at the cost of extra uncertainty in the calibration.

## Analyst review: export, edit, re-import

Estimated attributes are guesses; the forensic analyst often knows better (site visit, photos, operator answers to follow-up questions). The analyst can correct them in two equivalent ways:

1. **Export → edit → re-import**: export the enriched cell list for a case (CSV / XLSX, also GeoJSON for GIS), fill gaps or correct values in a spreadsheet, re-import.
2. **Edit in the GUI**: table view plus map view (site, sector wedge with azimuth, beamwidth, tilt aim point d_aim) with editable fields.

Both go through the same import job, so the rules below apply to both.

**Export format** (one row per cell): identity columns, then per attribute three columns: `value`, `spread` (σ or min–max; empty = treat as exact), `source` (`operator` / `public_register` / `derived` / `prior` / `analyst`; `public_register` = a national antenna register, in NL the Antenneregister). Plus an empty `note` column for the analyst's justification.

**Precedence of sources** per attribute: `analyst` > `operator` > `public_register` > `derived` > `prior`. An analyst value can be exact (spread empty) or a distribution (e.g. "tilt 4–8°").

**Import rules**:

- Cells are matched on cell ID. Unknown IDs are rejected unless explicitly added as new cells (with `source = analyst` and a note).
- Only changed values become analyst overrides. Unchanged values keep their original source, so a round-trip without edits changes nothing.
- A diff preview (old → new per attribute, per cell) must be confirmed before the overrides are stored.
- Overrides are stored as a separate, versioned layer on top of the registry version: original data is never overwritten. Each override records who, when, old value, new value, note.
- Changing derived inputs (e.g. a site's position) re-runs dependent derivations (nearest-neighbour distance → tilt) unless those are overridden too.

**Effect on results**: a case result references the registry version **and** the override layer version. The report lists every overridden attribute that affects cells in the competitor set, and the LR engine can show the LR with and without overrides (sensitivity).

## Completeness checks (LR precondition)

The LR engine needs the **complete** competitor set at date t (see `lr-engine.md`). The registry reports, per case area and date:

- Cells observed in survey data (if any) but missing from the operator list.
- Antenneregister antennas near the area without a matching operator cell (possible missing site, or another operator: the register hides operator names).
- Sites whose sector azimuths leave gaps (e.g. two sectors on a three-sector site).
- Cells whose validity interval does not cover t.

These checks are part of the report data.

## API

- `POST /jobs` type `import`: operator cell list (CSV/XLSX, per-operator column mapping) → registry version.
- `POST /jobs` type `enrich`: registry version + Antenneregister + geodata + statistics profile → cells with estimated attributes as distributions (mean + spread or samples).
- `GET /cells?bbox&date&operator&technology`: cells valid at date, with estimates and provenance per attribute (operator / register / derived / prior).
- `GET /completeness?bbox&date&operator`: completeness report.
- `GET /cells/export?case&format=csv|xlsx|geojson`: enriched cells with value / spread / source per attribute.
- `POST /jobs` type `overrides`: edited export or GUI edits → diff preview; `POST /overrides/{id}/confirm` → new override-layer version.
- `GET /overrides?case`: override history (audit).

## Open questions

- Format and fields of operator cell lists in casework (do they include band/EARFCN, technology, height, validity dates?).
- Whether operator cell lists exist for the survey area and period of the reference dataset (needed for calibration).
- Matching rules between operator sites and Antenneregister antennas (distance tolerance, azimuth match).

## Test data and measurement-derived cell lists (2026-12-24)

Test area for development: **Ypenburg** (The Hague), circle of 5 km radius around WGS84 (52.037268, 4.362541) = RD (84695, 450378). Synthetic list there: 247 installations with 4G at 154 locations → 231 operator sites, 2,106 cells, 702 radio sources (site × band). The generator seeds every random draw per location / installation, so an installation gets the same synthetic operator, eNB id and antenna parameters in every area that contains it (needed to test simulation reuse across areas).

1. **Synthetic operator lists** (`tools/synthetic_cells`): real antenna positions from a public register snapshot (NL: Antenneregister via WFS, fetched as dated snapshots, never queried live in casework), synthetic everything else: MCC 001 test-network IDs, three synthetic operators, 3 sectors per macro site, LTE carriers from the survey's most common EARFCNs, heights/tilt/power drawn from priors. Fixed seed, so the ground truth is known. Register structure (NL): one row per operator installation; operators share masts and rooftops, recorded as separate rows a few to tens of metres apart (Ypenburg: 653 installations with 4G at 420 locations within 25 m; 121 locations shared by 2–5 installations). `VIERG`/`VIJFG` are 0/1 flags, not counts. The generator clusters rows within `mast_radius_m` (25 m) and gives the installations of one location distinct operators, each at its own coordinates. For Ypenburg: 612 operator sites (~200 per synthetic operator), 5,718 cells. The register gives no operator names and no cell IDs, so these lists are for testing only; for real cell lists, co-location is a strong prior when matching operator sites to register rows.
2. **Measurement-derived cell inventory** (calibration lane, planned): identify which physical antenna serves each real cell in the survey data. Per real cell (MCC + MNC + ECI): GPS-tagged RSRP, PCI, EARFCN, and timing advance on serving records (offline use only). Cells with one eNB ID share a site. Candidates: register installations with 4G near a rough position estimate. Score each (site, azimuth) by the likelihood of the measured RSRP under simulated path loss + antenna pattern + fitted power offset; all sectors of one eNB on one site. Output: cell list with assignment probabilities.
   - Use one spatial fold to place cells and another to calibrate propagation (no circularity).
   - Estimates for calibration/validation only, never a substitute for the operator list in a case.
   - The real-ID-to-site mapping is internal data.
   - Needs: points mode in the propagation adapters, `linkbudget`, measurement ingest.

## Register per-antenna data (2026-12-25)

The Dutch register's WFS has, besides the installation layer `ms:Antennes`, a per-antenna layer
`ms:Antennes_Groepen` (link `AI_ID` ∈ `ANT_IDS`): service (LTE, 5G NR, UMTS, …), height, main beam
direction, carrier frequency, transmit power (ERP, dBW), directional or not, dates. Each LTE
installation-antenna id holds one operator's sectors × carriers. Carrier frequencies cluster cleanly
by operator (co-occurrence at one installation ≥ 0.9 within an operator, ~0 between operators), so
the synthetic generator derives operators from the data without operator names. For cell registry
work this layer is the `public_register` source for height, azimuth, band and power estimates;
operator lists still supply cell ids, and tilt stays a prior.
