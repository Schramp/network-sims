"""Load a Network Survey NDJSON export into DuckDB + Parquet, and vote cell identities.

The export is read once per message type (streaming, ignore_errors so a file that is still being
appended to can be read; the last, partial line is skipped). The source file is only read.

Outputs in --out:
  lte.parquet       one row per LteRecord (serving and neighbour); device and mission ids are salted
                    hashes; neighbours inherit MCC/MNC from the serving record of their measurement group
  devices.parquet   device hash, model, app versions, first/last time (from DeviceStatus)
  survey.duckdb     views over the Parquet files plus voted tables:
    cell_votes      per (mcc, mnc, eci): observations per (earfcn, pci) in serving records
    cell            per (mcc, mnc, eci): majority (earfcn, pci), its share, devices, days
    serving_flagged serving records with stale_identity = record (earfcn, pci) differs from the ECI's majority
    cluster         per ECI: median position of its clean serving records, p90 extent, second-channel support
    lte_resolved    every LTE record with eci_resolved = ECI of the nearest cluster on its (mcc, mnc, earfcn, pci)
                    and resolve_status ok | ambiguous | far (file resolved.parquet)
    resolve_summary, reassigned_by_model (rate of serving records whose ECI was replaced, per model and month)
    stale_by_model  stale rate per device model and app version

Why: some devices (seen on one phone model) report the ECI of a previous cell together with the radio
channel (EARFCN, PCI) of the current one. A real cell has exactly one (EARFCN, PCI), so the majority
over many records and devices identifies it; minority pairs are stale reports.

    python build_db.py --input networksurvey.json --out db_dir [--salt-file salt] [--threads 8] [--memory 8GB]
"""
from __future__ import annotations

import argparse
import os
import pathlib
import secrets

import duckdb

LTE_COLS = """
    version,
    substr(md5(getvariable('salt') || (data->>'$.deviceSerialNumber')), 1, 12) AS dev,
    substr(md5(getvariable('salt') || (data->>'$.missionId')), 1, 12) AS mission,
    try_cast(data->>'$.deviceTime' AS TIMESTAMPTZ) AS t,
    try_cast(data->>'$.recordNumber' AS BIGINT) AS rec,
    try_cast(data->>'$.groupNumber' AS BIGINT) AS grp,
    try_cast(data->>'$.latitude' AS DOUBLE) AS lat,
    try_cast(data->>'$.longitude' AS DOUBLE) AS lon,
    try_cast(data->>'$.altitude' AS DOUBLE) AS alt,
    try_cast(data->>'$.accuracy' AS DOUBLE) AS acc,
    try_cast(data->>'$.locationAge' AS DOUBLE) AS loc_age_ms,
    try_cast(data->>'$.speed' AS DOUBLE) AS speed,
    coalesce(try_cast(data->>'$.servingCell' AS BOOLEAN), false) AS serving,
    data->>'$.connectionStatus' AS conn,
    try_cast(data->>'$.mcc' AS INTEGER) AS mcc_raw,
    try_cast(data->>'$.mnc' AS INTEGER) AS mnc_raw,
    try_cast(data->>'$.tac' AS INTEGER) AS tac,
    try_cast(data->>'$.eci' AS BIGINT) AS eci,
    try_cast(data->>'$.earfcn' AS INTEGER) AS earfcn,
    try_cast(data->>'$.pci' AS INTEGER) AS pci,
    try_cast(data->>'$.rsrp' AS DOUBLE) AS rsrp,
    try_cast(data->>'$.rsrq' AS DOUBLE) AS rsrq,
    try_cast(data->>'$.ta' AS INTEGER) AS ta,
    data->>'$.lteBandwidth' AS lte_bw,
    data->>'$.provider' AS provider,
    try_cast(data->>'$.slot' AS INTEGER) AS slot,
    try_cast(data->>'$.signalStrength' AS DOUBLE) AS signal_strength
"""


def read_type(path: str, message_type: str) -> str:
    return (f"(SELECT * FROM read_json('{path}', format='newline_delimited', ignore_errors=true, "
            f"maximum_object_size=1048576, columns={{'version': 'VARCHAR', 'messageType': 'VARCHAR', 'data': 'JSON'}}) "
            f"WHERE messageType = '{message_type}')")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--input", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--salt-file", help="file holding the hashing salt (created if absent, mode 600)")
    ap.add_argument("--threads", type=int, default=os.cpu_count() or 1)
    ap.add_argument("--memory", default="4GB")
    ap.add_argument("--skip-load", action="store_true", help="only rebuild the voted and resolved tables")
    ap.add_argument("--max-acc", type=float, default=50.0, help="GPS accuracy (m) for records that define clusters")
    ap.add_argument("--max-km", type=float, default=10.0, help="maximum record-to-cluster distance for a resolution")
    ap.add_argument("--ambiguity-ratio", type=float, default=2.0,
                    help="ambiguous when the second-nearest cluster on the channel is closer than ratio*d1 + margin")
    ap.add_argument("--ambiguity-margin-m", type=float, default=500.0)
    a = ap.parse_args()

    out = pathlib.Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    salt = "network-sims"
    if a.salt_file:
        sf = pathlib.Path(a.salt_file)
        if not sf.exists():
            sf.write_text(secrets.token_hex(16))
            sf.chmod(0o600)
        salt = sf.read_text().strip()

    con = duckdb.connect(str(out / "survey.duckdb"))
    con.execute(f"SET threads = {a.threads}; SET memory_limit = '{a.memory}'; SET preserve_insertion_order = false;")
    con.execute(f"SET temp_directory = '{out / 'tmp'}'")
    con.execute("SET VARIABLE salt = ?", [salt])
    lte, dev = out / "lte.parquet", out / "devices.parquet"
    if not a.skip_load:
        con.execute(f"COPY (SELECT {LTE_COLS} FROM {read_type(a.input, 'LteRecord')}) TO '{out / 'lte_raw.parquet'}' "
                    "(FORMAT parquet, COMPRESSION zstd, ROW_GROUP_SIZE 500000)")
        # neighbours inherit MCC/MNC from the serving record of their group (same device, mission, group)
        con.execute(f"""
            COPY (
              WITH g AS (
                SELECT dev, mission, grp, any_value(mcc_raw) AS mcc, any_value(mnc_raw) AS mnc
                FROM '{out / 'lte_raw.parquet'}' WHERE serving AND mcc_raw IS NOT NULL GROUP BY ALL)
              SELECT r.* EXCLUDE (mcc_raw, mnc_raw), coalesce(r.mcc_raw, g.mcc) AS mcc, coalesce(r.mnc_raw, g.mnc) AS mnc
              FROM '{out / 'lte_raw.parquet'}' r LEFT JOIN g USING (dev, mission, grp)
            ) TO '{lte}' (FORMAT parquet, COMPRESSION zstd, ROW_GROUP_SIZE 500000)""")
        (out / "lte_raw.parquet").unlink()
        con.execute(f"""
            COPY (
              SELECT substr(md5(getvariable('salt') || (data->>'$.deviceSerialNumber')), 1, 12) AS dev,
                     data->>'$.deviceModel' AS model, data->>'$.appVersion' AS app_version, version,
                     min(try_cast(data->>'$.deviceTime' AS TIMESTAMPTZ)) AS first_t,
                     max(try_cast(data->>'$.deviceTime' AS TIMESTAMPTZ)) AS last_t, count(*) AS n
              FROM {read_type(a.input, 'DeviceStatus')} GROUP BY ALL
            ) TO '{dev}' (FORMAT parquet)""")

    # id = row position in lte.parquet (stable while the file is not rebuilt)
    con.execute(f"CREATE OR REPLACE VIEW lte AS SELECT file_row_number AS id, * EXCLUDE (file_row_number) "
                f"FROM read_parquet('{lte}', file_row_number = true)")
    con.execute(f"CREATE OR REPLACE VIEW devices AS SELECT * FROM '{dev}'")
    con.execute("""
        CREATE OR REPLACE VIEW device_model AS
        SELECT dev, arg_max(model, n) AS model FROM devices GROUP BY dev""")
    con.execute("""
        CREATE OR REPLACE TABLE cell_votes AS
        SELECT mcc, mnc, eci, earfcn, pci, count(*) AS n, count(DISTINCT dev) AS devices,
               count(DISTINCT date_trunc('day', t)) AS days
        FROM lte WHERE serving AND eci IS NOT NULL AND eci > 0 AND eci < 268435455 AND earfcn IS NOT NULL AND pci IS NOT NULL
        GROUP BY ALL""")
    con.execute("""
        CREATE OR REPLACE TABLE cell AS
        SELECT mcc, mnc, eci, eci >> 8 AS enb, eci & 255 AS cell_id,
               arg_max(earfcn, n) AS earfcn, arg_max(pci, n) AS pci,
               max(n) AS n_major, sum(n) AS n_total, max(n) / sum(n) AS share,
               arg_max(devices, n) AS devices, arg_max(days, n) AS days, count(*) AS n_pairs
        FROM cell_votes GROUP BY mcc, mnc, eci""")
    con.execute("""
        CREATE OR REPLACE VIEW serving_flagged AS
        SELECT l.*, (l.earfcn <> c.earfcn OR l.pci <> c.pci) AS stale_identity, c.share AS identity_share
        FROM lte l JOIN cell c USING (mcc, mnc, eci) WHERE l.serving""")
    con.execute("""
        CREATE OR REPLACE TABLE stale_by_model AS
        SELECT coalesce(m.model, '?') AS model, count(DISTINCT s.dev) AS devices, count(*) AS serving_records,
               avg(CASE WHEN stale_identity THEN 1.0 ELSE 0.0 END) AS stale_rate
        FROM serving_flagged s LEFT JOIN device_model m USING (dev) GROUP BY ALL ORDER BY serving_records DESC""")
    resolve(con, out, a)
    for q in ("SELECT count(*) AS lte_rows, count(*) FILTER (WHERE serving) AS serving FROM lte",
              "SELECT count(*) AS cells, count(*) FILTER (WHERE share < 0.9) AS ambiguous FROM cell",
              "SELECT * FROM stale_by_model",
              "SELECT count(*) AS clusters, count(*) FILTER (WHERE p90_m > 5000) AS wide, "
              "count(*) FILTER (WHERE second_pair_devices >= 2) AS second_pair_multi_device FROM cluster",
              "SELECT * FROM resolve_summary",
              "SELECT * FROM reassigned_by_model"):
        print(con.sql(q))


def resolve(con: duckdb.DuckDBPyConnection, out: pathlib.Path, a: argparse.Namespace) -> None:
    """Step 2: a location cluster per ECI from its clean serving records (majority channel, not stale,
    accurate GPS). Step 3: every record (serving, stale or neighbour) gets the ECI of the nearest cluster on
    its own (MCC, MNC, EARFCN, PCI). PCIs repeat every few km, hence nearest rather than any.

    resolve_status: ok (unique nearest within max_km), ambiguous (another cluster on the channel nearly as
    close), far (nearest beyond max_km), NULL (no cluster on the channel or no position).
    """
    con.execute("""
        CREATE OR REPLACE MACRO hav_m(lat1, lon1, lat2, lon2) AS
          2 * 6371008.8 * asin(sqrt(pow(sin(radians(lat2 - lat1) / 2), 2)
            + cos(radians(lat1)) * cos(radians(lat2)) * pow(sin(radians(lon2 - lon1) / 2), 2)))""")
    con.execute(f"""
        CREATE OR REPLACE TABLE cluster AS
        WITH clean AS (
          SELECT * FROM serving_flagged
          WHERE NOT stale_identity AND lat IS NOT NULL AND lon IS NOT NULL AND acc <= {a.max_acc}),
        c AS (
          SELECT mcc, mnc, eci, any_value(earfcn) AS earfcn, any_value(pci) AS pci, any_value(identity_share) AS share,
                 median(lat) AS lat, median(lon) AS lon, count(*) AS n, count(DISTINCT dev) AS devices,
                 min(t) AS first_t, max(t) AS last_t
          FROM clean GROUP BY mcc, mnc, eci),
        ext AS (
          SELECT k.mcc, k.mnc, k.eci, quantile_cont(hav_m(r.lat, r.lon, k.lat, k.lon), 0.9) AS p90_m
          FROM clean r JOIN c k USING (mcc, mnc, eci) GROUP BY ALL),
        second AS (  -- a second channel seen by several devices hints at a re-planned PCI, not a stale report
          SELECT v.mcc, v.mnc, v.eci, max(v.devices) AS second_pair_devices
          FROM cell_votes v JOIN cell c USING (mcc, mnc, eci)
          WHERE v.earfcn <> c.earfcn OR v.pci <> c.pci GROUP BY ALL)
        SELECT c.*, ext.p90_m, coalesce(second.second_pair_devices, 0) AS second_pair_devices
        FROM c JOIN ext USING (mcc, mnc, eci) LEFT JOIN second USING (mcc, mnc, eci)""")
    res = out / "resolved.parquet"
    con.execute(f"""
        COPY (
          WITH d AS (
            SELECT r.id, k.eci, k.share, hav_m(r.lat, r.lon, k.lat, k.lon) AS dist
            FROM lte r JOIN cluster k USING (mcc, mnc, earfcn, pci)
            WHERE r.lat IS NOT NULL AND r.lon IS NOT NULL),
          g AS (
            SELECT id, arg_min(eci, dist, 2) AS ecis, min(dist, 2) AS dists, arg_min(share, dist) AS cluster_share,
                   count(*) AS n_candidates
            FROM d GROUP BY id)
          SELECT id, ecis[1] AS eci_nearest, dists[1] AS dist_m,
                 CASE WHEN len(dists) > 1 THEN dists[2] END AS second_m, ecis[2] AS eci_second,
                 cluster_share, n_candidates,
                 CASE WHEN dists[1] > {a.max_km * 1000} THEN 'far'
                      WHEN len(dists) > 1 AND dists[2] < {a.ambiguity_ratio} * dists[1] + {a.ambiguity_margin_m}
                        THEN 'ambiguous'
                      ELSE 'ok' END AS resolve_status
          FROM g
        ) TO '{res}' (FORMAT parquet, COMPRESSION zstd)""")
    con.execute(f"""
        CREATE OR REPLACE VIEW lte_resolved AS
        SELECT l.*, r.eci_nearest, r.dist_m, r.second_m, r.eci_second, r.cluster_share, r.n_candidates,
               r.resolve_status, CASE WHEN r.resolve_status = 'ok' THEN r.eci_nearest END AS eci_resolved
        FROM lte l LEFT JOIN '{res}' r USING (id)""")
    con.execute("""
        CREATE OR REPLACE TABLE resolve_summary AS
        SELECT serving, coalesce(resolve_status, 'unresolved') AS status, count(*) AS records
        FROM lte_resolved GROUP BY ALL ORDER BY serving DESC, status""")
    con.execute("""
        CREATE OR REPLACE TABLE reassigned_by_model AS
        SELECT coalesce(m.model, '?') AS model, date_trunc('month', l.t) AS month, count(*) AS serving_resolved,
               avg(CASE WHEN l.eci_resolved <> l.eci THEN 1.0 ELSE 0.0 END) AS reassigned_rate
        FROM lte_resolved l LEFT JOIN device_model m USING (dev)
        WHERE l.serving AND l.eci_resolved IS NOT NULL GROUP BY ALL ORDER BY model, month""")


if __name__ == "__main__":
    main()
