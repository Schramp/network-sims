"""Composite logic and the data-image encoding (synthetic arrays only)."""

import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from area_rsrp import NO_CELL, NODATA, Composite  # noqa: E402

from ns_contracts import GridSpec  # noqa: E402

GRID = GridSpec(crs="EPSG:28992", pixel_size_m=25, x_min=80_000, y_max=452_000, width=6, height=4)


def test_strongest_and_margin():
    comp = Composite(GRID)
    a = np.full((4, 4), -90.0, dtype=np.float32)
    a[0, 0] = NODATA
    b = np.full((4, 4), -95.0, dtype=np.float32)
    b[:, 3] = -80.0
    comp.add(a, 0, 0, 0)  # cols 0..3
    comp.add(b, 1, 0, 2)  # cols 2..5
    idx, best, margin = comp.bands()
    assert idx[1, 0] == 0 and best[1, 0] == -90 and margin[1, 0] == 99  # single cell: margin flag
    assert idx[0, 0] == NO_CELL and best[0, 0] == NODATA  # nodata stays uncovered
    assert idx[1, 2] == 0 and margin[1, 2] == 5           # overlap: -90 beats -95
    assert idx[1, 5] == 1 and best[1, 5] == -80           # b's strong column (col 2+3)
    assert idx[1, 4] == 1 and best[1, 4] == -95           # only b
    # second strongest is tracked when a later cell wins
    c = np.full((4, 4), -70.0, dtype=np.float32)
    comp.add(c, 2, 0, 0)
    idx, best, margin = comp.bands()
    assert idx[1, 2] == 2 and margin[1, 2] == 20  # -70 vs -90


def test_data_image_roundtrip():
    code, m, rsrp = 2856, 7, -97
    r, g, b = (m << 4) | (code >> 8), code & 255, rsrp + 200
    assert ((r & 15) << 8 | g, r >> 4, b - 200) == (code, m, rsrp)
