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
    """'1865 MHz' / '2.6 GHz' / '900 kHz' / '935.2-945 MHz' (range: centre) -> MHz."""
    if not text:
        return None
    parts = text.replace(",", ".").split()
    try:
        lo, _, hi = parts[0].partition("-")
        v = (float(lo) + float(hi)) / 2 if hi else float(lo)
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
    if all(math.isfinite(v) for v in bbox):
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
    """Mobile antenna rows (all services in ``mobile_services``) by installation-antenna id (link field),
    and every id's LTE carrier set.

    The carrier sets cover the whole register (not only the area), so operator clustering does not
    depend on the area.
    """
    g = mapping["groups"]
    f = g["fields"]
    services = set(g.get("mobile_services", g["lte_services"])) | set(g["lte_services"])
    lte_services = set(g["lte_services"])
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
                "service": r.get(f["service"]), "id": str(r.get(f["id"]))})
    carriers = {k: {round(r["mhz"], 1) for r in v if r["service"] in lte_services} for k, v in rows.items()}
    return rows, {k: v for k, v in carriers.items() if v}


def assign_other_carriers(units: list[list[dict]], op_lte: dict[float, int], min_support: int = 20,
                          min_share: float = 0.8) -> dict[float, int]:
    """Operator of non-LTE carriers (5G NR, UMTS, GSM): the LTE cluster they co-occur with per unit (an
    installation's antenna rows: one operator per installation), when one cluster has at least
    ``min_share`` of their co-occurrences."""
    counts: dict[float, dict[int, int]] = {}
    for ants in units:
        ops = {op_lte[round(a["mhz"], 1)] for a in ants if round(a["mhz"], 1) in op_lte}
        if len(ops) != 1:
            continue
        o = ops.pop()
        for c in {round(a["mhz"], 1) for a in ants} - set(op_lte):
            counts.setdefault(c, {}).setdefault(o, 0)
            counts[c][o] += 1
    out = {}
    for c, by in counts.items():
        n = sum(by.values())
        o, k = max(sorted(by.items()), key=lambda t: t[1])
        if n >= min_support and k >= min_share * n:
            out[c] = o
    return out


class Operators:
    """Operator assignment learnt from the whole register: carrier -> operator index, each operator's LTE
    carriers, its observed LTE carrier sets per antenna id, and median ERP per LTE carrier."""

    def __init__(self, groups: dict[str, list[dict]], lte_carriers: dict[str, set[float]], cfg: dict,
                 lte_services: set[str], valid_erp: tuple[float, float], n_operators: int,
                 installations: list[list[str]] | None = None):
        # only the n_operators largest clusters are operators; carriers of smaller clusters (e.g. an
        # NR band mislabelled as LTE) are assigned through co-occurrence like non-LTE carriers
        self.lte = {c: o for c, o in operator_clusters(lte_carriers, cfg["min_support"], cfg["min_ratio"]).items()
                    if o < n_operators}
        units = [[a for aid in ids for a in groups.get(aid, [])] for ids in installations] if installations \
            else list(groups.values())
        self.other = assign_other_carriers(units, self.lte, cfg["min_support"], cfg.get("min_share", 0.8))
        self.of = {**self.other, **self.lte}
        self.lte_set: dict[int, set[float]] = {}
        for c, o in self.lte.items():
            self.lte_set.setdefault(o, set()).add(c)
        sets: dict[int, list[tuple]] = {}
        erp: dict[float, list[float]] = {}
        for aid in sorted(lte_carriers):
            cs = lte_carriers[aid]
            ops = {self.lte[c] for c in cs if c in self.lte}
            if len(ops) == 1:
                sets.setdefault(ops.pop(), []).append(tuple(sorted(cs)))
            for a in groups[aid]:
                if a["service"] in lte_services and a["power"] is not None and valid_erp[0] <= a["power"] <= valid_erp[1]:
                    erp.setdefault(round(a["mhz"], 1), []).append(a["power"])
        self.carrier_sets = sets
        self.median_erp = {c: sorted(v)[len(v) // 2] for c, v in erp.items()}

    def vote(self, ants: list[dict]) -> int | None:
        votes: dict[int, int] = {}
        for a in ants:
            o = self.of.get(round(a["mhz"], 1))
            if o is not None:
                votes[o] = votes.get(o, 0) + 1
        return max(sorted(votes), key=lambda k: votes[k]) if votes else None

    def carriers_by_op(self) -> dict[int, list[float]]:
        out: dict[int, list[float]] = {}
        for c, o in self.of.items():
            out.setdefault(o, []).append(c)
        return {o: sorted(v) for o, v in sorted(out.items())}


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


def _distinct_azimuths(ants: list[dict], tol: float = 10.0) -> list[float]:
    """Distinct main beam directions of directional rows (within ``tol`` degrees = one sector)."""
    out: list[float] = []
    for az in sorted(a["azimuth"] % 360 for a in ants if a["directional"] and a["azimuth"] is not None):
        if not out or min(abs((az - o + 180) % 360 - 180) for o in out) > tol:
            out.append(az)
    return out


def generate_from_groups(register_rows: list[dict], groups: dict[str, list[dict]], ops: Operators,
                         profile: dict, mapping: dict, crs: str, seed: int) -> tuple[list[Site], list[Cell], dict]:
    """Cells from the register's per-antenna rows; one site per (installation, antenna id).

    Per antenna id, in order of preference (each cell's origin is recorded in stats["cell_origin"]):

    - ``lte``: LTE rows (height, azimuth, carrier, ERP per row);
    - ``dss``: 5G NR rows on one of the operator's LTE carriers (dynamic spectrum sharing, registered as NR);
    - ``derived``: other mobile rows only (GSM / UMTS / NR elsewhere): their height and azimuths, the
      operator from their carriers, an LTE carrier set drawn from that operator's observed sets, median ERP;
    - ``prior``: installation flagged LTE without any usable row: operator, geometry and carriers drawn.
    """
    src, dst = osr.SpatialReference(), osr.SpatialReference()
    src.SetFromUserInput(crs)
    dst.SetFromUserInput("EPSG:4326")
    for s in (src, dst):
        s.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    to_wgs = osr.CoordinateTransformation(src, dst)
    valid_from = datetime.fromisoformat(profile["valid_from"].replace("Z", "+00:00"))
    reg = profile["register"]
    labels = profile["operators"]
    g = mapping["groups"]
    lte_services, dss_services = set(g["lte_services"]), set(g.get("dss_services", []))
    lo_erp, hi_erp = reg["power"]["valid_erp_dbw"]
    sites: list[Site] = []
    cells: list[Cell] = []
    origin: dict[str, str] = {}
    used_enb: set[int] = set()
    stats = {"installations_with_lte": 0, "unsupported_frequency": 0, "power_from_prior": 0,
             "sites_by_origin": {}, "cells_by_origin": {}}

    def mnc_of(o: int) -> str:
        return labels[o] if o < len(labels) else f"{o + 1:02d}"

    def new_site(row: dict, key: str, mnc: str) -> tuple[Site, int, random.Random]:
        lon, lat = to_wgs.TransformPoint(row["x"], row["y"])[:2]
        enb = stable_enb_id(f"{seed}:{key}", profile["enb_id_start"], used_enb)
        site = Site(id=f"syn-{mnc}-{enb}", position=Position(lon=round(lon, 7), lat=round(lat, 7)))
        sites.append(site)
        return site, enb, random.Random(f"{seed}:grp:{key}")

    def rs_estimate(erp: float | None, band: int, rng, source: Source, spread: float) -> Estimate:
        if erp is not None and lo_erp <= erp <= hi_erp:
            return Estimate(value=round(rs_power_dbm(erp, band, reg["power"]), 1), dist="normal", spread=spread,
                            source=source)
        stats["power_from_prior"] += 1
        return _estimate(profile["rs_power_dbm"], rng, Source.prior)

    def emit(site: Site, enb: int, mnc: str, specs: list[dict], rng: random.Random, kind: str) -> None:
        """specs: dicts with mhz, azimuth, directional, height (Estimate), erp, erp_source, erp_spread."""
        seen: set[tuple] = set()
        cell_no = 0
        pci_group = rng.randrange(0, 168)
        rank = {"lte": 0, "dss": 1, "derived": 2, "prior": 3}
        for sp in sorted(specs, key=lambda d: (rank[d["origin"]], d["mhz"], d["azimuth"] or 0.0)):
            try:
                band, earfcn = mhz_to_earfcn(sp["mhz"])
            except ValueError:
                stats["unsupported_frequency"] += 1
                continue
            az = (sp["azimuth"] or 0.0) % 360 if sp["directional"] else 0.0
            if (earfcn, round(az)) in seen:  # several antennas for one sector / carrier (MIMO, split rows)
                continue
            seen.add((earfcn, round(az)))
            cell = Cell(
                id=CellId(mcc=profile["mcc"], mnc=mnc, technology="lte", eci=enb * 256 + cell_no),
                site_id=site.id,
                pci=3 * pci_group + cell_no % 3,
                arfcn=earfcn,
                frequency_mhz=earfcn_to_mhz(earfcn),
                height_agl_m=sp["height"],
                azimuth_deg=Estimate(value=round(az, 1), dist="normal", spread=sp["az_spread"], source=sp["az_source"]),
                tilt_deg=_estimate(profile["tilt_deg"], rng, Source.prior),
                rs_power_dbm=rs_estimate(sp["erp"], band, rng, sp["erp_source"], sp["erp_spread"]),
                pattern=Pattern3GPP() if sp["directional"] else Pattern3GPP(phi3db_deg=360.0),
                valid_from=valid_from,
            )
            cells.append(cell)
            origin[f"{cell.id.mcc}-{cell.id.mnc}-{cell.id.eci}"] = sp["origin"]
            stats["cells_by_origin"][sp["origin"]] = stats["cells_by_origin"].get(sp["origin"], 0) + 1
            cell_no += 1
            if cell_no >= 256:
                break
        stats["sites_by_origin"][kind] = stats["sites_by_origin"].get(kind, 0) + 1

    def row_spec(a: dict, kind: str) -> dict:
        h = Estimate(value=round(a["height"], 1), dist="normal", spread=reg["height_spread_m"], source=Source.public_register) \
            if a["height"] and a["height"] > 0 else _estimate(profile["macro"]["height_agl_m"], random.Random(a["id"]), Source.prior)
        return {"mhz": a["mhz"], "azimuth": a["azimuth"], "directional": a["directional"], "height": h,
                "az_spread": reg["azimuth_spread_deg"], "az_source": Source.public_register,
                "erp": a["power"], "erp_source": Source.public_register, "erp_spread": reg["power"]["spread_db"],
                "origin": kind}

    def drawn_specs(o: int, azimuths: list[float], height: Estimate, rng: random.Random, az_source: Source,
                    az_spread: float, kind: str) -> list[dict]:
        sets = ops.carrier_sets.get(o) or [tuple(sorted(ops.lte_set.get(o, [])))]
        carriers = sets[rng.randrange(len(sets))]
        return [{"mhz": c, "azimuth": az, "directional": True, "height": height, "az_spread": az_spread,
                 "az_source": az_source, "erp": ops.median_erp.get(c), "erp_source": Source.derived,
                 "erp_spread": reg["power"].get("derived_spread_db", 3.0), "origin": kind}
                for c in carriers for az in azimuths]

    for row in register_rows:
        if row["lte"] <= 0:
            continue
        stats["installations_with_lte"] += 1
        # all antenna ids of the installation, grouped by operator: one site per (installation, operator)
        by_op: dict[int, list[dict]] = {}
        for aid in row["antenna_ids"]:
            ants = groups.get(aid)
            o = ops.vote(ants) if ants else None
            if o is not None:
                by_op.setdefault(o, []).extend(ants)
        for o in sorted(by_op):
            ants = by_op[o]
            mnc = mnc_of(o)
            lte_rows = [a for a in ants if a["service"] in lte_services and round(a["mhz"], 1) in ops.lte_set[o]]
            dss_rows = [a for a in ants if a["service"] in dss_services and round(a["mhz"], 1) in ops.lte_set[o]]
            site, enb, rng = new_site(row, f"{row_key(row)}:op{o}", mnc)
            if lte_rows or dss_rows:
                # LTE rows first, so a DSS row on the same carrier and azimuth is a duplicate (dropped in emit)
                specs = [row_spec(a, "lte") for a in lte_rows] + [row_spec(a, "dss") for a in dss_rows]
                emit(site, enb, mnc, specs, rng, "lte" if lte_rows else "dss")
            else:
                hs = sorted(a["height"] for a in ants if a["height"] and a["height"] > 0)
                height = Estimate(value=round(hs[len(hs) // 2], 1), dist="normal", spread=reg["height_spread_m"],
                                  source=Source.public_register) if hs else _estimate(profile["macro"]["height_agl_m"], rng, Source.prior)
                azs = _distinct_azimuths(ants) or [0.0, 120.0, 240.0]
                emit(site, enb, mnc, drawn_specs(o, azs, height, rng, Source.public_register, reg["azimuth_spread_deg"],
                                                 "derived"), rng, "derived")
        if not by_op:  # flagged LTE, no usable antenna rows: everything drawn
            rng0 = random.Random(f"{seed}:prior:{row_key(row)}")
            o = rng0.randrange(len(ops.lte_set))
            mnc = mnc_of(o)
            site, enb, rng = new_site(row, f"{row_key(row)}:prior", mnc)
            kind = profile["small"] if row["small"] else profile["macro"]
            rot = rng.uniform(0, 360 / kind["sectors"])
            azs = [(rot + i * 360 / kind["sectors"]) % 360 for i in range(kind["sectors"])]
            emit(site, enb, mnc, drawn_specs(o, azs, _estimate(kind["height_agl_m"], rng, Source.prior), rng,
                                             Source.prior, 360.0 / kind["sectors"] / 2, "prior"), rng, "prior")
    stats["cell_origin"] = origin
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
        everywhere = (-math.inf, -math.inf, math.inf, math.inf)
        national = [r["antenna_ids"] for r in read_register(a.register, mapping, everywhere) if r["antenna_ids"]]
        ops = Operators(groups, carriers, profile["register"]["operators_from_carriers"],
                        set(mapping["groups"]["lte_services"]), tuple(profile["register"]["power"]["valid_erp_dbw"]),
                        len(profile["operators"]), national)
        sites, cells, stats = generate_from_groups(rows, groups, ops, profile, mapping, mapping["crs"], a.seed)
        lab = lambda o: profile["operators"][o] if o < len(profile["operators"]) else str(o)
        stats["operator_lte_carriers"] = {lab(o): sorted(v) for o, v in sorted(ops.lte_set.items())}
        stats["operator_all_carriers"] = {lab(o): v for o, v in ops.carriers_by_op().items()}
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
        print(json.dumps({k: v for k, v in stats.items() if k != "cell_origin"}))
    if antenna_meta:
        print(json.dumps({"antenna": antenna_meta["settings"], **antenna_meta["stats"]}))


if __name__ == "__main__":
    main()
