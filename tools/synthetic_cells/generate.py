"""Generate a synthetic operator cell list from a public antenna register snapshot.

Real antenna positions (one register row = one operator installation; rows within
mast_radius_m = one shared location with distinct operators), synthetic everything else (test-network IDs MCC 001,
sectors, carriers, heights, power), with a fixed seed so the result is
reproducible. Writes:
  <out>.truth.json     all generated attributes (ground truth for tests)
  <out>.operator.csv   what an operator list would give: cell id, lon, lat, azimuth, earfcn

Country-neutral: register columns come from a mapping YAML, network priors from
a profile YAML. Needs GDAL (run inside the geodata image).

  python3 generate.py --register antennes.gpkg --mapping nl-antenneregister.yaml \
      --profile profile-nl-lte.yaml --circle 84695,450378,5000 --seed 1 --out ypenburg-c2-r5km
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import random
from datetime import datetime
from pathlib import Path

import yaml
from osgeo import ogr, osr

from ns_contracts import Cell, CellId, Estimate, Pattern3GPP, Position, Site, Source

ogr.UseExceptions()
osr.UseExceptions()


def earfcn_to_mhz(n: int) -> float:
    """Downlink centre frequency (3GPP TS 36.101) for the common European LTE bands."""
    bands = [  # (N_offs_DL, F_DL_low, N_max)
        (0, 2110.0, 599),       # band 1
        (1200, 1805.0, 1949),   # band 3
        (2750, 2620.0, 3449),   # band 7
        (3450, 925.0, 3799),    # band 8
        (6150, 791.0, 6449),    # band 20
        (9210, 758.0, 9659),    # band 28
        (37750, 2570.0, 38249),  # band 38 (TDD)
    ]
    for offs, low, nmax in bands:
        if offs <= n <= nmax:
            return round(low + 0.1 * (n - offs), 1)
    raise ValueError(f"EARFCN {n} not in the supported band table")


def _estimate(spec: dict, rng: random.Random, source: Source) -> Estimate:
    """Prior as an Estimate; the 'true' value is drawn once from the prior."""
    value = spec["value"]
    if spec.get("dist") == "normal":
        value = rng.gauss(value, spec["spread"])
    return Estimate(value=round(value, 1), dist=spec.get("dist", "fixed"), spread=spec.get("spread"), source=source)


def read_register(path: str, mapping: dict, bbox: tuple[float, float, float, float]) -> list[dict]:
    ds = ogr.Open(path)
    layer = ds.GetLayerByName(mapping["layer"])
    layer.SetSpatialFilterRect(*bbox)
    f = mapping["fields"]
    out = []
    for feat in layer:
        g = feat.GetGeometryRef()
        x, y = (g.GetX(), g.GetY()) if g.GetGeometryType() in (ogr.wkbPoint, ogr.wkbPoint25D) else g.Centroid().GetPoint_2D()
        out.append({
            "id": str(feat.GetField(f["id"])),
            "x": x, "y": y,
            "lte": int(feat.GetField(f["lte_count"]) or 0),
            "nr": int(feat.GetField(f["nr_count"]) or 0),
            "mobile": int(feat.GetField(f["mobile_count"]) or 0),
            "small": str(feat.GetField(f["small_cell"]) or "") in mapping.get("small_cell_values", []),
        })
    return sorted(out, key=lambda r: (round(r["x"]), round(r["y"]), r["id"]))


def cluster(rows: list[dict], radius_m: float) -> list[list[dict]]:
    """Single-linkage groups of rows within radius_m (deterministic order)."""
    parent = list(range(len(rows)))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    order = sorted(range(len(rows)), key=lambda i: rows[i]["x"])
    for a_pos, i in enumerate(order):  # sweep along x
        for j in order[a_pos + 1:]:
            if rows[j]["x"] - rows[i]["x"] > radius_m:
                break
            if math.hypot(rows[i]["x"] - rows[j]["x"], rows[i]["y"] - rows[j]["y"]) <= radius_m:
                parent[find(i)] = find(j)
    groups: dict[int, list[dict]] = {}
    for i in range(len(rows)):
        groups.setdefault(find(i), []).append(rows[i])
    return sorted(groups.values(), key=lambda g: (round(g[0]["x"]), round(g[0]["y"]), g[0]["id"]))


def row_key(row: dict) -> str:
    """Stable key of one register installation (the register id alone repeats)."""
    return f"{row['id']}@{round(row['x'])},{round(row['y'])}"


def stable_enb_id(key: str, start: int, used: set[int]) -> int:
    """eNB id derived from a key (20-bit eNB id space above ``start``); bumps on a collision."""
    span = (1 << 20) - start
    enb = start + int(hashlib.sha256(key.encode()).hexdigest(), 16) % span
    while enb in used:
        enb = start + (enb - start + 1) % span
    used.add(enb)
    return enb


def generate(register_rows: list[dict], profile: dict, crs: str, seed: int) -> tuple[list[Site], list[Cell]]:
    rng = random.Random(seed)
    src, dst = osr.SpatialReference(), osr.SpatialReference()
    src.SetFromUserInput(crs)
    dst.SetFromUserInput("EPSG:4326")
    for s in (src, dst):
        s.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    to_wgs = osr.CoordinateTransformation(src, dst)
    valid_from = datetime.fromisoformat(profile["valid_from"].replace("Z", "+00:00"))

    sites: list[Site] = []
    cells: list[Cell] = []
    used_enb: set[int] = set()
    # Shared locations: rows with 4G within mast_radius_m of each other (single linkage). Each row is
    # one operator's installation at its own coordinates; up to len(operators) rows per location get
    # distinct operators, further rows are treated as extra antennas of operators already there.
    # All random draws are seeded per location / installation (not per run), so one installation
    # gets the same synthetic operator, eNB id, height, azimuths, ... in every area that contains it.
    operators = profile["operators"]
    lte = [r for r in register_rows if r["lte"] > 0]
    for group in cluster(lte, float(profile.get("mast_radius_m", 0.0))):
        ops = random.Random(f"{seed}:loc:{row_key(group[0])}").sample(operators, len(operators))
        for row, mnc in zip(group, ops):
            kind = profile["small"] if row["small"] else profile["macro"]
            lon, lat = to_wgs.TransformPoint(row["x"], row["y"])[:2]
            enb = stable_enb_id(f"{seed}:{row_key(row)}:{mnc}", profile["enb_id_start"], used_enb)
            rng = random.Random(f"{seed}:inst:{row_key(row)}:{mnc}")
            _site_cells(enb, mnc, kind, lon, lat, profile, rng, valid_from, sites, cells)
    return sites, cells


def _site_cells(enb: int, mnc: str, kind: dict, lon: float, lat: float, profile: dict,
                rng: random.Random, valid_from: datetime, sites: list, cells: list) -> None:
    """Append one operator's site and its cells; returns the next free eNB id."""
    site = Site(id=f"syn-{mnc}-{enb}", position=Position(lon=round(lon, 7), lat=round(lat, 7)))
    sites.append(site)
    rotation = rng.uniform(0, 360 / kind["sectors"])
    height = _estimate(kind["height_agl_m"], rng, Source.prior)
    pci_group = rng.randrange(0, 168)
    cell_no = 0
    for layer in kind["layers"]:
        if rng.random() > layer["p"]:
            continue
        for sector in range(kind["sectors"]):
            az = (rotation + sector * 360 / kind["sectors"]) % 360
            cells.append(Cell(
                id=CellId(mcc=profile["mcc"], mnc=mnc, technology="lte", eci=enb * 256 + cell_no),
                site_id=site.id,
                pci=3 * pci_group + sector,
                arfcn=layer["earfcn"],
                frequency_mhz=earfcn_to_mhz(layer["earfcn"]),
                height_agl_m=height,
                azimuth_deg=Estimate(value=round(az, 1), source=Source.operator),
                tilt_deg=_estimate(profile["tilt_deg"], rng, Source.prior),
                rs_power_dbm=_estimate(profile["rs_power_dbm"], rng, Source.prior),
                pattern=Pattern3GPP(),
                valid_from=valid_from,
            ))
            cell_no += 1


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--register", required=True)
    ap.add_argument("--mapping", required=True)
    ap.add_argument("--profile", required=True)
    area = ap.add_mutually_exclusive_group(required=True)
    area.add_argument("--bbox", help="xmin,ymin,xmax,ymax in the register CRS")
    area.add_argument("--circle", help="x,y,radius_m in the register CRS (installations within the radius)")
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--out", required=True, help="output path prefix")
    a = ap.parse_args()

    mapping = yaml.safe_load(Path(a.mapping).read_text())
    profile = yaml.safe_load(Path(a.profile).read_text())
    if a.circle:
        cx, cy, r = (float(v) for v in a.circle.split(","))
        bbox = (cx - r, cy - r, cx + r, cy + r)
        rows = [row for row in read_register(a.register, mapping, bbox) if math.hypot(row["x"] - cx, row["y"] - cy) <= r]
        area_desc = {"crs": mapping["crs"], "circle": [cx, cy, r]}
    else:
        bbox = tuple(float(v) for v in a.bbox.split(","))
        rows = read_register(a.register, mapping, bbox)
        area_desc = {"crs": mapping["crs"], "bbox": bbox}
    sites, cells = generate(rows, profile, mapping["crs"], a.seed)

    truth = {
        "generator": "tools/synthetic_cells/generate.py",
        "seed": a.seed,
        "register_sha256": hashlib.sha256(Path(a.register).read_bytes()).hexdigest(),
        "area": area_desc,
        "profile": profile,
        "register_rows_in_bbox": len(rows),
        "sites": [s.model_dump(mode="json", exclude_none=True) for s in sites],
        "cells": [c.model_dump(mode="json", exclude_none=True) for c in cells],
    }
    Path(f"{a.out}.truth.json").write_text(json.dumps(truth, indent=1))
    pos = {s.id: s.position for s in sites}
    with open(f"{a.out}.operator.csv", "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["mcc", "mnc", "eci", "lon", "lat", "azimuth_deg", "earfcn"])
        for c in cells:
            p = pos[c.site_id]
            w.writerow([c.id.mcc, c.id.mnc, c.id.eci, p.lon, p.lat, c.azimuth_deg.value, c.arfcn])
    lte_rows = [r for r in rows if r["lte"] > 0]
    n_loc = len(cluster(lte_rows, float(profile.get("mast_radius_m", 0.0))))
    per_op = {}
    for c in cells:
        per_op.setdefault(c.id.mnc, set()).add(c.site_id)
    print(f"{len(rows)} register installations in area -> {len(lte_rows)} with 4G at {n_loc} locations, {len(sites)} operator sites, "
          f"{len(cells)} cells; "
          + ", ".join(f"MNC {k}: {len(v)} sites" for k, v in sorted(per_op.items())))


if __name__ == "__main__":
    main()
