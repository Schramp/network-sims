"""Extract LTE measurements from a Network Survey NDJSON export into a compact CSV (gzip).

Streams the input (constant memory), keeps LteRecords with a position of at most --max-acc metres
accuracy, serving records of the given MCC(s), and neighbour records whose measurement group has
such a serving record (neighbours carry no MCC / MNC / ECI themselves; they inherit the serving
record's operator via device + group number). Device and mission identifiers are replaced by
short salted hashes.

Output columns: t, dev, mission, group, version, lat, lon, acc, loc_age_ms, speed, serving, conn, mcc,
mnc, eci, tac, earfcn, pci, rsrp, rsrq, ta, bw_mhz

Schema differences handled (Network Survey 1.3.0 - 2.7.0): ``locationAge`` (age of the position fix,
from 2.4.0 on every record) -> loc_age_ms and --max-loc-age; ``connectionStatus`` (2.5.0+,
PRIMARY_SERVING / secondary carriers) -> conn; ``ta`` is kept only for serving records (2.4.0+
also fills it on neighbours); records without accuracy are dropped.

Usage (run with nice on small hosts):
  python3 extract_lte.py --in survey.json --out lte.csv.gz --mcc 204 --max-acc 20 [--bbox lat0,lon0,lat1,lon1]
"""

from __future__ import annotations

import argparse
import csv
import gzip
import hashlib
import json
import os
import sys

COLS = ["t", "dev", "mission", "group", "version", "lat", "lon", "acc", "loc_age_ms", "speed", "serving", "conn",
        "mcc", "mnc", "eci", "tac", "earfcn", "pci", "rsrp", "rsrq", "ta", "bw_mhz"]


def short_hash(salt: str, v) -> str:
    return hashlib.sha256(f"{salt}:{v}".encode()).hexdigest()[:10]


def bw_mhz(v) -> str:
    # "MHZ_20" -> "20", "MHZ_1_4" -> "1.4"
    if not v or not str(v).startswith("MHZ_"):
        return ""
    return str(v)[4:].replace("_", ".")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--in", dest="inp", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--mcc", type=int, action="append", required=True)
    ap.add_argument("--max-acc", type=float, default=20.0)
    ap.add_argument("--max-loc-age", type=float, default=None, help="drop records whose position fix is older (ms)")
    ap.add_argument("--bbox", help="lat0,lon0,lat1,lon1")
    ap.add_argument("--salt", default=os.environ.get("SURVEY_SALT", "network-sims"))
    a = ap.parse_args()
    bbox = [float(v) for v in a.bbox.split(",")] if a.bbox else None
    mccs = set(a.mcc)

    # operator of the latest serving record per (device, group); neighbours follow their serving record
    group_op: dict[tuple, tuple] = {}
    pending: dict[tuple, list] = {}  # neighbours seen before their group's serving record
    n_in = n_out = 0
    tmp = a.out + ".part"
    with open(a.inp, "rb") as fin, gzip.open(tmp, "wt", newline="") as fout:
        w = csv.writer(fout)
        w.writerow(COLS)
        for line in fin:
            n_in += 1
            if n_in % 1_000_000 == 0:
                print(f"{n_in // 1_000_000}M lines, {n_out} rows", file=sys.stderr, flush=True)
            if b'"LteRecord"' not in line:
                continue
            try:
                rec = json.loads(line)
                d = rec["data"]
            except (ValueError, KeyError):
                continue
            d["_version"] = rec.get("version")
            key = (d.get("deviceSerialNumber"), d.get("missionId"), d.get("groupNumber"))
            serving = bool(d.get("servingCell"))
            if serving:
                if d.get("mcc") in mccs and d.get("mnc") is not None:
                    group_op[key] = (d["mcc"], d["mnc"])
                    if len(group_op) > 200_000:  # groups are written together; keep memory bounded
                        for k in list(group_op)[:100_000]:
                            del group_op[k]
                else:
                    group_op.pop(key, None)
            lat, lon, acc = d.get("latitude"), d.get("longitude"), d.get("accuracy")
            if lat is None or lon is None or acc is None or acc > a.max_acc or d.get("rsrp") is None:
                continue
            if a.max_loc_age is not None and d.get("locationAge") is not None and d["locationAge"] > a.max_loc_age:
                continue
            if bbox and not (bbox[0] <= lat <= bbox[2] and bbox[1] <= lon <= bbox[3]):
                continue
            op = group_op.get(key)
            if op is None:
                if not serving:
                    pending.setdefault(key, []).append(d)
                    if len(pending) > 2000:
                        pending.pop(next(iter(pending)))
                continue
            rows = pending.pop(key, []) + [d] if serving else [d]
            for r in rows:
                w.writerow([r.get("deviceTime"), short_hash(a.salt, r.get("deviceSerialNumber")),
                            short_hash(a.salt, r.get("missionId")), r.get("groupNumber"), r.get("_version"),
                            f"{r['latitude']:.6f}", f"{r['longitude']:.6f}", r.get("accuracy"),
                            r.get("locationAge", ""), r.get("speed", ""),
                            int(bool(r.get("servingCell"))), r.get("connectionStatus", ""), op[0], op[1],
                            r.get("eci") if r.get("servingCell") else "", r.get("tac") if r.get("servingCell") else "",
                            r.get("earfcn"), r.get("pci"), r.get("rsrp"), r.get("rsrq"),
                            r.get("ta") if r.get("servingCell") else "", bw_mhz(r.get("lteBandwidth"))])
                n_out += 1
    os.replace(tmp, a.out)
    print(f"done: {n_in} lines, {n_out} rows -> {a.out}", file=sys.stderr)


if __name__ == "__main__":
    main()
