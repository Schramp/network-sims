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
| RRC state | Idle: camped cell (reselection rules). Connected: serving cell after handovers. CDRs do not say which state applied | Mixture over states with calibrated weights (CDR); wiretap sequences contain both kinds of transition |
| Device | Supported bands/RATs, measurement error, vendor implementation | Device offset and capability set; marginalised unless known |
| Network state | Load balancing, outages, maintenance, temporary sites | Parameter uncertainty plus an "unexplained" floor |
| 5G NSA / SA | NSA: the CDR usually shows the LTE anchor cell, not the NR cell. SA: NR cell recorded | Context: network mode per operator and date |
| Carrier aggregation | Record shows primary cell (PCell) | PCell selection only |
| Indoor / outdoor | Building entry loss (tens of dB) changes which cell wins | Hypothesis attribute or marginalised with a prior |

## Evidence sources

| Source | Content | Consequence for the model |
|---|---|---|
| **CDR** (historical, from operator) | Time + cell ID only. No event type, no timing advance | Phone state (idle vs connected) at each record is unknown → marginalise over a calibrated state mixture. Records are sparse snapshots |
| **Lawful interception (wiretap) location info** | Time + cell ID for **every location update / cell change** while the tap is active | Dense sequence: cell changes (handovers / reselections) and dwell times are informative. Needs a sequence model, not independent snapshots |

Timing advance is in general **not available** in casework and is not used by the case lane.

## Modes and API

**Current scope: single CDR points**, i.e. the `marginal` job: P(c | x, context) for one record. The other job types are designed here but deferred.

All modes use the same RSRP realisations (the component owns the randomness), so joint probabilities are consistent with marginals.

| Job type | Input | Output | Used by |
|---|---|---|---|
| `marginal` | fusion rasters + profile + context | P(c \| x) raster per cell | UI (coverage / best-server display), LR engine fast path |
| `joint_likelihood` *(deferred)* | evidence set (cells, times, event types) + grid | P(E \| x) raster, computed as E over realisations of Π P(cᵢ \| x, realisation) | LR engine (stationary hypotheses) |
| `sequence_likelihood` *(deferred: wiretap)* | time-ordered cell sequence (wiretap) + motion model + hypothesis constraints | P(sequence \| hypothesis), computed with a hidden Markov model: hidden state = (grid location, serving cell) so hysteresis is kept; transition = motion model (speed prior, road network optional) + reselection / handover rules; emission = observed cell | LR engine (wiretap, moving phone) |
| `sample` | trajectory or location + time window | synthetic event sequences (CDR-like or wiretap-like) | validation, LR engine fallback |

The `marginal` output is a **complete categorical distribution** per pixel over all operator cells active at t that the device can use, summing to 1 (a CDR exists, so coverage is given). This is what lets the LR engine treat a CDR as "cell c and none of the alternatives" (see `lr-engine.md`).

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

- Whether Network Survey `PhoneState` messages reveal RRC state (idle vs connected), needed to calibrate the two selection regimes and the state mixture for CDRs.
- Which motion model to use in `sequence_likelihood` (free movement with speed prior vs road / rail network) and how that choice is reported.
- Wiretap location updates in practice: which events produce one (every reselection, only tracking-area updates, handovers in connected mode?) → defines the emission model. Validate with survey tracks converted to wiretap-like sequences.
- 5G: no NR records in the sample of the reference dataset; NSA anchor behaviour must be calibrated from LTE records plus operator network-mode history.
