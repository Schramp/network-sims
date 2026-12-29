"""cell_match on synthetic data: operator inference, site choice by timing advance, sectors, synthetic link."""
import json
import math
import random
import subprocess
import sys
from pathlib import Path

import duckdb
import yaml

TOOL = Path(__file__).resolve().parents[1] / "match.py"
OPS = {0: (1815.0, 2660.0), 1: (1865.0, 2675.0)}  # two operators' LTE carriers (MHz)


def offset(lat, lon, d, brg):
    return (lat + d * math.cos(math.radians(brg)) / 111195.0,
            lon + d * math.sin(math.radians(brg)) / (111195.0 * math.cos(math.radians(lat))))


def run_match(tmp_path, op0_dlat=0.006, extra=(), dss_mhz=None):
    """Synthetic register + survey; operator 0's installation sits op0_dlat degrees north of operator 1's.
    dss_mhz: carrier registered as 5G NR only (shared LTE/NR carrier)."""
    rng = random.Random(1)
    tmp_path.mkdir(parents=True, exist_ok=True)
    inst, groups, sites = [], [], []
    for k in range(12):
        lat, lon = 52.0 + 0.03 * (k // 4), 4.3 + 0.05 * (k % 4)
        for op, (dlat, dlon) in ((1, (0.0, 0.0)), (0, (op0_dlat, 0.0))):  # default: operator 0 sits 670 m north
            iid = f"i{k}-{op}"
            ants = []
            for azi in (0, 120, 240):  # one antenna per sector carrying both carriers (one row per carrier)
                aid = f"a{k}-{op}-{azi}"
                ants.append(aid)
                for f in OPS[op]:
                    groups.append({"AI_ID": aid, "ID": f"{aid}-{f}", "SAT_CODE": "5G NR" if f == dss_mhz else "LTE",
                                   "FREQUENTIE": f"{f} MHz",
                                   "HOOGTE": "30", "HOOFDSTRAALRICHTING": str(azi), "ZENDVERMOGEN": "30",
                                   "DIR_NONDIR": "D"})
            inst.append({"ID": iid, "X": str(lon + dlon), "Y": str(lat + dlat), "VIERG": "1", "VIJFG": "0",
                         "MOBIELE_COMMUNICATIE": "1", "SMALL_CELL_INDICATOR": None, "ANT_IDS": ", ".join(ants)})
        sites.append((lat, lon))
    # shared mast: operator 0 also 20 m from site 0, so only the operator restriction separates them
    inst.append({"ID": "shared-0", "X": str(4.3 + 0.0003), "Y": "52.0", "VIERG": "1", "VIJFG": "0",
                 "MOBIELE_COMMUNICATIE": "1", "SMALL_CELL_INDICATOR": None, "ANT_IDS": "s1"})
    for f in OPS[0]:
        groups.append({"AI_ID": "s1", "ID": f"s1-{f}", "SAT_CODE": "LTE", "FREQUENTIE": f"{f} MHz", "HOOGTE": "30",
                       "HOOFDSTRAALRICHTING": "0", "ZENDVERMOGEN": "30", "DIR_NONDIR": "D"})
    (tmp_path / "inst.ndjson").write_text("".join(json.dumps(r) + "\n" for r in inst))
    (tmp_path / "groups.ndjson").write_text("".join(json.dumps(r) + "\n" for r in groups))
    mapping = yaml.safe_load((TOOL.parents[1] / "synthetic_cells" / "nl-antenneregister.yaml").read_text())
    mapping["crs"] = "EPSG:4326"
    (tmp_path / "mapping.yaml").write_text(yaml.safe_dump(mapping))
    (tmp_path / "profile.yaml").write_text(yaml.safe_dump({"operators": ["01", "02"], "register": {
        "operators_from_carriers": {"min_support": 3, "min_ratio": 0.5}, "power": {"valid_erp_dbw": [10, 45]}}}))

    # measurements: PLMN 001-02 is operator 1; cell c of eNB k points at 0/120/240 degrees, band 3 (EARFCN 1800)
    rows, rid = [], 0
    for k, (lat, lon) in enumerate(sites):
        for c, azi in enumerate((0, 120, 240)):
            for _ in range(30):
                d, brg = rng.uniform(200, 1500), azi + rng.uniform(-40, 40)
                la, lo = offset(lat, lon, d, brg)
                rows.append((rid, True, "d1", 1, 2, (1000 + k) * 256 + c, 1800, la, lo, 5.0,
                             -60 - 30 * math.log10(d), round(d / 78.12), "ok"))
                rid += 1
    db = tmp_path / "survey"
    db.mkdir()
    con = duckdb.connect(str(db / "survey.duckdb"))
    con.execute("CREATE TABLE lte (id BIGINT, serving BOOLEAN, dev VARCHAR, mcc INTEGER, mnc INTEGER, eci_resolved BIGINT, "
                "earfcn INTEGER, lat DOUBLE, lon DOUBLE, acc DOUBLE, rsrp DOUBLE, ta INTEGER, resolve_status VARCHAR)")
    con.executemany("INSERT INTO lte VALUES (" + ", ".join("?" * 13) + ")", rows)
    con.execute("CREATE VIEW lte_resolved AS SELECT * FROM lte")
    con.close()

    syn = {"sites": [{"id": "s0", "position": {"lat": sites[0][0], "lon": sites[0][1]}}],
           "cells": [{"id": {"mcc": "001", "mnc": "02", "eci": 777}, "site_id": "s0", "arfcn": 1850,
                      "azimuth_deg": {"value": 120.0}}]}
    (tmp_path / "syn.json").write_text(json.dumps(syn))
    subprocess.run([sys.executable, str(TOOL), "--survey-db", str(db), "--register", str(tmp_path / "inst.ndjson"),
                    "--groups", str(tmp_path / "groups.ndjson"), "--mapping", str(tmp_path / "mapping.yaml"),
                    "--profile", str(tmp_path / "profile.yaml"), "--out", str(tmp_path / "out"),
                    "--synthetic", str(tmp_path / "syn.json"), "--threads", "1", "--memory", "512MB", *extra],
                   check=True, capture_output=True)
    m = duckdb.connect()
    res = m.execute(f"SELECT enb, cell_id, inst, status, azimuth, synthetic_cell FROM '{tmp_path / 'out' / 'cell_match.parquet'}' "
                    "ORDER BY enb, cell_id").fetchall()
    return res, json.loads((tmp_path / "out" / "summary.json").read_text())


def test_match(tmp_path):
    res, summary = run_match(tmp_path)
    assert len(res) == 36
    assert all(r[3] == "matched" for r in res), [r for r in res if r[3] != "matched"]
    assert all(r[2] == f"i{r[0] - 1000}-1" for r in res)          # operator 1's installation, also on the shared mast
    assert [r[4] for r in res[:3]] == [0.0, 120.0, 240.0]
    assert [r[5] for r in res[:3]] == [None, "02-777", None]
    assert summary["plmn_operator"][0]["op"] == 1 and summary["plmn_operator"][0]["source"] == "inferred"


def test_colocated_operators(tmp_path):
    """Both operators' installations at the same position with the same bands: only the carrier separates them."""
    res, summary = run_match(tmp_path / "carrier", op0_dlat=0.0)
    assert len(res) == 36
    assert all(r[2] == f"i{r[0] - 1000}-1" for r in res), [r for r in res if r[2] != f"i{r[0] - 1000}-1"]
    assert all(r[3] == "matched" for r in res)
    assert summary["plmn_operator"][0]["op"] == 1
    res_b, _ = run_match(tmp_path / "band", op0_dlat=0.0, extra=("--match-on", "band"))
    assert not all(r[3] == "matched" for r in res_b)  # same cost for both installations: ambiguous


def test_dss_carrier(tmp_path):
    """The measured LTE carrier is registered as 5G NR only (shared carrier): it still identifies the installation."""
    res, _ = run_match(tmp_path, op0_dlat=0.0, dss_mhz=1865.0)
    assert len(res) == 36
    assert all(r[2] == f"i{r[0] - 1000}-1" and r[3] == "matched" for r in res), [r for r in res if r[3] != "matched"]
