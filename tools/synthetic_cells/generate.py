"""Generate a synthetic operator cell list from a public antenna register snapshot.

Two modes:

- **groups** (``--groups``, preferred): per-antenna rows of the register (height, main beam
  direction, carrier frequency, transmit power) give the cells' geometry, band and power.
  Operators are derived from the data: carriers that occur together at one installation belong
  to one operator (connected components of the carrier co-occurrence graph), labelled 01, 02, ...
  by size. Cell ids (MCC 001), operator labels and tilt stay synthetic.
- **installations** only (no ``--groups``): real installation positions, everything else drawn
  from the profile (one register row = one operator installation; rows within mast_radius_m =
  one shared location with distinct operators).

Fixed seed, all draws seeded per installation, so results are reproducible and independent of
the area. Writes:
  <out>.truth.json     all generated attributes (ground truth for tests)
  <out>.operator.csv   what an operator list would give: cell id, lon, lat, azimuth, earfcn

Country-neutral: register columns come from a mapping YAML, network priors from
a profile YAML. Needs GDAL (run inside the geodata image).

  python3 generate.py --register antennes.gpkg --groups antennes_groepen.ndjson.gz \
      --mapping nl-antenneregister.yaml --profile profile-nl-lte.yaml --circle 84695,450378,5000 \
      --seed 1 --out ypenburg-r5km
"""

from __future__ import annotations

import argparse
import csv
import gzip
import hashlib
import json
import math
import random
from datetime import datetime
from pathlib import Path

import yaml
from osgeo import ogr, osr

from ns_contracts import Cell, CellId, Estimate, Pattern3GPP, Position, Site, Source

import antenna

ogr.UseExceptions()
osr.UseExceptions()


BANDS = [  # (band, N_offs_DL, F_DL_low MHz, N_max) — 3GPP TS 36.101, common European LTE bands
    (1, 0, 2110.0, 599),
    (3, 1200, 1805.0, 1949),
    (7, 2750, 2620.0, 3449),
    (8, 3450, 925.0, 3799),
    (20, 6150, 791.0, 6449),
    (28, 9210, 758.0, 9659),
    (32, 9920, 1452.0, 10359),  # supplemental downlink (carrier aggregation only)
    (38, 37750, 2570.0, 38249),  # TDD
]


def earfcn_to_mhz(n: int) -> float:
    """Downlink centre frequency of an EARFCN."""
    for _, offs, low, nmax in BANDS:
        if offs <= n <= nmax:
            return round(low + 0.1 * (n - offs), 1)
    raise ValueError(f"EARFCN {n} not in the supported band table")


def mhz_to_earfcn(f: float) -> tuple[int, int]:
    """(band, EARFCN) of a downlink centre frequency; FDD bands before TDD (band 38 overlaps band 7)."""
    for band, offs, low, nmax in BANDS:
        n = offs + round((f - low) * 10)
        if offs <= n <= nmax:
            return band, n
    raise ValueError(f"{f} MHz not in the supported band table")


def parse_mhz(text: str | None) -> float | None:
    """'1865 MHz' / '2.6 GHz' / '900 kHz' -> MHz."""
    if not text:
        return None
    parts = text.replace(",", ".").split()
    try:
        v = float(parts[0])
    except (ValueError, IndexError):
        return None
    unit = parts[1].lower() if len(parts) > 1 else "mhz"
    return v * {"ghz": 1000.0, "mhz": 1.0, "khz": 0.001}.get(unit, 1.0)


def _estimate(spec: dict, rng: random.Random, source: Source) -> Estimate:
    """Prior as an Estimate; the 'true' value is drawn once from the prior."""
    value = spec["value"]
    if spec.get("dist") == "normal":
        value = rng.gauss(value, spec["spread"])
    return Estimate(value=round(value, 1), dist=spec.get("dist", "fixed"), spread=spec.get("spread"), source=source)


def read_register(path: str, mapping: dict, bbox: tuple[float, float, float, float]) -> list[dict]:
    if path.endswith((".ndjson", ".ndjson.gz")):
        return _read_register_ndjson(path, mapping, bbox)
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
            "antenna_ids": _ids(feat.GetField(f["antenna_ids"]))
            if "antenna_ids" in f and feat.GetFieldIndex(f["antenna_ids"]) >= 0 else [],
        })
    return sorted(out, key=lambda r: (round(r["x"]), round(r["y"]), r["id"]))


def _ids(text) -> list[str]:
    return [t.strip() for t in str(text or "").split(",") if t.strip()]


def _open(path: str):
    return gzip.open(path, "rt", encoding="utf-8") if path.endswith(".gz") else open(path, encoding="utf-8")


def _read_register_ndjson(path: str, mapping: dict, bbox) -> list[dict]:
    """Register snapshot as NDJSON (tools/register_snapshot): coordinates from the x / y fields."""
    f = mapping["fields"]
    out = []
    with _open(path) as fh:
        for line in fh:
            r = json.loads(line)
            x, y = float(r[f["x"]]), float(r[f["y"]])
            if not (bbox[0] <= x <= bbox[2] and bbox[1] <= y <= bbox[3]):
                continue
            num = lambda k: int(float(r.get(f[k]) or 0))
            out.append({"id": str(r[f["id"]]), "x": x, "y": y, "lte": num("lte_count"), "nr": num("nr_count"),
                        "mobile": num("mobile_count"),
                        "small": str(r.get(f["small_cell"]) or "") in mapping.get("small_cell_values", []),
                        "antenna_ids": _ids(r.get(f["antenna_ids"]))})
    return sorted(out, key=lambda r: (round(r["x"]), round(r["y"]), r["id"]))


# --- per-antenna groups -------------------------------------------------------------------------

def read_groups(path: str, mapping: dict) -> tuple[dict[str, list[dict]], dict[str, set[float]]]:
    """LTE antenna rows by installation-antenna id (link field), and every id's carrier set.

    The carrier sets cover the whole register (not only the area), so operator clustering does not
    depend on the area.
    """
    g = mapping["groups"]
    f = g["fields"]
    services = set(g["lte_services"])
    rows: dict[str, list[dict]] = {}
    with _open(path) as fh:
        for line in fh:
            r = json.loads(line)
            if r.get(f["service"]) not in services:
                continue
            mhz = parse_mhz(r.get(f["frequency"]))
            if mhz is None:
                continue
            num = lambda k: float(r[f[k]]) if r.get(f[k]) not in (None, "") else None
            rows.setdefault(str(r[f["link"]]), []).append({
                "mhz": mhz, "height": num("height"), "azimuth": num("azimuth"), "power": num("power"),
                "directional": str(r.get(f["directional"]) or "D") != g.get("non_directional_value", "N"),
                "id": str(r.get(f["id"]))})
    carriers = {k: {round(r["mhz"], 1) for r in v} for k, v in rows.items()}
    return rows, carriers


def operator_clusters(carriers: dict[str, set[float]], min_support: int = 20, min_ratio: float = 0.5) -> dict[float, int]:
    """Carrier -> operator index from co-occurrence: carriers that appear together at one installation
    (in at least ``min_ratio`` of the rarer carrier's installations) belong to the same operator.
    Components are numbered by size (most installations first)."""
    single: dict[float, int] = {}
    pair: dict[tuple[float, float], int] = {}
    for cs in carriers.values():
        cs = sorted(cs)
        for c in cs:
            single[c] = single.get(c, 0) + 1
        for i in range(len(cs)):
            for j in range(i + 1, len(cs)):
                pair[(cs[i], cs[j])] = pair.get((cs[i], cs[j]), 0) + 1
    parent = {c: c for c in single}

    def find(c):
        while parent[c] != c:
            parent[c] = parent[parent[c]]
            c = parent[c]
        return c

    for (a, b), n in sorted(pair.items()):
        if n >= min_support and n >= min_ratio * min(single[a], single[b]):
            parent[find(a)] = find(b)
    comps: dict[float, list[float]] = {}
    for c in single:
        comps.setdefault(find(c), []).append(c)
    size = lambda members: sum(single[c] for c in members)
    ranked = sorted(comps.values(), key=lambda m: (-size(m), min(m)))
    return {c: i for i, members in enumerate(ranked) for c in members}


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


def rs_power_dbm(erp_dbw: float, band: int, prof: dict) -> float:
    """Reference-signal power per resource element at the antenna port, from a sector's ERP.

    EIRP = ERP + 2.15 dB; the link budget adds the antenna gain (``gain_dbi``) itself; the power is
    spread over 12 subcarriers per resource block (bandwidth from the profile per band).
    """
    bw = float(prof["bandwidth_mhz"].get(band, prof["bandwidth_mhz"].get("default", 10)))
    subcarriers = 12 * 5 * bw  # 5 resource blocks per MHz (10, 15, 20 MHz carriers)
    return erp_dbw + 30.0 + 2.15 - float(prof["gain_dbi"]) - 10 * math.log10(subcarriers)


def generate_from_groups(register_rows: list[dict], groups: dict[str, list[dict]], op_of_carrier: dict[float, int],
                         profile: dict, crs: str, seed: int) -> tuple[list[Site], list[Cell], dict]:
    """Cells from the register's per-antenna rows; one site per (installation, antenna id)."""
    src, dst = osr.SpatialReference(), osr.SpatialReference()
    src.SetFromUserInput(crs)
    dst.SetFromUserInput("EPSG:4326")
    for s in (src, dst):
        s.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    to_wgs = osr.CoordinateTransformation(src, dst)
    valid_from = datetime.fromisoformat(profile["valid_from"].replace("Z", "+00:00"))
    reg = profile["register"]
    labels = profile["operators"]
    sites: list[Site] = []
    cells: list[Cell] = []
    used_enb: set[int] = set()
    stats = {"installations_with_lte": 0, "without_groups": 0, "unsupported_frequency": 0, "power_from_prior": 0}
    for row in register_rows:
        if row["lte"] <= 0:
            continue
        stats["installations_with_lte"] += 1
        found = False
        for aid in row["antenna_ids"]:
            ants = groups.get(aid)
            if not ants:
                continue
            found = True
            votes: dict[int, int] = {}
            for a in ants:
                o = op_of_carrier.get(round(a["mhz"], 1))
                if o is not None:
                    votes[o] = votes.get(o, 0) + 1
            if not votes:
                continue
            o = max(sorted(votes), key=lambda k: votes[k])
            mnc = labels[o] if o < len(labels) else f"{o + 1:02d}"
            lon, lat = to_wgs.TransformPoint(row["x"], row["y"])[:2]
            key = f"{row_key(row)}:{aid}"
            enb = stable_enb_id(f"{seed}:{key}", profile["enb_id_start"], used_enb)
            rng = random.Random(f"{seed}:grp:{key}")
            site = Site(id=f"syn-{mnc}-{enb}", position=Position(lon=round(lon, 7), lat=round(lat, 7)))
            sites.append(site)
            seen: set[tuple] = set()
            cell_no = 0
            pci_group = rng.randrange(0, 168)
            for a in sorted(ants, key=lambda a: (a["mhz"], a["azimuth"] or 0.0, a["id"])):
                try:
                    band, earfcn = mhz_to_earfcn(a["mhz"])
                except ValueError:
                    stats["unsupported_frequency"] += 1
                    continue
                az = (a["azimuth"] or 0.0) % 360 if a["directional"] else 0.0
                ident = (earfcn, round(az))
                if ident in seen:  # several antennas for one sector / carrier (MIMO, split rows)
                    continue
                seen.add(ident)
                height = a["height"] if a["height"] and a["height"] > 0 else _estimate(
                    profile["macro"]["height_agl_m"], rng, Source.prior).value
                erp = a["power"]
                lo, hi = reg["power"]["valid_erp_dbw"]
                if erp is not None and lo <= erp <= hi:
                    rs = Estimate(value=round(rs_power_dbm(erp, band, reg["power"]), 1), dist="normal",
                                  spread=reg["power"]["spread_db"], source=Source.public_register)
                else:
                    stats["power_from_prior"] += 1
                    rs = _estimate(profile["rs_power_dbm"], rng, Source.prior)
                cells.append(Cell(
                    id=CellId(mcc=profile["mcc"], mnc=mnc, technology="lte", eci=enb * 256 + cell_no),
                    site_id=site.id,
                    pci=3 * pci_group + cell_no % 3,
                    arfcn=earfcn,
                    frequency_mhz=earfcn_to_mhz(earfcn),
                    height_agl_m=Estimate(value=round(height, 1), dist="normal", spread=reg["height_spread_m"],
                                          source=Source.public_register),
                    azimuth_deg=Estimate(value=round(az, 1), dist="normal", spread=reg["azimuth_spread_deg"],
                                         source=Source.public_register),
                    tilt_deg=_estimate(profile["tilt_deg"], rng, Source.prior),
                    rs_power_dbm=rs,
                    pattern=Pattern3GPP() if a["directional"] else Pattern3GPP(phi3db_deg=360.0),
                    valid_from=valid_from,
                ))
                cell_no += 1
                if cell_no >= 256:
                    break
        if not found:
            stats["without_groups"] += 1
    return sites, cells, stats


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--register", required=True, help="installations snapshot (.gpkg or .ndjson[.gz])")
    ap.add_argument("--groups", help="per-antenna snapshot (.ndjson[.gz]); enables the groups mode")
    ap.add_argument("--mapping", required=True)
    ap.add_argument("--profile", required=True)
    area = ap.add_mutually_exclusive_group(required=True)
    area.add_argument("--bbox", help="xmin,ymin,xmax,ymax in the register CRS")
    area.add_argument("--circle", help="x,y,radius_m in the register CRS (installations within the radius)")
    ap.add_argument("--antenna", help="antenna settings: antenna-settings.yaml[:name] (tilt, beamwidths, side lobes); "
                    "without it tilt comes from the profile and the pattern is the TR 36.814 default")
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
    stats: dict = {}
    if a.groups:
        groups, carriers = read_groups(a.groups, mapping)
        cfg = profile["register"]["operators_from_carriers"]
        op_of = operator_clusters(carriers, cfg["min_support"], cfg["min_ratio"])
        sites, cells, stats = generate_from_groups(rows, groups, op_of, profile, mapping["crs"], a.seed)
        stats["operator_carriers"] = {profile["operators"][o] if o < len(profile["operators"]) else str(o):
                                      sorted(c for c, k in op_of.items() if k == o) for o in sorted(set(op_of.values()))}
    else:
        sites, cells = generate(rows, profile, mapping["crs"], a.seed)

    antenna_meta = None
    if a.antenna:
        name, settings, sha = antenna.load_settings(a.antenna)
        cells, ant_stats = antenna.apply(sites, cells, settings, a.seed)
        antenna_meta = {"settings": name, "file_sha256": sha, "values": settings, "stats": ant_stats}

    truth = {
        "generator": "tools/synthetic_cells/generate.py",
        "seed": a.seed,
        "register_sha256": hashlib.sha256(Path(a.register).read_bytes()).hexdigest(),
        "groups_sha256": hashlib.sha256(Path(a.groups).read_bytes()).hexdigest() if a.groups else None,
        "mode": "groups" if a.groups else "installations",
        "stats": stats,
        "antenna": antenna_meta,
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
    if stats:
        print(json.dumps(stats))
    if antenna_meta:
        print(json.dumps({"antenna": antenna_meta["settings"], **antenna_meta["stats"]}))


if __name__ == "__main__":
    main()
