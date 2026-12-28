"""build_db on synthetic records: episode vote, stale identities, MCC/MNC inheritance, ECI resolution."""
import json
import subprocess
import sys
from pathlib import Path

import duckdb

TOOL = Path(__file__).resolve().parents[1] / "build_db.py"


def lte(dev, mission, grp, eci, earfcn, pci, serving, sec, lat=52.0, month=1, mnc=1, slot=0, lon=4.3):
    d = {"deviceSerialNumber": dev, "missionId": mission, "slot": slot,
         "deviceTime": f"2026-{month:02d}-01T10:{sec // 60:02d}:{sec % 60:02d}+01:00",
         "recordNumber": grp, "groupNumber": grp, "latitude": lat, "longitude": lon, "accuracy": 5, "earfcn": earfcn,
         "pci": pci, "rsrp": -90.0, "rsrq": -10.0, "servingCell": serving}
    if serving:
        d.update({"mcc": 1, "mnc": mnc, "eci": eci, "tac": 1, "ta": 3})
    return {"version": "2.7.0", "messageType": "LteRecord", "data": d}


def test_votes_and_resolution(tmp_path, monkeypatch):
    recs = []
    # device A: cell 1000 on 6300/115 in three missions (three episodes, two records each)
    for m in range(3):
        recs += [lte("A", f"a{m}", m * 10 + i, 1000, 6300, 115, True, m * 10 + i) for i in range(2)]
    # device B: on 1000 once, then moves to the cell on 1500/409 but keeps reporting ECI 1000 for 20 records
    recs.append(lte("B", "b0", 0, 1000, 6300, 115, True, 0))
    recs += [lte("B", "b0", 1 + i, 1000, 1500, 409, True, 1 + i) for i in range(20)]
    # cell 3000 is the real owner of 1500/409 (two episodes); 2000 reuses 6300/115 22 km north
    for m in range(2):
        recs += [lte("A", f"c{m}", i, 3000, 1500, 409, True, i) for i in range(3)]
    recs += [lte("A", "d0", i, 2000, 6300, 115, True, i, lat=52.2) for i in range(3)]
    # cell 4000 re-planned from PCI 200 (January) to 201 (March)
    recs += [lte("A", f"e{m}", i, 4000, 6400, 200 if m == 1 else 201, True, i, month=m, lat=52.4) for m in (1, 3)
             for i in range(2)]
    # device C: dual SIM, two subscriptions interleaved in one mission; each holds its ECI (one episode each)
    for i in range(10):
        recs.append(lte("C", "f0", 2 * i, 1000, 6300, 115, True, 2 * i))
        recs.append(lte("C", "f0", 2 * i + 1, 9000, 300, 5, True, 2 * i, mnc=2, slot=1))
    # device G: ghost identity, ECI 5000 once reported with 1000's channel at 1000's location (one episode)
    recs.append(lte("G", "g0", 0, 5000, 6300, 115, True, 0))
    # device T: train, GPS frozen at 52.3/4.6 for 90 s while the serving channel changes four times
    recs += [lte("T", "t0", i, 7000 + i // 2, 6300, 300 + i // 2, True, 10 * i, lat=52.3, lon=4.6) for i in range(10)]
    recs.append(lte("T", "t0", 9, None, 6300, 115, False, 90, lat=52.3, lon=4.6))
    # the same cells measured with a live fix along the track, 5.5 to 28 km from the frozen point
    for k in range(5):
        recs += [lte("A", f"track{k}", i, 7000 + k, 6300, 300 + k, True, i, lat=52.35 + 0.05 * k, lon=4.6)
                 for i in range(3)]
    recs.append(lte("A", "a0", 0, None, 1500, 409, False, 0))               # neighbour, inherits MCC/MNC
    recs.append(lte("A", "d0", 0, None, 6300, 115, False, 0, lat=52.19))    # neighbour near 2000
    for dev, model in (("A", "Model A"), ("B", "Model B")):
        recs.append({"version": "2.7.0", "messageType": "DeviceStatus",
                     "data": {"deviceSerialNumber": dev, "deviceModel": model, "appVersion": "2.0",
                              "deviceTime": "2026-01-01T10:00:00+01:00"}})
    src = tmp_path / "s.ndjson"
    src.write_text("".join(json.dumps(r) + "\n" for r in recs) + '{"version": "2.7.0", "messageType": "LteRe')
    subprocess.run([sys.executable, str(TOOL), "--input", str(src), "--out", str(tmp_path / "db"), "--threads", "1",
                    "--memory", "512MB", "--dominance", "4"], check=True, capture_output=True)
    monkeypatch.chdir(tmp_path / "db")  # views name their Parquet files relative to the database directory
    con = duckdb.connect("survey.duckdb")
    assert con.execute("SELECT count(*) FROM lte").fetchone()[0] == 89
    assert con.execute("SELECT DISTINCT mcc, mnc FROM lte WHERE NOT serving").fetchall() == [(1, 1)]
    # by records the stale pair (20) would win over the real one (7); by episodes the real one wins 4 to 0
    assert con.execute("SELECT earfcn, pci, share FROM cell_identity WHERE eci = 1000").fetchall() == [(6300, 115, 1.0)]
    assert con.execute("SELECT pci, month(valid_from), month(valid_to) FROM cell_identity WHERE eci = 4000 "
                       "ORDER BY pci").fetchall() == [(200, 1, 2), (201, 3, 4)]
    ep = dict(con.execute("SELECT eci, sum(episodes_raw)::int FROM cell_votes WHERE eci IN (1000, 9000) GROUP BY eci").fetchall())
    assert ep == {1000: 5, 9000: 1}  # A three, B one, C one; not one per interleaved record
    # B's month is mostly stale: it votes with the small weight in pass 2
    assert con.execute("SELECT weight FROM dev_month_trust WHERE dev = (SELECT dev FROM device_model "
                       "WHERE model = 'Model B')").fetchall() == [(0.05,)]
    rates = dict(con.execute("SELECT model, round(stale_rate, 3) FROM stale_by_model").fetchall())
    assert rates == {"Model A": 0.0, "Model B": round(20 / 21, 3), "?": 0.0}
    # the ghost cluster (1 episode) loses to 1000 (5 episodes, dominance 4): its record resolves to 1000
    assert con.execute("SELECT eci_resolved, resolve_status FROM lte_resolved WHERE eci = 5000").fetchall() == [(1000, "ok")]
    # the stale records resolve to the channel's owner; neighbours resolve by channel and nearest cluster
    b = con.execute("SELECT eci_resolved, count(*) FROM lte_resolved WHERE serving AND dev = "
                    "(SELECT dev FROM device_model WHERE model = 'Model B') GROUP BY ALL ORDER BY 1").fetchall()
    assert b == [(1000, 1), (3000, 20)]
    t = con.execute("SELECT DISTINCT resolve_status FROM lte_resolved WHERE lat = 52.3").fetchall()
    assert t == [("gps_stale",)]
    assert con.execute("SELECT count(*) FROM cluster WHERE lat = 52.3").fetchone()[0] == 0
    nb = dict(con.execute("SELECT lat, eci_resolved FROM lte_resolved WHERE NOT serving AND lat <> 52.3").fetchall())
    assert nb == {52.0: 3000, 52.19: 2000}
