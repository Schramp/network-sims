# Antenna priors: downtilt, beamwidths, side lobes

Status: v1 implemented in `tools/synthetic_cells/antenna.py` (synthetic cell lists). The same
priors apply to real operator lists, where tilt and antenna type are normally unknown
(see [cell-registry.md](cell-registry.md)).

Public registers (e.g. the Dutch Antenneregister) give height, main beam direction, frequency and
ERP per antenna, but no tilt and no antenna type. Tilt and the antenna pattern are therefore priors.
They matter: a vertical beam that is too wide gives distant cells several dB too much signal.

## Settings sets

The priors live in a YAML file with **named settings sets**
(`tools/synthetic_cells/antenna-settings.yaml`). A run chooses one
(`--antenna antenna-settings.yaml:literature-2026-12`), and the generated list records the set's
name, values and file hash. To test an alternative, add a set and generate a second list; the
propagation jobs are shared (path loss does not depend on tilt or pattern), so only the link budget
and the downstream maps change.

Sets now:

| Set | Tilt | Vertical HPBW | Horizontal HPBW | Side lobes |
|---|---|---|---|---|
| `legacy-36814` | N(4°, 2°), no bounds | 10° all bands | 65° | 30 dB floors |
| `literature-2026-12` (default) | geometric rule per band group, truncated | per band group (below) | 58–71° (85%), 79–90° (15%) | SLA_v U(13, 20) dB, A_m U(15, 30) dB |

Distribution specs: fixed number, normal (optionally truncated), lognormal, uniform, mixture.

## Tilt model (`geometric`)

Planning rule: the upper −3 dB edge of the vertical beam is aimed at the coverage edge.

```
tilt = g·θ3dB/2 + atan((h − h_rx) / (κ·D)) + δ_group + ε        truncated to [lo, hi]
```

- `g` edge fraction: 1 = upper −3 dB edge at the coverage edge (mid / high band), 0.5 for the low
  band (coverage layer aimed between beam centre and upper edge; with its wide beam the full
  upper-edge rule gave ~9° average, against ~3° typical below 1 GHz in ITU-R M.2292).

- `h` antenna height (register), `h_rx` = 1.5 m.
- `D` distance to the nearest other site of the same operator with a cell in the same band group,
  ignoring sites within `colocated_m` = 100 m (registers list several antenna ids per mast or
  rooftop; without this, D collapsed to metres and tilts hit the upper bound). Fallback
  `default_spacing_m` when there is none in the area.
- `κ` coverage edge as a multiple of D; lognormal, median 1.5, σ_log 0.5, drawn **per operator**
  (a planning style). Median 1.5 reproduces the two documented real networks: ≈ 4° average
  (urban WCDMA 2.1 GHz, ~30 m, ISD 400–1200 m; Simonsson et al., VTC 2011) and 6.1° average
  (LTE 2.6 GHz, ISD 260 m, 5.4° beam; Nguyen et al., VTC-Fall 2013). Simulation optima
  (κ ≈ 0.67, Isotalo 2005) tilt 1–2° more than real networks.
- `δ_group` offset per operator and band group: low band N(−1.5°, 1°) (coverage layer tilted less;
  practitioner statement, unverified), others 0.
- `ε` per cell: N(0, 2°) low band, N(0, 1.5°) otherwise.
- Bounds: [0°, 14°] low band, [0°, 12°] mid / high (RET ranges of commercial panels plus
  practice "well below 10°"), [−2°, 9°] for 3.5 GHz broadcast beams.

Each cell stores the drawn tilt as an Estimate (normal, `estimate_sd`, bounds `lo`/`hi`), so the
Monte Carlo draws around it within the physical range (contract 0.6.0: Estimate bounds).

Result for the Ypenburg test list (register-based, 2,110 cells, nearest same-band site median
≈ 630 m): tilt median / 10–90% range low 3.9° (0.6–7.3°), mid 4.4° (2.1–7.0°), high 4.3°
(2.1–6.9°); 7% of low-band cells at the 0° bound. Consistent with the two real networks
(≈ 4° and 6.1° averages) and practice (4–6°, "well below 10°").

Draw hierarchy: per operator κ, δ; per (site, band group) one antenna type (beamwidths, side
lobes); per cell ε. For a synthetic truth list κ and δ are set to their central values
(`operator_hyperparameters: central`, default): a single random draw per operator made one
synthetic operator's network nearly flat (κ = 2.84 gave a median low-band tilt of 1.5°). Their
uncertainty stays in each cell's tilt estimate (`estimate_sd`) and so in the Monte Carlo;
`draw` restores per-operator draws, e.g. to generate several plausible networks.

## Pattern per band group

| Group | MHz | Vertical HPBW | Notes |
|---|---|---|---|
| low | 600–1000 | lognormal median 10° (σ_log 0.2), 80%; U(14°, 18°), 20% | short (1.4 m) panels have wide low-band beams; HPBW ≈ 58°·λ/L |
| mid | 1400–2300 | N(6.2°, 0.8°) in [4.5°, 8°] | 1500 (SDL), 1800, 2100 |
| high | 2300–3000 | N(5.2°, 0.6°) in [4°, 7°] | 2600 |
| cband | 3000–4200 | 6° / 12° / 25° (0.5 / 0.4 / 0.1) | broadcast (SSB) envelope of active antennas, not data beams |

Shape: TR 36.814 parabola `A = −min(12(φ/φ3dB)² + 12((θ−tilt)/θ3dB)², A_m)` with the vertical term
capped at SLA_v. A floor of 13–20 dB instead of 30 dB approximates the first upper side lobe
(−13 to −18 dB in datasheets, about −15 dB in ITU-R F.1336 with k_v = 0.3) and null fill below the
beam. A_m 15–30 dB covers datasheet front-to-back (25–38 dB) and its in-situ degradation (about
20 dB worse in one measurement).

Effect against the legacy set (30 m mast, mid band): at 1–3 km the 10° beam gave 3.5–6 dB more
signal than a 6° beam with a realistic tilt; that inflated the reach of distant 1800 / 2100 cells.

## Not modelled (v1)

- Electrical vs mechanical split (pattern behind the antenna differs slightly); 0° mechanical
  dominates in practice.
- 6-sector sites (33–35° beams); could be detected from register azimuth spacing.
- Neighbour search inside the beam (cell-registry.md) — v1 uses the nearest site in any direction.
- Beamwidth and side-lobe uncertainty in the Monte Carlo: the pattern is fixed per cell in a list;
  compare settings sets instead, or give the pattern estimates later.
- Shared RET on 1800 / 2100 ports (same tilt on both).

## Calibration (later)

From the survey measurements near masts (150 m – 3 km): with the propagation model fixed, the
RSRP residual versus elevation angle identifies tilt and vertical HPBW (and the side-lobe floor
near the mast), residual versus angle off azimuth the horizontal HPBW and front-to-back. Fit
hierarchically (operator → band group → site → cell) to update κ, δ, ε and the beamwidth priors.
Known biases: one dominant operator in the data, roads only, configurations change over time.

## Sources

Planning rule and optima: Isotalo, MSc thesis, Tampere UT 2005; Niemelä, Isotalo, Lempiäinen,
EURASIP JWCN 2005 (doi:10.1155/WCN.2005.816); Yilmaz, MSc thesis, Aalto 2010. Real networks:
Simonsson, Johansson, Lundevall, VTC 2011; Nguyen et al., VTC-Fall 2013; Rodriguez et al.,
VTC-Fall 2012. Standards: 3GPP TR 36.814, TR 36.873, TR 38.901; ITU-R M.2292 (typical downtilt
3° rural / below 1 GHz, 6° suburban, 10° urban), F.1336-5, M.2101. Datasheets: CommScope/Andrew
SBNHH-1D65A/B/C, NHH-65B-R2B, RRV4Q4-65D-R7; NGMN BASTA white paper. Horizontal sectorisation:
Joyce et al., IEEE TVT 2016.
