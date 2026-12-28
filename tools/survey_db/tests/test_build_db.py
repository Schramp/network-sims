"""build_db on synthetic records: stale identities, MCC/MNC inheritance, partial last line."""
import json
import subprocess
import sys
from pathlib import Path

import duckdb

TOOL = Path(__file__).resolve().parents[1] / "build_db.py"


def lte(dev, grp, eci, earfcn, pci, serving, t):
    d = {"deviceSerialNumber": dev, "missionId": "m1", "deviceTime": t, "recordNumber": 1, "groupNumber": grp,
         "latitude": 52.0, "longitude": 4.3, "accuracy": 5, "earfcn": earfcn, "pci": pci, "rsrp": -90.0, "rsrq": -10.0,
         "servingCell": serving}
    if serving:
        d.update({"mcc": 1, "mnc": 1, "eci": eci, "tac": 1, "ta": 3})
    return {"version": "2.7.0", "messageType": "LteRecord", "data": d}


def test_votes_and_inheritance(tmp_path):
    recs = [lte("A", i, 1000, 6300, 115, True, f"2026-01-01T10:00:{i:02d}+01:00") for i in range(20)]
    recs += [lte("B", 100 + i, 1000, 1500, 409, True, f"2026-01-02T10:00:{i:02d}+01:00") for i in range(3)]  # stale
    recs.append(lte("A", 5, None, 1500, 409, False, "2026-01-01T10:00:05+01:00"))
    for dev, model in (("A", "Model A"), ("B", "Model B")):
        recs.append({"version": "2.7.0", "messageType": "DeviceStatus",
                     "data": {"deviceSerialNumber": dev, "deviceModel": model, "appVersion": "2.0",
                              "deviceTime": "2026-01-01T10:00:00+01:00"}})
    src = tmp_path / "s.ndjson"
    src.write_text("".join(json.dumps(r) + "\n" for r in recs) + '{"version": "2.7.0", "messageType": "LteRe')
    subprocess.run([sys.executable, str(TOOL), "--input", str(src), "--out", str(tmp_path / "db"), "--threads", "1",
                    "--memory", "512MB"], check=True, capture_output=True)
    con = duckdb.connect(str(tmp_path / "db" / "survey.duckdb"))
    assert con.execute("SELECT count(*) FROM lte").fetchone()[0] == 24
    assert con.execute("SELECT mcc, mnc FROM lte WHERE NOT serving").fetchone() == (1, 1)
    assert con.execute("SELECT earfcn, pci, round(share, 3) FROM cell WHERE eci = 1000").fetchone() == (6300, 115, round(20 / 23, 3))
    rates = dict(con.execute("SELECT model, stale_rate FROM stale_by_model").fetchall())
    assert rates == {"Model A": 0.0, "Model B": 1.0}
