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
