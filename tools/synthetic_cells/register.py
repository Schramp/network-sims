"""Public antenna register: reading NDJSON snapshots, carrier parsing and operator clusters.

Shared by the synthetic cell generator and the cell matcher. Pure Python (no GDAL), so it runs
wherever the snapshots are. Column names come from the register mapping (e.g. nl-antenneregister.yaml).
"""
from __future__ import annotations

import gzip
import json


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
