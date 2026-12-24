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
| Horizontal pattern | Generic | 3GPP TR 36.814 shape `A(φ) = −min(12 (φ/φ₃dB)², A_m)`, φ₃dB ≈ 65–70° (realises a 120° sector: ≈ −10 dB at ±60°), A_m = 25 dB. Option: flat 120° sector | Yes: φ₃dB |
| Vertical pattern | Generic | 3GPP shape, θ₃dB ≈ 10°, side-lobe level ≈ −20 dB | Yes: θ₃dB |
| Down-tilt | **Geometric rule (below)** | f = 1.0 (first order); alternative f = 0.5 | **Yes: f** |
| Validity interval | Operator; else delivery date | | — |

## Down-tilt rule

First-order assumption: the operator aims the main beam at the ground at a fraction f of the distance to the nearest neighbouring site.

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

## Open questions

- Format and fields of operator cell lists in casework (do they include band/EARFCN, technology, height, validity dates?).
- Whether operator cell lists exist for the survey area and period of the reference dataset (needed for calibration).
- Matching rules between operator sites and Antenneregister antennas (distance tolerance, azimuth match).
