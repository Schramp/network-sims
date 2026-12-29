"""Match measured LTE cells (survey database) to public-register antennas, and optionally to synthetic cells.

Steps (docs/components/calibration-validation.md, "Matching measured cells to register antennas"):

1. Register: installations with their antenna rows (band, azimuth, height, ERP); each installation gets an
   operator cluster from its carrier set (register.Operators, learnt from the whole register).
2. Site per eNB (ECI >> 8): candidates are register installations near the eNB's strongest measurements.
   Cost of a candidate, in metres: with enough timing advance, the median |distance - TA * 78.12 m| over the
   eNB's serving records; otherwise the median distance of its strongest records. A candidate without the
   eNB's bands pays a penalty. The best candidate wins; the margin to the runner-up is the confidence.
3. Operator per PLMN: the operator cluster of the best candidates of the PLMN's clearly matched eNBs
   (majority), unless given with --plmn-operator. Step 2 is then repeated with that operator's installations.
4. Sector per cell: circular mean bearing of the cell's strong records seen from the site, matched to the
   site's register azimuths in the cell's band (greedy, one cell per azimuth).
5. Optional: the synthetic cell on that antenna (same position within --synthetic-radius-m, same band,
   azimuth within --synthetic-az-deg).

Inputs come from configuration (register mapping, profile); nothing here is specific to one country.
Outputs (internal data, never in the repository): <out>/cell_match.parquet and .csv, <out>/summary.json.

    python match.py --survey-db db --register antennes.ndjson.gz --groups antennes_groepen.ndjson.gz \
        --mapping ../synthetic_cells/nl-antenneregister.yaml --profile ../synthetic_cells/profile-nl-lte.yaml \
        --out match [--synthetic area.truth.json] [--area lat,lon,km]
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import os
import sys
import tempfile
from pathlib import Path

import duckdb
import yaml
from pyproj import Transformer

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "synthetic_cells"))
from register import BANDS, Operators, _read_register_ndjson, earfcn_to_mhz, mhz_to_earfcn, read_groups  # noqa: E402

TA_STEP_M = 78.12  # LTE timing advance unit: 16 Ts * c / 2


def bulk_insert(con, table: str, rows: list, tmp_dir: Path) -> None:
    """Load rows through a temporary CSV: executemany inserts row by row and takes minutes for 10^5 rows."""
    tmp_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", newline="", suffix=".csv", dir=tmp_dir, delete=False) as f:
        csv.writer(f).writerows(rows)  # None -> empty field -> NULL
    try:
        con.execute(f"COPY {table} FROM '{f.name}' (HEADER false)")
    finally:
        os.unlink(f.name)


def load_register(con, a, mapping: dict, profile: dict, tmp_dir: Path) -> dict:
    everywhere = (-math.inf, -math.inf, math.inf, math.inf)
    inst = _read_register_ndjson(a.register, mapping, everywhere)
    groups, carriers = read_groups(a.groups, mapping)
    reg = profile["register"]
    lte_services = set(mapping["groups"]["lte_services"])
    # carriers shared by LTE and NR (DSS) are registered as NR only: they count as LTE carriers of the installation
    dss_services = set(mapping["groups"].get("dss_services", []))
    ops = Operators(groups, carriers, reg["operators_from_carriers"], lte_services, tuple(reg["power"]["valid_erp_dbw"]),
                    len(profile["operators"]), [r["antenna_ids"] for r in inst if r["antenna_ids"]])
    to_wgs = Transformer.from_crs(mapping["crs"], "EPSG:4326", always_xy=True)
    inst_rows, ant_rows = [], []
    for r in inst:
        ants = [x for aid in r["antenna_ids"] for x in groups.get(aid, [])]
        lte = [x for x in ants if x["service"] in lte_services or x["service"] in dss_services]
        if not lte:
            continue
        op = ops.vote(ants)
        lon, lat = to_wgs.transform(r["x"], r["y"])
        inst_rows.append((r["id"], lat, lon, op, r["small"]))
        for x in lte:
            try:
                band, _ = mhz_to_earfcn(x["mhz"])
            except ValueError:
                continue
            ant_rows.append((r["id"], band, x["mhz"], x["azimuth"], x["height"], x["power"], x["directional"],
                             x["service"] in dss_services and x["service"] not in lte_services))
    con.execute("CREATE OR REPLACE TABLE op_carrier (op INTEGER, mhz DOUBLE)")
    bulk_insert(con, "op_carrier", [(o, f) for o, fs in sorted(ops.lte_set.items()) for f in sorted(fs)], tmp_dir)
    con.execute("CREATE OR REPLACE TABLE reg_inst (inst VARCHAR, lat DOUBLE, lon DOUBLE, op INTEGER, small BOOLEAN)")
    bulk_insert(con, "reg_inst", inst_rows, tmp_dir)
    con.execute("CREATE OR REPLACE TABLE reg_ant (inst VARCHAR, band INTEGER, mhz DOUBLE, azimuth DOUBLE, "
                "height DOUBLE, erp_dbw DOUBLE, directional BOOLEAN, dss BOOLEAN)")
    bulk_insert(con, "reg_ant", ant_rows, tmp_dir)
    return {"installations_with_lte": len(inst_rows), "lte_antenna_rows": len(ant_rows),
            "dss_antenna_rows": sum(1 for x in ant_rows if x[-1]),
            "operator_lte_carriers": {str(o): sorted(v) for o, v in sorted(ops.lte_set.items())}}


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--survey-db", required=True, help="tools/survey_db output directory")
    ap.add_argument("--register", required=True, help="installations snapshot (.ndjson[.gz])")
    ap.add_argument("--groups", required=True, help="per-antenna snapshot (.ndjson[.gz])")
    ap.add_argument("--mapping", required=True)
    ap.add_argument("--profile", required=True, help="operator clustering settings (profile 'register' block)")
    ap.add_argument("--out", required=True)
    ap.add_argument("--area", help="lat,lon,km: only eNBs whose strongest measurements lie in this circle")
    ap.add_argument("--plmn-operator", action="append", default=[],
                    help="MCC-MNC=operator index (e.g. 001-01=2); default: inferred from the data")
    ap.add_argument("--max-acc", type=float, default=30.0)
    ap.add_argument("--search-km", type=float, default=3.0)
    ap.add_argument("--min-ta-records", type=int, default=20)
    ap.add_argument("--max-ta", type=int, default=200, help="timing advance above this is treated as invalid")
    ap.add_argument("--samples-per-enb", type=int, default=300)
    ap.add_argument("--max-candidates", type=int, default=15, help="nearest installations scored per eNB")
    ap.add_argument("--band-penalty-m", type=float, default=1000.0,
                    help="cost of an installation lacking all of the eNB's carriers (bands with --match-on band)")
    ap.add_argument("--match-on", choices=("carrier", "band"), default="carrier",
                    help="compare measured carriers (EARFCN -> MHz) with the register's antenna frequencies, or only bands")
    ap.add_argument("--carrier-tol-mhz", type=float, default=3.0,
                    help="a frequency belongs to an operator's register carrier within this distance")
    ap.add_argument("--max-cost-m", type=float, default=600.0, help="above: not in register")
    ap.add_argument("--min-margin-m", type=float, default=100.0, help="below: ambiguous")
    ap.add_argument("--min-sector-dist-m", type=float, default=100.0)
    ap.add_argument("--max-az-diff", type=float, default=50.0)
    ap.add_argument("--synthetic", help="synthetic cell list truth.json to link matched antennas to")
    ap.add_argument("--synthetic-radius-m", type=float, default=30.0)
    ap.add_argument("--synthetic-az-deg", type=float, default=15.0)
    ap.add_argument("--threads", type=int, default=os.cpu_count() or 1)
    ap.add_argument("--memory", default="1GB")
    a = ap.parse_args()

    out = Path(a.out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    for attr in ("register", "groups", "mapping", "profile", "synthetic"):
        if getattr(a, attr):
            setattr(a, attr, os.path.abspath(getattr(a, attr)))
    mapping = yaml.safe_load(Path(a.mapping).read_text())
    profile = yaml.safe_load(Path(a.profile).read_text())

    os.chdir(a.survey_db)  # the survey views name their Parquet files relative to the database directory
    con = duckdb.connect(str(out / "match.duckdb"))
    con.execute(f"SET threads = {a.threads}; SET memory_limit = '{a.memory}'; SET preserve_insertion_order = false")
    con.execute("ATTACH 'survey.duckdb' AS survey (READ_ONLY)")
    con.execute(f"SET temp_directory = '{out / 'tmp'}'")
    con.execute("""
        CREATE OR REPLACE MACRO hav_m(lat1, lon1, lat2, lon2) AS
          2 * 6371008.8 * asin(sqrt(pow(sin(radians(lat2 - lat1) / 2), 2)
            + cos(radians(lat1)) * cos(radians(lat2)) * pow(sin(radians(lon2 - lon1) / 2), 2)))""")
    con.execute("""
        CREATE OR REPLACE MACRO bearing(lat1, lon1, lat2, lon2) AS
          (degrees(atan2(radians(lon2 - lon1) * cos(radians(lat1)), radians(lat2 - lat1))) + 360) % 360""")
    summary: dict = {"register": load_register(con, a, mapping, profile, out / "tmp")}
    con.execute("CREATE OR REPLACE TABLE band_table (band INTEGER, n_lo INTEGER, n_hi INTEGER, f_lo DOUBLE)")
    con.executemany("INSERT INTO band_table VALUES (?, ?, ?, ?)", [(b, lo, hi, f) for b, lo, f, hi in BANDS])

    # devices whose timing advance barely varies report a constant, not a measurement
    con.execute(f"""
        CREATE OR REPLACE TABLE dev_ta AS
        SELECT dev, count(DISTINCT ta) >= 5 AS ta_ok FROM survey.lte
        WHERE serving AND ta BETWEEN 0 AND {a.max_ta} GROUP BY dev""")
    area = rec_area = ""
    if a.area:
        lat0, lon0, km = (float(v) for v in a.area.split(","))
        area = f"AND hav_m(p.lat, p.lon, {lat0}, {lon0}) <= {km * 1000}"
        # records of eNBs near the area edge reach beyond it: keep a margin of the search radius
        rec_area = f"AND hav_m(l.lat, l.lon, {lat0}, {lon0}) <= {(km + 2 * a.search_km) * 1000}"
    con.execute(f"""
        CREATE OR REPLACE TABLE rec AS
        SELECT l.mcc, l.mnc, l.eci_resolved AS eci, l.eci_resolved >> 8 AS enb, l.eci_resolved & 255 AS cell_id,
               l.earfcn, b.band, b.f_lo + 0.1 * (l.earfcn - b.n_lo) AS mhz, l.lat, l.lon, l.rsrp, l.dev,
               CASE WHEN coalesce(d.ta_ok, false) AND l.ta BETWEEN 0 AND {a.max_ta} THEN l.ta END AS ta, l.id
        FROM survey.lte_resolved l
        LEFT JOIN band_table b ON l.earfcn BETWEEN b.n_lo AND b.n_hi
        LEFT JOIN dev_ta d USING (dev)
        WHERE l.serving AND l.resolve_status = 'ok' AND l.acc <= {a.max_acc} AND l.rsrp IS NOT NULL {rec_area}""")
    # A carrier is identified by (operator, band): the operator's carrier set (register clusters) names the
    # operator of a frequency; the register often lists one representative frequency per operator and band,
    # so two measured carriers of one operator in one band both match it. Unknown frequency: the frequency.
    con.execute(f"""
        CREATE OR REPLACE TABLE carrier_key AS
        WITH f AS (SELECT DISTINCT mhz, band FROM reg_ant
                   UNION SELECT DISTINCT mhz, band FROM rec WHERE mhz IS NOT NULL)
        SELECT mhz, band, coalesce(op::VARCHAR || '-b' || band, 'f' || round(mhz, 1)) AS ckey
        FROM (SELECT f.mhz, f.band, arg_min(o.op, abs(o.mhz - f.mhz)) AS op
              FROM f LEFT JOIN op_carrier o ON abs(o.mhz - f.mhz) <= {a.carrier_tol_mhz} GROUP BY f.mhz, f.band)""")
    # rough eNB position: the strongest 5 % of its records
    con.execute("""
        CREATE OR REPLACE TABLE enb AS
        WITH q AS (SELECT mcc, mnc, enb, quantile_cont(rsrp, 0.95) AS q95, count(*) AS n,
                          list(DISTINCT k.ckey) FILTER (WHERE k.ckey IS NOT NULL) AS carriers
                   FROM rec LEFT JOIN carrier_key k USING (mhz, band) GROUP BY ALL)
        SELECT r.mcc, r.mnc, r.enb, avg(r.lat) AS lat, avg(r.lon) AS lon, any_value(q.n) AS n,
               list(DISTINCT r.band) FILTER (WHERE r.band IS NOT NULL) AS bands, any_value(q.carriers) AS carriers
        FROM rec r JOIN q USING (mcc, mnc, enb) WHERE r.rsrp >= q.q95 GROUP BY ALL""")
    if area:
        con.execute(f"DELETE FROM enb p WHERE NOT (true {area})")
    con.execute(f"""
        CREATE OR REPLACE TABLE rec_s AS
        SELECT r.* FROM (
          SELECT *, row_number() OVER (PARTITION BY mcc, mnc, enb ORDER BY (ta IS NULL), hash(id)) AS k,
                 rsrp >= quantile_cont(rsrp, 0.9) OVER (PARTITION BY mcc, mnc, enb) AS strong
          FROM rec) r JOIN enb USING (mcc, mnc, enb)
        WHERE r.k <= {a.samples_per_enb} OR r.strong""")
    dlat = a.search_km / 111.0

    frac = "carrier_frac" if a.match_on == "carrier" else "band_frac"

    def score(table: str, op_filter: str) -> None:
        con.execute(f"""
            CREATE OR REPLACE TABLE {table} AS
            WITH cand AS (
              SELECT e.mcc, e.mnc, e.enb, i.inst, i.lat AS ilat, i.lon AS ilon, i.op,
                     len(list_intersect(e.bands, ib.bands)) / greatest(len(e.bands), 1) AS band_frac,
                     len(list_intersect(e.carriers, ib.carriers)) / greatest(len(e.carriers), 1) AS carrier_frac
              FROM enb e JOIN reg_inst i
                ON i.lat BETWEEN e.lat - {dlat} AND e.lat + {dlat}
               AND i.lon BETWEEN e.lon - {dlat * 1.7} AND e.lon + {dlat * 1.7}
              JOIN (SELECT inst, list(DISTINCT band) AS bands, list(DISTINCT k.ckey) AS carriers
                    FROM reg_ant JOIN carrier_key k USING (mhz, band) GROUP BY inst) ib USING (inst)
              LEFT JOIN plmn_op po ON po.mcc = e.mcc AND po.mnc = e.mnc
              WHERE hav_m(e.lat, e.lon, i.lat, i.lon) <= {a.search_km * 1000} {op_filter}
              QUALIFY row_number() OVER (PARTITION BY e.mcc, e.mnc, e.enb
                                         ORDER BY hav_m(e.lat, e.lon, i.lat, i.lon)) <= {a.max_candidates}),
            s AS (
              SELECT c.mcc, c.mnc, c.enb, c.inst, c.op, c.band_frac, c.carrier_frac, count(r.ta) AS n_ta,
                     approx_quantile(abs(hav_m(r.lat, r.lon, c.ilat, c.ilon) - {TA_STEP_M} * r.ta), 0.5) AS ta_res_m,
                     approx_quantile(hav_m(r.lat, r.lon, c.ilat, c.ilon), 0.5) FILTER (WHERE r.strong) AS near_m
              FROM cand c JOIN rec_s r USING (mcc, mnc, enb) GROUP BY ALL)
            SELECT *, CASE WHEN n_ta >= {a.min_ta_records} THEN ta_res_m ELSE near_m END
                      + (1 - {frac}) * {a.band_penalty_m} AS cost,
                   row_number() OVER (PARTITION BY mcc, mnc, enb ORDER BY
                     CASE WHEN n_ta >= {a.min_ta_records} THEN ta_res_m ELSE near_m END
                     + (1 - {frac}) * {a.band_penalty_m}, inst) AS rk
            FROM s""")

    con.execute("CREATE OR REPLACE TABLE plmn_op (mcc INTEGER, mnc INTEGER, op INTEGER, share DOUBLE, source VARCHAR)")
    score("site_any", "")
    for spec in a.plmn_operator:
        plmn, op = spec.split("=")
        mcc, mnc = plmn.split("-")
        con.execute("INSERT INTO plmn_op VALUES (?, ?, ?, NULL, 'given')", [int(mcc), int(mnc), int(op)])
    con.execute(f"""
        INSERT INTO plmn_op
        WITH best AS (
          SELECT b.mcc, b.mnc, b.op FROM site_any b JOIN site_any s2 USING (mcc, mnc, enb)
          WHERE b.rk = 1 AND s2.rk = 2 AND b.cost <= {a.max_cost_m} AND s2.cost - b.cost >= {a.min_margin_m}
            AND b.op IS NOT NULL),
        c AS (SELECT mcc, mnc, op, count(*) AS n FROM best GROUP BY mcc, mnc, op),
        t AS (SELECT *, sum(n) OVER (PARTITION BY mcc, mnc) AS tot FROM c)
        SELECT mcc, mnc, op, n / tot, 'inferred' FROM t
        WHERE n = (SELECT max(n) FROM t t2 WHERE t2.mcc = t.mcc AND t2.mnc = t.mnc) AND tot >= 10
          -- a tie is no evidence for either operator: leave the PLMN unconstrained
          AND (SELECT count(*) FROM t t2 WHERE t2.mcc = t.mcc AND t2.mnc = t.mnc AND t2.n = t.n) = 1
          AND (mcc, mnc) NOT IN (SELECT (mcc, mnc) FROM plmn_op)""")
    score("site_op", "AND (po.op IS NULL OR i.op = po.op)")
    con.execute(f"""
        CREATE OR REPLACE TABLE site AS
        SELECT b.mcc, b.mnc, b.enb, b.inst, b.op, b.cost, b.n_ta, b.ta_res_m, b.near_m, b.band_frac, b.carrier_frac,
               s2.inst AS inst_second, s2.cost - b.cost AS margin_m,
               CASE WHEN b.cost > {a.max_cost_m} THEN 'not_in_register'
                    WHEN s2.cost - b.cost < {a.min_margin_m} THEN 'ambiguous' ELSE 'matched' END AS site_status
        FROM site_op b LEFT JOIN site_op s2 ON s2.mcc = b.mcc AND s2.mnc = b.mnc AND s2.enb = b.enb AND s2.rk = 2
        WHERE b.rk = 1""")

    # sectors: bearing of each cell's strong records from its site, against the azimuths of the site's antennas on
    # the cell's carrier (with --match-on band, or when no antenna is within the tolerance: on its band)
    cells = con.execute(f"""
        WITH r AS (
          SELECT r.mcc, r.mnc, r.eci, r.enb, r.cell_id, r.band, r.earfcn, s.inst,
                 bearing(i.lat, i.lon, r.lat, r.lon) AS brg, hav_m(i.lat, i.lon, r.lat, r.lon) AS d, r.rsrp,
                 r.rsrp >= quantile_cont(r.rsrp, 0.5) OVER (PARTITION BY r.mcc, r.mnc, r.eci) AS upper_half
          FROM rec r JOIN site s USING (mcc, mnc, enb) JOIN reg_inst i USING (inst)
          WHERE s.site_status <> 'not_in_register')
        SELECT mcc, mnc, eci, enb, cell_id, any_value(band), mode(earfcn), any_value(inst), count(*) AS n,
               (degrees(atan2(avg(sin(radians(brg))), avg(cos(radians(brg))))) + 360) % 360 AS mean_brg,
               sqrt(pow(avg(sin(radians(brg))), 2) + pow(avg(cos(radians(brg))), 2)) AS concentration
        FROM r WHERE upper_half AND d >= {a.min_sector_dist_m} GROUP BY ALL""").fetchall()
    az: dict = {}
    for inst, band, mhz, azimuth in con.execute("SELECT DISTINCT inst, band, mhz, round(azimuth) FROM reg_ant "
                                                "WHERE azimuth IS NOT NULL AND directional").fetchall():
        az.setdefault((inst, band), []).append((mhz, azimuth % 360))

    def site_azimuths(inst: str, band: int, carrier: float | None) -> set:
        rows = az.get((inst, band), [])
        if a.match_on == "carrier" and carrier is not None:
            on_carrier = {v for f, v in rows if abs(f - carrier) <= a.carrier_tol_mhz}
            if on_carrier:
                return on_carrier
        return {v for _, v in rows}

    def adiff(x: float, y: float) -> float:
        return abs((x - y + 180) % 360 - 180)

    rows, by_site = [], {}
    for c in cells:  # one group per site and carrier: each carrier has its own cell per sector
        by_site.setdefault((c[7], c[5], c[6] if a.match_on == "carrier" else None), []).append(c)
    for (inst, band, earfcn), cs in by_site.items():
        carrier = earfcn_to_mhz(earfcn) if earfcn is not None and band is not None else None
        cands = sorted(site_azimuths(inst, band, carrier))
        merged: list[float] = []  # several rows per sector (MIMO, split rows): azimuths within 10 degrees are one
        for v in cands:
            if not merged or adiff(v, merged[-1]) > 10:
                merged.append(v)
        if len(merged) > 1 and adiff(merged[0], merged[-1]) <= 10:
            merged.pop()
        pairs = sorted((adiff(c[9], v), i, j) for i, c in enumerate(cs) for j, v in enumerate(merged))
        used_c, used_a, choice = set(), set(), {}
        for dd, i, j in pairs:
            if i not in used_c and j not in used_a:
                choice[i] = (merged[j], dd)
                used_c.add(i)
                used_a.add(j)
        for i, c in enumerate(cs):
            azv, dd = choice.get(i, (None, None))
            status = "matched" if azv is not None and dd <= a.max_az_diff else (
                "no_band_antenna" if not merged else "sector_mismatch")
            rows.append((*c, azv, dd, status))
    con.execute("""CREATE OR REPLACE TABLE sector (mcc INTEGER, mnc INTEGER, eci BIGINT, enb BIGINT, cell_id BIGINT,
                   band INTEGER, earfcn INTEGER, inst VARCHAR, n BIGINT, mean_bearing DOUBLE, concentration DOUBLE,
                   azimuth DOUBLE, az_diff DOUBLE, sector_status VARCHAR)""")
    if rows:
        bulk_insert(con, "sector", rows, out / "tmp")

    syn = ""
    if a.synthetic:
        t = json.loads(Path(a.synthetic).read_text())
        pos = {s["id"]: (s["position"]["lat"], s["position"]["lon"]) for s in t["sites"]}
        con.execute("CREATE OR REPLACE TABLE syn (syn_mcc VARCHAR, syn_mnc VARCHAR, syn_eci BIGINT, lat DOUBLE, "
                    "lon DOUBLE, band INTEGER, azimuth DOUBLE)")
        band_of = {}
        for b, lo, _, hi in BANDS:
            band_of[(lo, hi)] = b
        def band(n):
            return next((b for (lo, hi), b in band_of.items() if lo <= n <= hi), None)
        bulk_insert(con, "syn", [
            (c["id"]["mcc"], c["id"]["mnc"], c["id"]["eci"], *pos[c["site_id"]], band(c["arfcn"]),
             c["azimuth_deg"]["value"] if isinstance(c.get("azimuth_deg"), dict) else c.get("azimuth_deg"))
            for c in t["cells"]], out / "tmp")
        syn = f"""
          , (SELECT arg_min(y.syn_mnc || '-' || y.syn_eci, hav_m(i.lat, i.lon, y.lat, y.lon)) FROM syn y
             WHERE y.band = c.band AND hav_m(i.lat, i.lon, y.lat, y.lon) <= {a.synthetic_radius_m}
               AND abs((y.azimuth - c.azimuth + 180 + 360) % 360 - 180) <= {a.synthetic_az_deg}) AS synthetic_cell"""
    con.execute(f"""
        CREATE OR REPLACE TABLE cell_match AS
        SELECT c.mcc, c.mnc, c.eci, c.enb, c.cell_id, c.earfcn, c.band, c.n, s.inst, i.lat AS site_lat, i.lon AS site_lon,
               s.op, s.cost AS site_cost_m, s.margin_m, s.n_ta, s.carrier_frac, s.site_status, c.mean_bearing, c.concentration,
               c.azimuth, c.az_diff, c.sector_status,
               CASE WHEN s.site_status = 'matched' AND c.sector_status = 'matched' THEN 'matched'
                    WHEN s.site_status = 'not_in_register' THEN 'not_in_register' ELSE 'ambiguous' END AS status
               {syn}
        FROM sector c JOIN site s USING (mcc, mnc, enb) JOIN reg_inst i ON i.inst = s.inst""")
    con.execute(f"COPY cell_match TO '{out / 'cell_match.parquet'}' (FORMAT parquet)")
    con.execute(f"COPY cell_match TO '{out / 'cell_match.csv'}' (HEADER)")
    q = lambda sql: [dict(zip([d[0] for d in con.description], r)) for r in con.execute(sql).fetchall()]
    summary["plmn_operator"] = q("SELECT * FROM plmn_op ORDER BY mcc, mnc")
    summary["sites"] = q("SELECT mcc, mnc, site_status, count(*) AS enbs, round(median(cost)) AS median_cost_m "
                         "FROM site GROUP BY ALL ORDER BY mcc, mnc, site_status")
    summary["cells"] = q("SELECT mcc, mnc, status, count(*) AS cells FROM cell_match GROUP BY ALL ORDER BY mcc, mnc, status")
    summary["ta_residual_m"] = q(f"""
        SELECT r.mcc, r.mnc, quantile_cont(hav_m(r.lat, r.lon, i.lat, i.lon) - {TA_STEP_M} * r.ta, [0.1, 0.5, 0.9]) AS q,
               count(*) AS n
        FROM rec_s r JOIN site s USING (mcc, mnc, enb) JOIN reg_inst i USING (inst)
        WHERE s.site_status = 'matched' AND r.ta IS NOT NULL GROUP BY ALL ORDER BY n DESC LIMIT 10""")
    (out / "summary.json").write_text(json.dumps(summary, indent=1, default=str))
    print(json.dumps({k: v for k, v in summary.items() if k != "register"}, indent=1, default=str))


if __name__ == "__main__":
    main()
