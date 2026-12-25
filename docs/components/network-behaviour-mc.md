# Network-behaviour Monte Carlo: design

Status: v0 implemented (2026-12-25): `services/nb-mc`, contracts in `ns_contracts.priors` /
`ns_contracts.behaviour`, shared area sampling in `libs/area`, literature priors in
`services/nb-mc/src/nb_mc/profiles/`. See §9 for the simplifications of v0. Implements implementation #3 of `network-behaviour.md` (own
rule-based Monte Carlo). Every unknown is a prior; the same machinery produces maps,
likelihoods for the LR engine and the sensitivity analysis.

Read first: `network-behaviour.md` (rules, regimes, usage profiles, record timing, history and
dynamics classes) and `lr-engine.md` (hypotheses, dynamics classes, trajectories).

## 1. Scope and stages

| Stage | Content | Needs |
|---|---|---|
| **v0** | Static dynamics class; single record; regimes idle-origin / connected / last-known (static: last-known = idle-origin); literature priors; P(c \| x) maps and P(E \| H) for point / area hypotheses | RSRP sources of an area (existing), priors schema, this service |
| v1 | Several records under one static hypothesis (shared shadowing realisation); semi-static class (approach paths, dwell, local movement); spatially correlated fields | Correlated field generator, road network as configuration data |
| v2 | Moving class along trajectories; last-known lag along x(t); vehicle loss | Trajectory contract, corridor fields |
| v3 | Calibrated priors from survey data and the two-phone experiment; wiretap sequences | Calibration lane |

Until v3 every output carries `calibration: "literature-priors"` and the UI / reports show it
as **uncalibrated, not for casework**.

## 2. Contracts (new, in `ns_contracts`)

### 2.1 Prior

One distribution type for every uncertain quantity (cell parameters keep `Estimate`, which
converts to a `Prior`):

    Prior = Fixed(value)
          | Normal(mean, sd, lo?, hi?)          # truncated when bounds are given
          | LogNormal(median, sigma_log)
          | Uniform(lo, hi)
          | Triangular(lo, mode, hi)
          | Categorical(values[], weights[])    # also for orderings (band priorities)

Every prior carries `source` (literature / measured / expert / case) and an optional
`reference` (citation or calibration run id), so the report can list where each number came
from.

### 2.2 StatisticsProfile (content-addressed)

The full set of location-independent parameters, per operator × band × environment class
where relevant. Id = hash of content; jobs and reports cite the id.

| Group | Parameters |
|---|---|
| `shadowing` | σ per band × environment; spatial decorrelation distance; cross-correlation between cells of one site; temporal fluctuation σ_F at a fixed position |
| `model` | Bias per propagation implementation (+ model option) × environment; ensemble weights over implementations |
| `idle` | Per operator × band (EARFCN group): priority, threshX_high, threshX_low, threshServing_low, Qrxlevmin, Qhyst, Qoffset, s_intrasearch, s_nonintrasearch, Treselection |
| `connected` | A3 offset, hysteresis, time-to-trigger, A4/A5 thresholds, preferred connected layer, inactivity timer T_i |
| `device` | Device offset (dB); supported bands |
| `building` | P.2109 building-type weights (traditional / thermally efficient), probability level; vehicle penetration loss (car, train) |
| `floor` | ε (unexplained) |
| `meta` | Operators, bands, environment classes, validity dates, calibration status and provenance |

### 2.3 UsageProfile

Traffic model priors (burst rate λ, burst duration D, keep-alive interval K, Doze factor),
record-type mix when the type is unknown, τ per record type (time between connection set-up
and the recorded moment), "already connected" probability. Named presets (data-heavy,
chat-only, idle-only) plus custom; case-specific values are case data.

### 2.4 Hypothesis, Trajectory, Evidence

    Hypothesis   = spatial: Point(lon, lat, sigma_m) | Area(polygon, density) | DensityRaster(ref)
                   time_window
                   dynamics: Static(sigma_F?) | SemiStatic(T: Prior, r: Prior, approach)
                           | Moving(trajectory)
                   attributes: indoor mix, vehicle, usage profile ref
    Trajectory   = variants[{weight, points[{t, lon, lat}], lateral_sigma_m}], time_offset: Prior
    Evidence     = records[{t, cell id, record_type?}], operator

Positions WGS84 as everywhere; conversion to the area's analysis CRS inside the service.

### 2.5 Job types

| Job type | Inputs | Output |
|---|---|---|
| `network-behaviour.map.v1` | area id, profile id, usage profile, attributes, sample counts, seed | **Categorical raster**: per pixel the top-K cells (index int16, probability float16) + remainder mass, K bands each (COG), and the cell index table; optional per-pixel entropy / max-probability band |
| `network-behaviour.likelihood.v1` | area id, profile id, evidence, hypotheses[], sample counts, seed | Per hypothesis and per outer draw: P(E \| H, θ_s); plus the drawn θ_s (for the LR interval and sensitivity analysis) |

The map job feeds the UI (P(serving) layer) and the investigative LR map; the likelihood job
feeds the evaluative LR. Both run on the existing queue / runner as a new adapter.

## 3. Algorithm

### 3.1 Two-level sampling

- **Outer draws θ_s** (s = 1..S): one draw of every uncertain parameter (profile groups, cell
  parameters from their `Estimate`s, usage profile, dynamics parameters, model choice from
  the ensemble weights). These are the draws the sensitivity analysis is about.
- **Inner draws** (n = 1..N per θ_s): shadowing and temporal fluctuation realisations, and
  the regime draw. Averaged inside, not stored.

P(E | H, θ_s) per outer draw → distribution of the LR over θ → central value + interval, and
the (θ_s, output) pairs for sensitivity analysis.

### 3.2 RSRP at a position (per outer draw)

    RSRP_c(x) = mean_c(x; θ) + bias_model,env(θ) + S_c(x) + F_c(t) − L_indoor/vehicle(f_c, θ) + device(θ)

- `mean_c(x; θ)`: path loss from the area's source rasters (sampled as in gui-api) + link
  budget with the cell's drawn azimuth / tilt / power (height changes would need new
  propagation: v0 keeps height at its central value and widens σ instead; noted in the report).
- **Model choice**: per outer draw one propagation implementation (Longley-Rice, P.1812, …)
  drawn by ensemble weight, so model disagreement becomes part of the interval.
- `S_c`: shadowing. v0 (single record, static): per-pixel Gaussian draws with cross-cell
  correlation `S_c = σ (√ρ Z_site + √(1−ρ) Z_c)`. v1+: spatially correlated fields
  (circulant-embedding / FFT on the local grid, exponential correlation).
- **Candidate pruning**: per pixel only cells within Δ dB (e.g. 30) of the best mean, plus the
  best cell of every priority layer; bounds the work per pixel (typically ≤ 15 cells).

### 3.3 Camped cell, static class (v0)

Markov chain over the camped cell at a fixed x, driven by F (temporal fluctuation):

1. Layer choice by absolute priority: highest-priority layer with a cell above threshX_high
   (S-criterion with Qrxlevmin), else stay / fall back per threshServing_low / threshX_low.
2. Within the layer: neighbour replaces serving when better by Qhyst (+ Qoffset) for
   Treselection; neighbours measured only when serving < s_intrasearch (intra) /
   s_nonintrasearch (inter-frequency equal / lower priority); higher-priority layers measured
   periodically regardless.
3. Run M steps from a random start, discard burn-in, time-average → stationary distribution
   π_idle(c | x, θ, S).

Connected regime: same chain with A3 / A4 / A5 rules and the connected-mode preferred layer,
started from the idle-camped cell; record time τ after set-up gives the transition kernel h(τ)
(`network-behaviour.md`). Regime mixture by usage profile and record type; finally
`P = (1 − ε) · P_rules + ε · uniform over operator cells`.

Vectorised over pixels × candidate cells × steps (numpy); later GPU (CuPy / JAX) if needed.

### 3.4 Later classes

- **Semi-static (v1)**: approach paths sampled from the road network into the area (or
  isotropic), chain run along each path over a correlated field, then dwell T with local
  movement within r; record time distribution within the dwell.
- **Moving (v2)**: one trajectory variant + time offset per outer draw; chain along x(t) over
  a corridor field; all records of the evidence read from the same run (joint); last-known
  records read the cell at t − A.

### 3.5 Likelihood of evidence under a hypothesis

    P(E | H, θ_s) = Σ_x p(x | H) · (1/N) Σ_n Π_i P(c_i | x, θ_s, realisation n, record i)

Static class, one record: the product has one factor. Several records under a static
hypothesis: one shared shadowing realisation per inner draw, independent temporal fluctuation
and regime per record (v1). Only pixels with p(x | H) > 0 are evaluated: hypotheses are small,
so the likelihood job is much cheaper than a map.

## 4. Reproducibility and sensitivity analysis

- **Seeds**: seed(s, n, purpose) = hash(job id, s, n, purpose); identical inputs give
  identical outputs, recorded in provenance.
- **Common random numbers**: H1 and H2 use the same θ_s and the same inner random streams, so
  their difference is not sampling noise. Sensitivity variants (one parameter changed) reuse
  the same streams.
- **Stored per outer draw**: θ_s and P(E | H, θ_s) per hypothesis. Enables, later and without
  recomputation: LR interval, one-at-a-time sweeps, variance-based (Sobol) indices via a
  Saltelli design, and "which parameter drives this LR" in the report.
- **Convergence**: report Monte Carlo standard error of log10 LR; increase N / S until below a
  set tolerance.

## 5. Cost (order of magnitude, Ypenburg)

| Job | Size | Rough cost |
|---|---|---|
| Map, 50 m, S = 20, N = 10, ≤ 15 candidates, M = 50 steps | ~150 k pixels | ~2·10¹⁰ elementary operations: minutes on the 8-vCPU worker |
| Likelihood, hypothesis of ~1 000 pixels, S = 200, N = 50 | 1 000 pixels | ~10¹⁰: about a minute |

Maps are for display and the investigative LR map; evaluative LRs use the likelihood job on
the hypotheses' pixels only.

## 6. Service and code layout

- `libs/area` (new, shared by gui-api and this service): area manifest, per-source path loss
  cache, sampling of sources at points, link budget per cell. Moved out of gui-api.
- `services/nb-mc`: FastAPI adapter (job types above), numpy implementation of §3, runs under
  the existing runner; artefacts (categorical COGs, likelihood tables) to the results store.
- `ns_contracts`: `priors.py` (Prior), `profiles.py` (StatisticsProfile, UsageProfile),
  `hypotheses.py` (Hypothesis, Trajectory, Evidence), `behaviour.py` (job inputs / outputs).
- Literature prior set for NL-type LTE as configuration data (`profiles/literature-lte.yaml`),
  each value with its source.

## 7. Tests

- **Rule tests** on toy cases with known answers: two cells, equal priority, no fading →
  hysteresis band behaviour; two layers with priorities → layer choice; ε floor.
- **Statistical tests**: with only shadowing and a "strongest wins" rule, P(c | x) must match
  the analytic Gaussian order probabilities.
- **Synthetic truth**: draw parameters, generate synthetic records from the model, check that
  the likelihood ranks the true hypothesis first and that LRs are calibrated (Cllr) on these
  synthetic cases.
- **Reproducibility**: same seed → identical output; CRN → H1/H2 difference stable.

## 8. Open points

- Literature values for the priors (σ, correlation, idle / connected parameter ranges,
  vehicle loss) with references: to collect for `literature-lte.yaml`.
- Height uncertainty without re-propagation: widen σ (v0) vs a small set of height variants
  per source (more jobs, exact).
- Output of the map job: K (8?) and whether to store per-draw maps for the investigative LR map
  interval.

## 9. v0 as implemented: simplifications

- Higher-priority layers are measured with probability step / 60 s per idle step (36.304
  minimum search rate), all other measurements every step.
- Connected mode: A3 within the serving layer and A4-type steering to one preferred layer;
  no A2/A5, no carrier-aggregation PCell logic, no radio-link failure.
- Fresh cell selections ("reset" events, rate prior) stand for connection releases with
  redirection and loss of service; they make the long-dwell chain forget its start.
- Idle-origin records: the idle distribution plus the mean change over snapshots after τ
  (control variate); τ longer than the long-connection chain uses the connected distribution.
- Data records under a static hypothesis: last-known cell = idle-origin with τ = burst
  duration + inactivity timer (the end of the last connection).
- Several records under one static hypothesis share the inner draw (shadowing); temporal
  fluctuation and regime are independent per record (records far apart in time). Records
  seconds apart would be correlated through the chain state: not modelled yet.
- Shadowing per pixel without spatial correlation (enough for static hypotheses).
- Height uncertainty is not propagated (heights at their central value).
- Cells outside every configured layer (e.g. supplemental-downlink bands) cannot be camped on.
- Inner random streams are seeded per (seed, draw, chunk); the chunk size is fixed per
  implementation version, so identical inputs give identical outputs.
