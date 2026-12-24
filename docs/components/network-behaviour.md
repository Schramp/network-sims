# Component: network-behaviour model

Status: draft. Licences checked 2026-12-24.

## Purpose

Turn the radio field from radio-map fusion (posterior mean RSRP + σ + spatial correlation, per cell) into **the likelihood of the observed cell(s) given the phone's location**:

- marginal: P(serving cell = c | x, context)
- joint: P(E | x) for a whole evidence set E = {c₁ … cₙ}, accounting for dependence

Where propagation answers "how strong is each cell here?", this component answers "given those strengths, which cell will the network record?".

## What decides which cell appears in a CDR

| Factor | Effect | Modelled as |
|---|---|---|
| RSRP realisation | Strongest cell usually wins, but shadowing makes it random | Correlated random field from fusion (mean, σ, correlation length) |
| Layer / RAT priority | Idle phones camp on the highest-priority band/RAT that is good enough, not on the strongest cell (TS 36.304 / 38.304 absolute-priority reselection) | Per operator × band priority and thresholds; unknown → prior, calibrated from measurements |
| Offsets and hysteresis | Qhyst, Qoffset, A3 offset, cell individual offset, time-to-trigger shift borders | Parameter distributions per operator × band × environment |
| History / movement | Hysteresis makes the serving cell depend on where the phone came from | Static mode: average over approach directions. Dynamic mode: trajectories |
| RRC state + CDR event type | Idle: camped cell at connection set-up. Connected: serving cell after handovers. Voice CDRs may carry start and end cell; data records carry location at bearer set-up or update | Context parameter per evidence item (see event table) |
| Device | Supported bands/RATs, measurement error, vendor implementation | Device offset and capability set; marginalised unless known |
| Network state | Load balancing, outages, maintenance, temporary sites | Parameter uncertainty plus an "unexplained" floor |
| 5G NSA / SA | NSA: the CDR usually shows the LTE anchor cell, not the NR cell. SA: NR cell recorded | Context: network mode per operator and date |
| Carrier aggregation | Record shows primary cell (PCell) | PCell selection only |
| Indoor / outdoor | Building entry loss (tens of dB) changes which cell wins | Hypothesis attribute or marginalised with a prior |

## CDR event semantics (context per evidence item)

| Event | Phone state that decides the cell | Cell(s) in record |
|---|---|---|
| Outgoing / incoming call (CS or VoLTE) | Idle → connection set-up; then connected | Start cell, sometimes end cell |
| SMS | Idle → short connection | Cell at set-up |
| Data session / bearer | Idle → connected; location updates during session | Cell at set-up, interim updates |
| Location / tracking-area update | Idle | Camped cell |

Exact semantics differ per operator and CDR type; the evidence-ingest component tags each item, this component maps tag → state model. Unknown semantics are a documented assumption.

## Modes and API

All modes use the same RSRP realisations (the component owns the randomness), so joint probabilities are consistent with marginals.

| Job type | Input | Output | Used by |
|---|---|---|---|
| `marginal` | fusion rasters + profile + context | P(c \| x) raster per cell | UI (coverage / best-server display), LR engine fast path |
| `joint_likelihood` | evidence set (cells, times, event types) + grid | P(E \| x) raster, computed as E over realisations of Π P(cᵢ \| x, realisation) | LR engine (stationary hypotheses) |
| `sample` | trajectory or location + time window | synthetic event sequences | LR engine (trajectory hypotheses), validation |

Probabilities are never exactly zero: output is a mixture with a small calibrated "unexplained" probability ε (registry errors, unmodelled effects). Without it a single unexpected record gives LR 0 or ∞.

## Parameters (calibrated, not configured)

Operator settings (priorities, thresholds, offsets) are not public and vary over time. They are treated as **uncertain parameters with priors**, calibrated per operator × band × environment class in the calibration lane:

- Network Survey records give serving cell **and** neighbour RSRP per measurement → fit P(serving | RSRP of all visible cells, layer) directly.
- Layer priorities: which EARFCN phones camp on when several are above threshold.
- Hysteresis: serving-cell persistence along drive tracks.
- ε floor and device offset: from residual mismatch on held-out areas.

The case lane marginalises over the remaining parameter uncertainty.

## Implementations (drop-ins)

Unlike propagation, no existing open tool computes P(serving cell | x) with 3GPP selection rules and uncertainty. The shortlist therefore mixes wrapped tools with a thin component of our own.

| # | Implementation | Source / licence | Kind | Role |
|---|---|---|---|---|
| 1 | **Geometry classifier** (NFI cellsite pattern: distance + angle-to-azimuth → calibrated probability) | Method from NFI `cellsite` (repo has no licence file → reimplement from description, or ask NFI) | Empirical, ignores propagation | Baseline to beat; needs no simulator |
| 2 | **Signal dominance** (mobloc, CBS / ESSnet) | github.com/MobilePhoneESSnetBigData/mobloc, **EUPL-1.2**, R (last push 2024) | Physics-light, own simple propagation | Independent second baseline; wrap R in container |
| 3 | **Rule-based Monte Carlo** (3GPP idle reselection + connected-mode A3 handover over correlated RSRP realisations from fusion) | Own (thin: rules + sampling); no suitable existing tool | Main implementation | Uses fusion output and calibrated parameters; supports all three job types |
| 4 | **Learned selection model** (P(serving \| RSRP vector, layer) trained on survey data) | Own, on standard ML libraries | Empirical on radio features | Replaces hand-written rules inside #3 where data supports it |
| 5 | **ns-3 LENA / 5G-LENA** | nsnam.org, **GPL-2.0**, C++ | Full protocol system-level simulator | Dynamic reference: check #3 against real RRC/handover behaviour on small scenarios; too slow for whole-city grids. Handover support in 5G-LENA: to verify |
| 6 | Simu5G (OMNeT++) | github.com/Unipisa/Simu5G, **LGPL**, but requires OMNeT++ (**Academic Public License**, commercial use needs OMNEST) | Full system-level simulator | Considered; licence caution. Only if #5 proves insufficient |

Not considered: srsRAN (AGPL-3.0) and OpenAirInterface: real-time protocol stacks, not coverage tools. Vienna simulators: academic-only licence.

## Validation

In the validation lane, per operator × band × environment, on held-out areas:

- Serving-cell accuracy and calibration (reliability diagram) of P(c | x) against survey serving flags.
- Rank of the true serving cell; frequency of "unexplained" records (checks ε).
- Downstream: Cllr of the LR engine with each implementation (#1 and #2 as baselines).

## Open questions

- Which CDR types and fields Dutch operators deliver in casework (start/end cell, ULI updates, timing advance) → defines the context table.
- Whether Network Survey `PhoneState` messages reveal RRC state (idle vs connected), needed to separate the two selection regimes in calibration.
- 5G: no NR records in the sample of the reference dataset; NSA anchor behaviour must be calibrated from LTE records plus operator network-mode history.
