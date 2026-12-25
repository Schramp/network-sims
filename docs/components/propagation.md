# Component: propagation model

Status: draft. Licences checked against the repositories' licence files on 2026-12-24.

## Rule

We do **not** build a propagation simulator. We integrate existing ones, each in its own container behind the same API (an *adapter*), so they are drop-in replacements and can also run side by side. Several outputs can be combined in a Bayesian ensemble (see below).

## Shortlist

| # | Simulator | Licence (verified) | Lang / interface | Models | Terrain / clutter / buildings | Spatially correlated shadowing | Notes for us |
|---|---|---|---|---|---|---|---|
| 1 | **crc-covlib** (Communications Research Centre Canada) — github.com/ic-crc/crc-covlib | **MIT** (CRC code) + NTIA public-domain parts. **Caveat:** ITU digital-map data files needed by P.1812 / P.452 are "for personal use only", not redistributable; must be downloaded at install time and their use in case work cleared | C++ core, Python wrapper; per-site `Simulation`, multi-threaded | Longley-Rice (ITM), ITU-R P.1812, P.452, Extended-Hata, CRC-MLPL and Path Obscura (ML), P.2108 clutter, P.2109 building entry | DEM + DSM GeoTIFF (WGS84 worldwide), ESA WorldCover; antenna patterns | No (location/time variability only) | Strongest general-purpose engine. ITM / eHata / ML paths avoid the ITU-data caveat |
| 2 | **Sionna** + **Sionna RT** (NVIDIA) — github.com/NVlabs/sionna, sionna-rt | **Apache-2.0** | Python; GPU (CUDA) or CPU (LLVM) via Mitsuba / Dr.Jit. CPU first (cost); speed to benchmark | RT: ray tracing (reflection, diffraction, scattering), radio maps; PHY: 3GPP TR 38.901 stochastic path loss incl. shadow fading | Needs 3D scene (build from 3D BAG + AHN) | Stochastic 38.901 part: to verify | Only tool with built-in multi-transmitter best-server map (`tx_association`). Heavy, highest detail in urban areas |
| 3 | **Quadriga-Lib** (successor of Fraunhofer HHI QuaDRiGa) — github.com/stjaeckel/quadriga-lib | **Apache-2.0** | C++17 + OpenMP, Python / MATLAB / Octave; no GPU | 3GPP TR 38.901 Rel-19 stochastic (calibrated against 3GPP), 3GPP antenna panels | Site-specific: OBJ scenes, ray–mesh intersection, diffraction gain; exports to Sionna RT | QuaDRiGa concept is spatially consistent large-scale parameters: to verify in the lib | Young as a repo (few stars) but active (Dec 2026). The original MATLAB QuaDRiGa is **excluded**: non-commercial-only licence |
| 4 | **SPLAT!** (active fork hoche/splat) — github.com/hoche/splat | **GPL-2.0** | C/C++ CLI | ITM / Longley-Rice, ITWOM | SRTM, LiDAR (fork) | No | Classic, widely known reference. GPL fine behind container boundary |
| 5 | **Signal-Server** (active fork W3AXL; we build from github.com/Schramp/Signal-Server until our fixes are upstream) — github.com/W3AXL/Signal-Server | **GPL-2.0** | C++ CLI | ITM, ITWOM, Hata, COST-231, ECC33, SUI, Ericsson, free space (to verify list in fork) | SRTM, LiDAR; .az/.el antenna patterns | No | Many empirical models in one container; cheap ensemble members. Cloud-RF original repo deleted 2023 |
| 6 | **ns-3 + 5G-LENA** — nsnam.org, cttc-lena.gitlab.io | **GPL-2.0** | C++ (Python bindings) | 3GPP TR 38.901 propagation + shadowing, LTE (LENA) and NR stacks | Buildings module (simple boxes); no DEM | 3GPP shadowing with decorrelation distance: to verify | Radio-environment-map helper. System-level, slow for large grids. Also a candidate for the **network-behaviour** role (selection / handover) |

### Considered, not shortlisted

| Tool | Reason |
|---|---|
| QuaDRiGa (MATLAB, Fraunhofer HHI) | Non-commercial licence (scientific / education / standardisation only); casework use unclear. Use Quadriga-Lib instead |
| Vienna LTE / 5G simulators (TU Wien) | Academic-use-only licence, MATLAB |
| NTIA ITM / P.2108 (direct) | Public domain; already included inside crc-covlib |
| pycraf | GPL-3 + ITU terms; P.452 overlaps crc-covlib |
| RaPlaT (GRASS GIS) | Low maintenance (2024) |
| PyLayers | Indoor focus, inactive since 2022 |
| py3gppchannels | Author states unfinished / unvalidated |
| RadioUNet / PMNet (MIT) | Trained on synthetic dense-urban ray tracing; research only, maybe later as fast surrogate |
| bekynd/rf-link-engine (Apache-2.0, WASM ITM) | Very new, single author; possible browser preview later |
| Radio Mobile | Closed freeware, Windows |
| Commercial: Forsk Atoll, Altair WinProp, Infovista Planet, Cloud-RF SOOTHSAYER (on-prem) | Not open; possible later as an *external adapter*, as are operator-supplied best-server predictions |

### Open checks

- Spatially correlated shadowing in Sionna 38.901, Quadriga-Lib and ns-3: confirm, since that is what we need for dependence between records.
- Whether ITU data-file terms permit forensic casework use (affects P.1812 / P.452 in crc-covlib only).
- Exact model list and antenna-pattern handling in the W3AXL Signal-Server fork.
- Signal-Server source (decision 2026-12-24): build from the Schramp fork (W3AXL + ITM/ITWOM Release-build fix, W3AXL#5); move back to W3AXL when it merges our fixes. diegotibi fork (the Schramp fork's GitHub parent) is a dormant personal fork: do not track it. Watch W3AXL#4 (heap-use-after-free in threaded area sweeps).

## Adapter contract

Every simulator container implements the common component endpoints (`/info`, `/jobs`, `/jobs/{id}`, `/health`) and one job type:

**Request**: `Cell[]` (one or more sectors), either a `GridSpec` (grid mode, case lane) or a list of points (points mode, calibration at measurement positions), receiver height, geodata references, model options (implementation-specific, passed through and recorded in provenance).

**Response** per cell: Float32 COG raster + metadata:

- `quantity`: `path_loss_db` (isotropic, antenna not applied) **or** `rx_power_dbm` (antenna + power applied, e.g. ray tracers that need the pattern internally).
- optional `sigma_db` raster when the tool gives model uncertainty or stochastic spread.
- `capabilities` in `/info`: terrain, clutter, buildings/3D, multipath, stochastic shadowing, technologies, frequency range, GPU needed.

**Link budget (shared, not per simulator)**: where an adapter returns `path_loss_db`, one common step applies antenna pattern, tilt, transmit power per reference signal and receiver gain to get RSRP. This keeps differences between simulators limited to propagation and makes their outputs comparable.

## Antenna pattern with multipath simulators (ray tracing)

Now (P.1812, Longley-Rice): one isotropic path loss per pixel; the link budget reads the pattern
in the geometric direction antenna → pixel: `RSRP = P + G(φ_geo, θ_geo) − PL_iso`. That separates
propagation (once per radio source) from antenna parameters (cheap, so tilt and beamwidths can be
Monte Carlo draws; see [antenna-priors.md](antenna-priors.md)).

A ray tracer gives several paths per pixel (direct, reflected, diffracted, scattered), each with
its own departure direction (φ_p, θ_p) and power a_p. The pattern then applies per path:

```
RSRP = P + 10·log10( Σ_p a_p · G(φ_p, θ_p) )        incoherent sum (RSRP averages fast fading)
```

G no longer factors out of the sum: energy leaving the antenna near the horizon and diffracting
over roofs gets a different gain than the geometric direction. Three ways to compute it:

1. **Pattern inside the ray tracer** (later research). One run per cell and per antenna setting
   (tilt, beamwidths); exact for the simulator, but Monte Carlo over antenna parameters needs a
   run per draw.
   - **1b. Interpolated method 1** (intermediate speed-up). Run method 1 on a coarse grid of
     antenna settings (e.g. tilt in 3–4° steps, two or three vertical beamwidths) and interpolate
     RSRP (in dB) per pixel between them for each draw. Cost: a few runs per cell instead of one
     per draw; interpolation error to check against method 1.
2. **Isotropic ray tracing with stored departure angles** (chosen). The ray tracer runs once per
   radio source with an isotropic antenna and stores per pixel the paths' departure angles and
   powers; the shared link budget applies the pattern per path. Keeps the propagation / antenna
   separation, so antenna parameters stay cheap Monte Carlo draws. The present geometric method is
   the special case of one path in the direct direction. Storage options:
   - top-K paths per pixel (K ≈ 4–8; azimuth, elevation, power; float16), or
   - angular power spectrum per pixel (power in departure-angle bins, e.g. 2° elevation × 10°
     azimuth; bins narrower than the beam lose little), or
   - hybrid: ray tracing near the mast (≲ 1–2 km, where pattern and buildings matter most),
     geometric method beyond.
   Size check (Ypenburg at 25 m: 580k pixels × 1,092 sources, K = 6): ~50 GB uncompressed, so
   range limits, compression or coarser pixels away from the mast are needed.

Contract consequence of method 2: a new propagation quantity next to `path_loss_db`, e.g.
`departure_paths` (per pixel top-K or angle bins), and a second link-budget path that sums per
path in linear power. Method 1 / 1b use `rx_power_dbm` per cell and antenna setting.

How much these methods differ (and how much the geometric method misses behind and below the
beam) is a research question in itself; compare them on the same scene before choosing per
environment. The residual shadowing σ and its spatial correlation also change with building
geometry, so each propagation model gets its own statistics profile entry.

## Combining several simulators (Bayesian ensemble)

Each simulator k gives a predicted RSRP field s_k(x) per cell. Treat each as a noisy observation of the true mean field r(x):

```
s_k(x) = r(x) + b_k(e) + ε_k(x),     ε ~ N(0, Σ(e))
```

- b_k(e): bias of simulator k in environment class e (urban, suburban, rural, …).
- Σ(e): error covariance **between** simulators. Their errors are correlated (they share terrain data and physics), so naive averaging overstates confidence. Σ is estimated from measurement residuals in the calibration lane and stored in the statistics profile.
- Combination: best linear unbiased estimate (generalised least squares) of r(x) from the bias-corrected s_k, with posterior variance. Equivalent to a linear-Gaussian Bayesian network with r as latent node.
- Case measurements, when present, enter the same network as further observations of r(x) (plus device offset and noise). Ensemble and measurement update are therefore **one** operation, done by the radio-map fusion component.
- Alternatives (also drop-ins of that component): Bayesian model averaging with per-environment weights; stacking (learned weights per class); full hierarchical model (PyMC).
- Validation compares single simulators, ensembles and ensemble + measurements on held-out areas (RSRP error, serving-cell accuracy, Cllr).
