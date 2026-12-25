"""Synthetic two-site area (free-space path loss); no real operator data."""

import json
import math
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pytest
import rasterio
from rasterio.transform import from_origin

from ns_contracts import Cell, CellId, Estimate
from ns_contracts.behaviour import StatisticsProfile, UsageProfile

CRS = "EPSG:28992"
SITES = {"a": (84_000.0, 450_000.0), "b": (86_000.0, 450_000.0)}
R, P = 3_000.0, 25.0
T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
PROFILES = Path(__file__).resolve().parents[1] / "src" / "nb_mc" / "profiles"


def cell(eci, az, arfcn=1500, mnc="01"):
    return Cell(id=CellId(mcc="001", mnc=mnc, technology="lte", eci=eci), site_id="x", arfcn=arfcn,
                frequency_mhz=1835, height_agl_m=Estimate(value=30, source="prior"),
                azimuth_deg=Estimate(value=az, dist="normal", spread=5, source="operator"),
                tilt_deg=Estimate(value=4, source="prior"),
                rs_power_dbm=Estimate(value=18, source="prior"), valid_from=T0).model_dump(mode="json")


def write_pl(path, x, y):
    x0, y1 = math.floor((x - R) / P) * P, math.ceil((y + R) / P) * P
    n = int(2 * R / P) + 1
    xs = x0 + (np.arange(n) + 0.5) * P
    ys = y1 - (np.arange(n) + 0.5) * P
    d = np.hypot(*np.meshgrid(xs - x, ys - y)) / 1000
    pl = (32.45 + 20 * np.log10(np.maximum(d, 0.01)) + 20 * np.log10(1835)).astype(np.float32)
    pl[d * 1000 > R] = -9999
    with rasterio.open(path, "w", driver="GTiff", width=n, height=n, count=1, dtype="float32", crs=CRS,
                       transform=from_origin(x0, y1, P, P), nodata=-9999) as ds:
        ds.write(pl, 1)


@pytest.fixture
def area(tmp_path):
    """(status, manifest) of a finished area: site a with cells 1 (east) and 2 (west), site b with 3 (west)."""
    manifest = []
    for name, (x, y) in SITES.items():
        path = tmp_path / f"{name}.tif"
        write_pl(path, x, y)
        cells = [cell(1, 90), cell(2, 270)] if name == "a" else [cell(3, 270), cell(4, 90, mnc="02")]
        manifest.append({"job_id": f"sha256:{name * 64}", "status": "done",
                         "source": {"site_id": name, "x": x, "y": y, "height_agl_m": 30, "frequency_mhz": 1835},
                         "cells": cells, "result": {"artefacts": [{"uri": path.as_uri()}]}})
    status = {"area_id": "sha256:area", "name": "t", "jobs": {"done": 2},
              "plan": {"analysis_crs": CRS, "jobs": 2, "cells": 4},
              "params": {"max_range_m": R, "receiver_height_m": 1.5}}
    return status, manifest


@pytest.fixture
def profile():
    p = json.loads((PROFILES / "literature-lte-v0.json").read_text())
    p["models"] = [{"label": "fs", "weight": 1, "bias_db": {"dist": "normal", "mean": 0, "sd": 2}}]
    return StatisticsProfile.model_validate(p)


@pytest.fixture
def usage():
    return UsageProfile.model_validate(json.loads((PROFILES / "usage-presets.json").read_text())["chat-only"])
