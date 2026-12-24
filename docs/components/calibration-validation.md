# Calibration and validation lane

Status: draft. Scope: single CDR points. Runs offline as batch pipelines; never in the case path.

## Purpose

1. **Calibrate**: learn location-independent parameters (the *statistics profile*) that the case lane needs when no measurements of the case area exist.
2. **Validate**: show, on areas the calibration never saw, how well the whole chain performs, down to the LR (Cllr, Tippett, ECE). This is the evidence that the method is fit for casework.
3. **Compare**: score drop-in implementations (simulators, fusion, network-behaviour models) on the same data and metrics.

## Pipeline

```
survey logs ─► 1 ingest & clean ─► 2 resolve cells ─► 3 split (spatial blocks)
                                                          │
            ┌─────────────────────────────────────────────┼──────────────────────────┐
            ▼ FIT blocks                                  ▼ CALIBRATE-LR blocks      ▼ TEST blocks
   4 simulate at measurement points             6 synthetic CDR cases         6 synthetic CDR cases
   5 fit profile parameters ──► profile ──────► LR calibration fit ──► profile ──► 7 metrics ──► validation report
```

### 1. Ingest and clean (measurement store)

- Importers per source (Network Survey first; Cellscanner, scanner formats later) → one `Measurement` schema, stored as Parquet partitioned by operator / month.
- One **snapshot** = one measurement epoch (Network Survey `groupNumber`): position, time, serving cell + all neighbour readings (RSRP, RSRQ, SNR).
- Filters (parameters, recorded in the manifest): home-network only per profile (e.g. MCC 204 for NL), GPS accuracy ≤ threshold (start: 20 m), maximum location age, plausible speed.
- Derived per snapshot: environment class (from geodata), speed (from consecutive fixes), device, mission.
- Thinning: consecutive snapshots are strongly correlated; keep at most one snapshot per cell per N metres of track (start: 25 m) to avoid one slow drive dominating.

### 2. Resolve cells

- Serving records carry the full cell ID → join with the cell registry valid at the measurement date.
- Neighbour records often carry only PCI + EARFCN → resolve to the nearest registry cell with that PCI/EARFCN; ambiguous cases dropped and counted.
- Cells absent from the registry are counted (feeds the registry completeness statistics) and excluded.
- Requires an operator cell list for the survey area and period; without one, sites are estimated from the survey and Antenneregister, flagged as lower-quality calibration.

### 3. Split

- **Spatial block hold-out**: the map is cut into blocks (start: 5 × 5 km); each block goes wholly to one fold: FIT, CALIBRATE-LR or TEST. Blocks are stratified so each fold has all environment classes and bands.
- Additional checks (separate reports): hold out by **device** (device effects), and by **time** (fit on older data, test on newer: cell-plan changes).
- Fold assignment is stored in the manifest; a profile is never tested on its FIT or CALIBRATE-LR blocks.

### 4. Simulate at measurement points

- For FIT blocks, the case-lane chain is run with the same implementations a profile is meant for: cell registry enrichment → propagation (each simulator) → link budget.
- Propagation adapters need a **points** mode in addition to grid mode (predicted path loss / RSRP at a list of coordinates), so the simulators don't have to produce full rasters for calibration.

### 5. Fit profile parameters

Each fit is a drop-in implementation (start with maximum likelihood; hierarchical Bayesian, e.g. PyMC / NumPyro, later). Indexed by environment class × band × technology (× operator where relevant).

| Parameter group | Fitted from | Feeds |
|---|---|---|
| Propagation bias b_k and σ per simulator k | Residuals: measured RSRP (serving + neighbours) − predicted | Fusion |
| Between-simulator error covariance Σ | Joint residuals of all simulators at the same points | Fusion (ensemble) |
| Antenna hyperparameters: tilt factor f, φ₃dB, θ₃dB, power offset | Residual pattern vs angle off boresight and distance, per cell → distribution per class | Cell registry priors |
| Device / in-vehicle offset | Residual level difference between devices and mounting | Fusion (observation noise), indoor handling |
| Selection parameters: layer priority per EARFCN, offsets / hysteresis, idle/connected mixture | Serving flag vs RSRP of all visible cells | Network-behaviour model |
| ε floor | Rate of serving cells the model gives (near-)zero probability on FIT blocks | Network-behaviour model |
| LR calibration function + bounds | Synthetic CDR cases on CALIBRATE-LR blocks (via `lir`) | LR engine |

Deferred (multi-record): shadowing correlation length and cross-site correlation.

### 6. Synthetic single-CDR cases

From a held-out serving snapshot (true position x₀, serving cell c₀):

- **H1**: hypothesis of a chosen type and size that contains x₀, **with x₀ placed randomly inside** it (never at the centre; centring would make results optimistic).
- **H2**: hypothesis of the same type and size at distance d in a random direction, not containing x₀.
- Evidence: c₀ (time = snapshot time, cell plan at that date).
- Compute LR(H1, H2) (should be > 1) and LR(H2, H1) (should be < 1).
- Stratify: environment class, band, operator, d (e.g. 250 m … 10 km), hypothesis type and size (point with 50 m uncertainty, 200 m disc, 1 km disc, building-weighted area), with / without simulated case measurements (a sparse "later survey" drawn from other snapshots in the same block).

### 7. Metrics and report

| Level | Metric | Question answered |
|---|---|---|
| Propagation | Bias, RMSE, residual σ per simulator / class / band | Which simulator predicts RSRP best where? |
| Serving model | Log-loss and Brier score of P(c \| x); reliability diagram; rank of true cell; rate of ε-floor hits | Are serving probabilities calibrated? |
| LR | Cllr, Cllr_min, Cllr_cal, ECE plot, Tippett plot, rate of misleading evidence (LR > 1 when H2 true, and reverse), largest misleading LRs | Is the LR system discriminating, calibrated and safe? |

Every metric is reported per stratum, with confidence intervals (bootstrap over **blocks**, not over points). The report compares implementation combinations side by side; it is stored with the profile and is the basis for choosing the default configuration.

## Profile artefact

- Parameters (point estimates + uncertainty or posterior samples) per index.
- Validity: simulator implementations + versions, network-behaviour implementation, region, operators, bands, time range, environment classes covered.
- Manifest: data sources by content hash (never the data itself), filters, thinning, fold assignment, code versions, random seeds.
- Validation report reference.

A case may only use a profile valid for its simulators, operator, band and date range; otherwise the LR engine refuses or flags the result.

## Known limitations to report

- **Road bias**: survey points lie on roads, mostly in vehicles; case locations are often indoors (homes). Indoor penetration is not measured by drive surveys; it comes from building-entry-loss models (ITU-R P.2109) with stated uncertainty, until indoor measurements exist.
- **Survey vs CDR**: surveys log the cell a phone uses during measurement; a CDR logs the cell at a user action. Covered by the idle/connected mixture; to be confirmed with ground-truth test calls (phone with GPS + operator CDR for the same calls), if they can be obtained.
- **GPS error**: positions with tens of metres error blur small-scale effects; accuracy is part of the measurement noise.
- **5G**: no NR serving cells with identity in the current reference data (NSA); NR parameters start from priors only.

## Open questions

- Compute location: the reference dataset is large; ingest runs where the data lives, but fitting and simulation need more CPU/RAM (and a GPU for Sionna RT) than a small server provides.
- Whether controlled test calls (GPS-logged phone + operator CDRs) can be arranged to validate the survey-vs-CDR assumption.
- Whether profiles (aggregated parameters only) may be published, or stay internal like the data.
