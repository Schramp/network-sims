# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Status

Design docs in `docs/`. First code: `contracts/` (Python package `ns_contracts`, pydantic v2, shared by all components; design `docs/contracts.md`). Services in `services/` (orchestrator, runner, geodata, prop-crc-covlib, gui-api, nb-mc = network-behaviour Monte Carlo), shared libs in `libs/` (store, linkbudget, area). Also `infra/` (OpenTofu + `worker.sh` for DigitalOcean workers) and `bench/` (simulator benchmarks).

Commands (contracts):

```sh
cd contracts
.venv/bin/python -m pytest                                  # all tests
.venv/bin/python -m pytest tests/test_grid.py -k lattice    # one test
.venv/bin/python -m ns_contracts.export                     # regenerate schemas/ after changing a model (a test fails if stale)
```

Venv setup: this machine has no ensurepip, so `python3 -m venv --without-pip .venv && pip3 --python .venv/bin/python install -e '.[test]'`.

Code is country-neutral: no built-in CRS, dataset or register names; those come from data/configuration (current data is Dutch). Contract rules: content ids hash canonical JSON with `None` fields dropped, so new optional fields must default to `None`; bump `CONTRACT_VERSION` (minor = added optional field, major = anything else).

## Goal

Interactive website that shows radio (LTE/5G coverage) simulations on a map. The real purpose is **forensic evidence evaluation**: compute a **likelihood ratio (LR)** for cell-site evidence.

- **Evidence E**: a set of CDRs (call detail records), each linking a phone's activity to the LTE/5G cell that served it.
- **Hypotheses**, two modes:
  1. **Location vs location**: H1 = phone at location/area A, H2 = phone at location/area B. Output: one LR = P(E | H1) / P(E | H2).
  2. **LR map**: H1 = location where the likelihood (prob per m²) of E is highest; H2 = a variable location swept over the map. Output: an LR value per map cell.
- The core model needed is **P(serving cell = c | phone at x)** for every cell c and map position x, derived from the radio simulation (cell site positions, antenna azimuth/tilt/height, frequency band, power, propagation/path-loss and shadow fading, cell-selection behaviour).

## Design decision: simulation first

Case work runs on **simulation plus general statistics as prior/baseline**, because measurements of the case area normally do not exist (hypothesis locations are known only afterwards). When case measurements do exist, they update that prior (Bayesian: GP conditioning or a Bayesian network), shifting simulated values towards measured ones; they never replace the simulation. Measurement data is used offline to calibrate location-independent statistics (bias/σ per environment class, shadowing correlation, cell-selection parameters, LR calibration) and to validate on spatially held-out areas. See `docs/architecture.md` (one container per component, drop-in implementations per role, shared `contracts/`). Components talk REST + JSON (OpenAPI, async jobs); deployment is docker-compose.

## Domain caveats to respect in the code

- In LR-map mode H1 is chosen *from the evidence* (the maximum-likelihood point), so every LR is ≥ 1 by construction. It is a relative-likelihood surface, not an LR between hypotheses defined before seeing the evidence. Keep the two modes distinct in UI and reporting.
- P(E | x) is a likelihood over x, not a density. "Probability per m²" only appears after normalising over the map (equivalent to a posterior under a flat prior).
- Multiple CDRs from one location are not independent: shadow fading is spatially fixed, so repeated records see the same fading realisation. Do not multiply per-record probabilities naively. Model dependence explicitly (e.g. integrate over shadowing realisations).
- If records span time, the phone may move. A hypothesis is a location over a time window.

## Repository

- Local folder name (`bayesian_radio`) differs from the GitHub repo name (`network-sims`); they are the same project.
- Remote: `git@github.com:Schramp/network-sims.git` (SSH, public). Default branch: `main`.
- Repo is public, but only code (and docs about the code) is published. Data, reports and research notes stay internal: `data/`, `reports/`, `research_notes/` and `CLAUDE.local.md` are gitignored. Never commit real CDRs, measurement data, operator cell data or rasters derived from them. Tests use synthetic data only.
- `CLAUDE.local.md` (not in git) holds internal pointers: reference dataset location and prior-art report.
- `.gitignore` currently assumes a Python toolchain (`.venv/`, `__pycache__/`, notebook checkpoints); adjust if the stack turns out different.
