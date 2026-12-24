# Component: LR engine

Status: draft. Scope: **single CDR point** (time + cell ID).

## Evidence as the outcome of a user action

A CDR is the network's record of a **user action** (e.g. making a call). Given that the action took place at location x and time t, the network records exactly **one** outcome from a finite set:

```
Ω(t) = { c₁, c₂, …, c_K }  ∪  { ∅ }
        cells of the subscriber's operator      no service / no record
        active at time t, usable by the device
```

Observing cell c therefore also means observing **the absence of a CDR with any alternative cell c' ≠ c**. The likelihood is a categorical probability:

```
P(E | x) = P(outcome = c | action at x, t)      with   Σ_{ω ∈ Ω(t)} P(ω | x, t) = 1   at every x
```

Consequences:

- **Competition counts, not coverage.** A location inside c's coverage area still gives a low likelihood if a stronger competitor (another sector, another band, another site) usually wins there. A "coverage footprint" (is x inside c's area?) ignores this and overstates the evidence.
- **The competitor set must be complete.** Every cell of the operator active at t, of every band/RAT the device can use, must be in Ω(t). A missing competitor inflates P(c | x) near its site. Completeness of the cell registry at date t is therefore a precondition, and is reported.
- **The record's existence is evidence too.** P(∅ | x) is the probability that the action produced no record (no service). Locations with poor coverage of all cells get a low P(c | x), even if c is the strongest there.
- **The action itself cancels** under the assumption that the probability of the action (making a call) does not depend on which hypothesis is true. This assumption is stated in the report; if it does not hold (e.g. activity patterns tied to a place), it belongs in the hypotheses' priors, not in the radio model.

## Contract with the network-behaviour component

The `marginal` job must return a **complete categorical distribution** over Ω(t) per pixel: one probability raster per candidate cell plus one for ∅, summing to 1 (within tolerance) everywhere, and never exactly 0 (ε floor). The LR engine checks both properties and rejects inputs that violate them.

## Hypotheses

A hypothesis is a spatial distribution p(x | H) over the grid, with a time window and optional attributes:

| Kind | Definition | Notes |
|---|---|---|
| Point | Location + positional uncertainty (disc / Gaussian) | Never a single pixel: addresses and GPS fixes have uncertainty |
| Area | Polygon with a density inside | Uniform, or weighted (e.g. by building footprint from 3D BAG / address points) |
| Prior raster | Arbitrary density | For expert-defined distributions |
| Attributes | Indoor / outdoor mix, floor height | Indoor shifts the RSRP field (building entry loss); marginalised with stated weights if unknown |

Evidence and hypotheses must agree on the time t (cell plan at that date) and the subscriber's operator.

## Computation

```
P(E | H) = Σ_x  P(c | x, t, ctx) · p(x | H)          (sum over grid pixels)
LR       = P(E | H1) / P(E | H2)
```

- **Model uncertainty.** Simulator ensemble, calibrated parameters and the indoor/outdoor mix are uncertain. The engine draws S parameter sets from the statistics profile, computes the LR per draw, and reports the central value with an interval. The interval shows how much the result depends on the model. It is not a substitute for calibration.
- **Calibration.** The raw LR is mapped through a calibration function fitted in the validation lane (NFI `lir`), and bounded (ELUB / invariance bounds) so the reported LR never exceeds what the validation data can support.
- **Sensitivity.** Per case the engine can recompute with each single simulator, with and without case measurements, and with alternative indoor/outdoor weights, so the expert can show the conclusion is robust.

## LR map (investigative mode)

For one CDR, the map shows per pixel x:

```
LR_map(x) = P(c | x) / max_x' P(c | x')         (H1 = most likely location, H2 = x)
```

Values are ≤ 1 relative to the best point; usually shown as log10. Because H1 is chosen after seeing the evidence, the map is flagged **investigative** in UI and reports. It is meant for generating hypotheses (where to look), not for evaluating them. The evaluative LR is always computed for hypotheses fixed beforehand.

## Validation (with the validation lane)

Ground truth comes from held-out survey measurements: each measurement gives a true location x₀ and the cell c₀ the phone used. That gives a synthetic single-CDR case:

1. H1 = hypothesis containing x₀ (point with uncertainty, or area of a chosen size).
2. H2 = an alternative at distance d (and of matching type), with x₀ outside it.
3. LR for (H1, H2) should be > 1; for swapped roles < 1.
4. Over many such cases: Cllr, Cllr_min, ECE plot, Tippett plot, per operator × band × environment class × distance d × hypothesis size.

The calibration function and bounds are fitted on one set of areas and tested on others (spatial hold-out). Results are stored with the statistics profile.

Caveat: survey data shows the cell a handset uses during measurement, while a CDR records the cell at a user action. The state mixture (idle vs connected) in the network-behaviour model covers this; validation reports it as a known assumption until confirmed.

## Output (report data)

- LR (calibrated) and log10 LR, verbal equivalent on a stated scale.
- P(E | H1), P(E | H2), uncertainty interval, bounds applied.
- Competitor set used (cells in Ω(t)), registry completeness check, ε used.
- Hypotheses as defined (geometry, densities, attributes).
- Provenance: simulators and versions, statistics profile, network-behaviour implementation, calibration function.
- Map layers: P(c | x), LR map (investigative), hypotheses outline.

## Implementations

| # | Implementation | Notes |
|---|---|---|
| 1 | Grid integration (above) | Main; single CDR |
| 2 | Joint / sequence variants | Deferred: multiple CDRs, wiretap |

The engine is plain numerical code on rasters; it reuses `lir` for calibration, bounds and metrics.
