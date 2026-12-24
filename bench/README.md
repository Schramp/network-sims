# Benchmarks

## crc-covlib on `s-8vcpu-16gb` (2026-12-24)

Setup: `setup_worker.sh` (build crc-covlib from source, Copernicus GLO-30 tile N52 E005), `crc_covlib_bench.py`.
One synthetic site near Utrecht, 30 m, 1800 MHz; grid 10 × 10 km at 25 m (400 × 400 = 160k points); path loss output.
ITU digital maps not installed (crc-covlib used default values; not needed for ITM / Extended-Hata).

| Model | 1 cell, 1 process | 8 cells, 8 processes (wall) | Throughput |
|---|---|---|---|
| Free space | 14.1 s | 18.8 s | ~1,500 grids/h |
| Extended-Hata | 15.6 s | 22.1 s | ~1,300 grids/h |
| Longley-Rice (ITM) | 16.2 s | 19.6 s | ~1,450 grids/h |

Observations:

- Free space costs almost as much as ITM: time is dominated by terrain-profile extraction at 25 m, not by the model.
- Scales well over 8 vCPUs (8 grids in ~1.3 × the time of one).
- Path loss is isotropic, so one grid is needed per **site × band × antenna height**, not per cell; sectors share it (antenna pattern applied in the link budget).
- Rough cost: a case area with a few hundred site-band combinations takes minutes; a national run of ~25–30k site-band combinations per operator ≈ 20 h ≈ $3 on one worker (larger rural grids cost more).

Worker cost of the whole benchmark: a few cents.

## crc-covlib with AHN 5 m, Ypenburg (2026-12-24)

Terrain: AHN DTM (PDOK WCS, 0.5 m resampled server-side to 5 m), gaps filled, reprojected to UTM 31N (`fetch_ahn.sh`), 15 × 15 km around Ypenburg. Site: Ypenburg, 30 m, 1800 MHz. Longley-Rice unless stated.

| Test | Terrain access | Terrain sampling | Grid | Time (1 grid) | Throughput (8 vCPU) |
|---|---|---|---|---|---|
| A | GeoTIFF directory | 5 m | 25 m (400²) | 303 s (free space 284 s) | ~85 grids/h |
| D | GeoTIFF directory | 10 m | 25 m | 143 s | — |
| C | **in memory** (`AddCustomTerrainElevData`) | 5 m | 25 m | **19 s** (+3 s load) | — |
| E | in memory | 10 m | 25 m | 12 s | — |
| F | in memory | 5 m | 25 m, 8 parallel | 28 s wall | **~1,000 grids/h** |
| G | in memory | 5 m | 10 m (1000²) | 123 s | ~180 grids/h (est.) |
| H | in memory | 5 m | 5 m (2000²) | 492 s | ~45 grids/h (est.) |

Findings:

- crc-covlib's GeoTIFF reader is the bottleneck on large high-resolution files (~16× slower than in-memory). **Always pass terrain in memory** (own loader in `crc_covlib_bench.py`; the `crc_covlib.helper.topography` loader cannot be used without the ITU data files because it imports ITU-dependent modules).
- Results agree between access modes (sample point 126.4–126.6 dB).
- With in-memory 5 m AHN, a 25 m output grid costs about what the 30 m Copernicus run did (~1,000 vs ~1,400 grids/h). Time scales with the number of output points: 10 m grid ≈ 6×, 5 m grid ≈ 25× the 25 m grid.
- Suggested default: 5 m AHN terrain, 25 m output grid for area work; 10 m grid where detail matters (urban case areas).

## Signal-Server (W3AXL fork) with AHN 5 m, Ypenburg (2026-12-24)

`signalserver_bench.sh`: build fork (GPL-2.0), convert AHN 5 m to WGS84 ESRI ASCII grid (square cells 0.000045° ≈ 5 m N–S / 3.1 m E–W; 5108 × 3149), run in LIDAR mode (binary must be named `signalserverLIDAR`). Site Ypenburg, 30 m, 1800 MHz, radius 5 km, multi-threaded, native resolution (output 3244 × 1997 px).

| Model (`-pm`) | Result | Time |
|---|---|---|
| 7 Free space | OK | 2.9 s |
| 6 COST-Hata | OK | 3.4 s |
| 9 Ericsson | OK | 4.0 s |
| 1 ITM (Longley-Rice) | segfault → **OK after fix** | 22.0 s |
| 8 ITWOM | segfault → **OK after fix** | 39.5 s |
| 1 ITM, `-resample 5` (~16–25 m) | OK after fix | 0.9 s (648 × 398) |

Findings:

- ITM / ITWOM crashed in every Release build, not because of the terrain: `d1thx()` / `d1thx2()` in `src/models/itwom3.0.cc` allocated their buffer inside `assert()`, which `NDEBUG` compiles out (uninitialised pointer). A Debug build worked. Fix (2 lines) proposed upstream as W3AXL/Signal-Server#5; in the Schramp fork as #8 (after upstream sync #7).
- Non-ITM models are very fast (~3 s for a 5 km radius at ~3–5 m pixels) because Signal-Server computes along radials (SPLAT! style) instead of one terrain profile per output pixel like crc-covlib. Faster, but not the same sampling; to compare on accuracy in the validation lane.
- Output is colour images only (PPM/PNG/KML); an adapter needs a patch to write numeric path loss / RSRP.
