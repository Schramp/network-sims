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
    ap.add_argument("--skip-load", action="store_true", help="only rebuild the voted tables")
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

    con.execute(f"CREATE OR REPLACE VIEW lte AS SELECT * FROM '{lte}'")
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
    for q in ("SELECT count(*) AS lte_rows, count(*) FILTER (WHERE serving) AS serving FROM lte",
              "SELECT count(*) AS cells, count(*) FILTER (WHERE share < 0.9) AS ambiguous FROM cell",
              "SELECT * FROM stale_by_model"):
        print(con.sql(q))


if __name__ == "__main__":
    main()
