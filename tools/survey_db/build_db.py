"""Load a Network Survey NDJSON export into DuckDB + Parquet, and vote cell identities.

The export is read once per message type (streaming, ignore_errors so a file that is still being
appended to can be read; the last, partial line is skipped). The source file is only read.

Outputs in --out:
  lte.parquet       one row per LteRecord (serving and neighbour); device and mission ids are salted
                    hashes; neighbours inherit MCC/MNC from the serving record of their measurement group
  devices.parquet   device hash, model, app versions, first/last time (from DeviceStatus)
  survey.duckdb     views over the Parquet files plus voted tables:
    cell_votes      per (mcc, mnc, eci, earfcn, pci, month): records and episodes (runs of one ECI per subscription),
                    episodes weighted by dev_month_trust (pass-1 stale rate per device and month)
    cell_identity   valid (eci, earfcn, pci) with validity period (PCIs get re-planned)
    cell            per (mcc, mnc, eci): number of identities, latest (earfcn, pci)
    serving_flagged serving records with stale_identity = (eci, earfcn, pci) is no valid identity at the record's time
    cluster         per identity: median position of its clean serving records, p90 extent, validity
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
    ap.add_argument("--min-episodes", type=int, default=1, help="episodes for a valid identity in a month")
    ap.add_argument("--min-share", type=float, default=0.2, help="share of the ECI's episodes in a month")
    ap.add_argument("--max-stale", type=float, default=0.05,
                    help="pass-1 stale rate above which a device-month votes with --untrusted-weight")
    ap.add_argument("--untrusted-weight", type=float, default=0.05)
    ap.add_argument("--slack-days", type=int, default=31, help="identity validity slack when resolving records")
    ap.add_argument("--max-loc-age-s", type=float, default=30.0, help="locationAge above which a fix is stale")
    ap.add_argument("--stale-run-s", type=float, default=60.0,
                    help="identical coordinates for longer than this while the channel changes = stale GPS")
    ap.add_argument("--stale-run-channels", type=int, default=3)
    ap.add_argument("--stale-run-km", type=float, default=3.0,
                    help="a frozen run is stale when one of its serving cells' clusters is farther than this")
    ap.add_argument("--max-km", type=float, default=10.0, help="maximum record-to-cluster distance for a resolution")
    ap.add_argument("--ambiguity-ratio", type=float, default=2.0,
                    help="ambiguous when the second-nearest cluster on the channel is closer than ratio*d1 + margin")
    ap.add_argument("--ambiguity-margin-m", type=float, default=500.0)
    ap.add_argument("--dominance", type=float, default=10.0,
                    help="episode ratio for the winner among near candidates to count as resolved")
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

    # Views name the Parquet files relative to the database directory, so a copied database works
    # anywhere: query it with that directory as the working directory.
    a.input = os.path.abspath(a.input)
    out = out.resolve()
    os.chdir(out)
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
                f"FROM read_parquet('{lte.name}', file_row_number = true)")
    con.execute(f"CREATE OR REPLACE VIEW devices AS SELECT * FROM '{dev.name}'")
    con.execute("""
        CREATE OR REPLACE VIEW device_model AS
        SELECT dev, arg_max(model, n) AS model FROM devices GROUP BY dev""")
    con.execute("""
        CREATE OR REPLACE TABLE cell_votes_dev AS
        -- An episode starts where the serving ECI of one subscription (device, mission, SIM slot, PLMN) changes,
        -- or its mission starts. A stale ECI is held after a cell change and refreshed late, so the channel at
        -- the ECI change belongs to the new cell; counting episodes rather than records also keeps hours at one
        -- spot from outvoting everything else. Votes are per month: operators re-plan PCIs.
        WITH s AS (
          SELECT dev, mission, t, mcc, mnc, eci, earfcn, pci,
                 eci IS DISTINCT FROM lag(eci) OVER (PARTITION BY dev, mission, coalesce(slot, -1), mcc, mnc
                                                     ORDER BY t, rec) AS run_start
          FROM lte WHERE serving AND eci IS NOT NULL AND eci > 0 AND eci < 268435455
                         AND earfcn IS NOT NULL AND pci IS NOT NULL AND t IS NOT NULL)
        SELECT mcc, mnc, eci, earfcn, pci, date_trunc('month', t) AS month, dev, count(*) AS n,
               count(*) FILTER (WHERE run_start) AS episodes
        FROM s GROUP BY ALL""")
    # Pass 1 votes with all devices; a device-month whose serving records are often stale under pass 1 (a
    # modem that ghosts ECIs during fast handovers) then votes with a small weight in pass 2.
    con.execute("CREATE OR REPLACE TABLE dev_month_trust (dev VARCHAR, month TIMESTAMPTZ, stale_rate DOUBLE, "
                "weight DOUBLE)")
    for pass_ in (1, 2):
        con.execute("""
            CREATE OR REPLACE TABLE cell_votes AS
            SELECT v.mcc, v.mnc, v.eci, v.earfcn, v.pci, v.month, sum(v.n) AS n, sum(v.episodes) AS episodes_raw,
                   sum(v.episodes * coalesce(w.weight, 1.0))::DOUBLE AS episodes, count(DISTINCT v.dev) AS devices
            FROM cell_votes_dev v LEFT JOIN dev_month_trust w USING (dev, month) GROUP BY ALL""")
        con.execute(f"""
            CREATE OR REPLACE TABLE cell_identity AS
            -- (eci, earfcn, pci) is a valid identity in a month when it holds at least min_share of the ECI's
            -- (weighted) episodes that month; valid_from/valid_to span its first to last valid month
            WITH m AS (SELECT *, sum(episodes) OVER (PARTITION BY mcc, mnc, eci, month) AS ep_month FROM cell_votes),
            v AS (SELECT * FROM m WHERE episodes_raw >= {a.min_episodes} AND episodes > 0
                                    AND episodes >= {a.min_share} * ep_month)
            SELECT mcc, mnc, eci, eci >> 8 AS enb, eci & 255 AS cell_id, earfcn, pci,
                   min(month) AS valid_from, max(month) + INTERVAL 1 MONTH AS valid_to, count(*) AS months,
                   sum(episodes) AS episodes, sum(episodes_raw) AS episodes_raw, sum(n) AS n,
                   sum(episodes) / sum(ep_month) AS share, max(devices) AS devices
            FROM v GROUP BY mcc, mnc, eci, earfcn, pci""")
        con.execute("""
            CREATE OR REPLACE VIEW serving_flagged AS
            SELECT l.*, k.eci IS NULL AS stale_identity, k.share AS identity_share
            FROM lte l LEFT JOIN cell_identity k
              ON k.mcc = l.mcc AND k.mnc = l.mnc AND k.eci = l.eci AND k.earfcn = l.earfcn AND k.pci = l.pci
             AND l.t >= k.valid_from AND l.t < k.valid_to
            WHERE l.serving AND l.eci IS NOT NULL AND l.eci > 0 AND l.eci < 268435455""")
        if pass_ == 1:
            con.execute(f"""
                CREATE OR REPLACE TABLE dev_month_trust AS
                SELECT dev, date_trunc('month', t) AS month, avg(stale_identity::int) AS stale_rate,
                       CASE WHEN avg(stale_identity::int) > {a.max_stale} THEN {a.untrusted_weight}::DOUBLE ELSE 1.0 END AS weight
                FROM serving_flagged GROUP BY ALL""")
    con.execute("""
        CREATE OR REPLACE TABLE cell AS
        SELECT mcc, mnc, eci, eci >> 8 AS enb, eci & 255 AS cell_id, count(*) AS identities,
               arg_max(earfcn, valid_to) AS earfcn, arg_max(pci, valid_to) AS pci,
               min(valid_from) AS first_month, max(valid_to) AS end_month
        FROM cell_identity GROUP BY mcc, mnc, eci""")
    con.execute("""
        CREATE OR REPLACE TABLE stale_by_model AS
        SELECT coalesce(m.model, '?') AS model, count(DISTINCT s.dev) AS devices, count(*) AS serving_records,
               avg(CASE WHEN stale_identity THEN 1.0 ELSE 0.0 END) AS stale_rate
        FROM serving_flagged s LEFT JOIN device_model m USING (dev) GROUP BY ALL ORDER BY serving_records DESC""")
    resolve(con, out, a)
    for q in ("SELECT count(*) AS lte_rows, count(*) FILTER (WHERE serving) AS serving FROM lte",
              "SELECT count(*) AS cells, count(*) FILTER (WHERE identities > 1) AS replanned FROM cell",
              "SELECT * FROM stale_by_model",
              "SELECT m.model, count(*) AS months, count(*) FILTER (WHERE weight < 1) AS untrusted_months "
              "FROM dev_month_trust JOIN device_model m USING (dev) GROUP BY ALL ORDER BY 1",
              "SELECT count(*) AS clusters, count(*) FILTER (WHERE p90_m > 5000) AS wide FROM cluster",
              "SELECT count(*) AS gps_stale_records FROM gps_stale",
              "SELECT * FROM resolve_summary",
              "SELECT * FROM reassigned_by_model"):
        print(con.sql(q))


def resolve(con: duckdb.DuckDBPyConnection, out: pathlib.Path, a: argparse.Namespace) -> None:
    """Step 2: a location cluster per ECI from its clean serving records (majority channel, not stale,
    accurate GPS). Step 3: every record (serving, stale or neighbour) gets the ECI of the nearest cluster on
    its own (MCC, MNC, EARFCN, PCI). PCIs repeat every few km, hence nearest rather than any.

    resolve_status: ok (alone among near candidates, or dominant by episodes), ambiguous (near candidates
    without a dominant one), gps_stale (repeated old fix), far (nearest beyond max_km), NULL (no cluster on
    the channel or no position).
    """
    con.execute("""
        CREATE OR REPLACE MACRO hav_m(lat1, lon1, lat2, lon2) AS
          2 * 6371008.8 * asin(sqrt(pow(sin(radians(lat2 - lat1) / 2), 2)
            + cos(radians(lat1)) * cos(radians(lat2)) * pow(sin(radians(lon2 - lon1) / 2), 2)))""")
    # Stale positions: some app versions repeat the last fix when GPS is lost (e.g. in a train). A run is a
    # sequence of serving records of one subscription with identical coordinates; it is stale when the fix is
    # old (locationAge, newer versions only) or when the coordinates stay fixed while the serving channel
    # changes several times (the phone moves, the position does not).
    con.execute("""
        CREATE OR REPLACE TEMP TABLE gps_serving AS
        WITH s AS (
          SELECT id, dev, mission, grp, coalesce(slot, -1) AS slot, mcc, mnc, t, rec, loc_age_ms, earfcn, pci,
                 (lat, lon) IS DISTINCT FROM lag((lat, lon)) OVER (
                   PARTITION BY dev, mission, coalesce(slot, -1), mcc, mnc ORDER BY t, rec) AS new_run
          FROM lte WHERE serving AND lat IS NOT NULL AND lon IS NOT NULL AND t IS NOT NULL)
        SELECT *, sum(new_run::int) OVER (PARTITION BY dev, mission, slot, mcc, mnc ORDER BY t, rec
                                         ROWS UNBOUNDED PRECEDING) AS run
        FROM s""")
    con.execute("""
        CREATE OR REPLACE TABLE gps_run AS
        SELECT dev, mission, slot, mcc, mnc, run, min(t) AS t0, max(t) AS t1, epoch(max(t)) - epoch(min(t)) AS seconds,
               count(*) AS records, count(DISTINCT (earfcn, pci)) AS channels
        FROM gps_serving GROUP BY ALL""")
    # preliminary clusters (no position filter) to tell a frozen fix (cells far from it) from a phone at rest
    make_clusters(con, a, "cluster", gps_filter=False)
    con.execute(f"""
        CREATE OR REPLACE TABLE gps_stale AS  -- stale serving records and the neighbours of their group
        WITH far AS (
          SELECT s.dev, s.mission, s.slot, s.mcc, s.mnc, s.run,
                 max(hav_m(l.lat, l.lon, k.lat, k.lon)) AS max_cell_m
          FROM gps_serving s JOIN lte l USING (id)
          JOIN cluster k ON k.mcc = l.mcc AND k.mnc = l.mnc AND k.eci = l.eci AND k.earfcn = l.earfcn AND k.pci = l.pci
          GROUP BY ALL),
        g AS (
          SELECT DISTINCT s.dev, s.mission, s.grp
          FROM gps_serving s JOIN gps_run r USING (dev, mission, slot, mcc, mnc, run)
          LEFT JOIN far f USING (dev, mission, slot, mcc, mnc, run)
          WHERE s.loc_age_ms > {a.max_loc_age_s * 1000}
             OR (r.seconds > {a.stale_run_s} AND r.channels >= {a.stale_run_channels}
                 AND f.max_cell_m > {a.stale_run_km * 1000}))
        SELECT l.id FROM lte l JOIN g USING (dev, mission, grp)""")
    make_clusters(con, a, "cluster", gps_filter=True)
    res = out / "resolved.parquet"
    # Candidates are the clusters on the record's channel valid at its time. Those about as near as the nearest
    # (within ratio*d1 + margin) compete; the one with most episodes wins and is 'ok' when it is alone or has at
    # least `dominance` times the runner-up's episodes. Ghost identities (an ECI reported with the next cell's
    # channel during fast handovers) have few episodes from one device next to the real one.
    con.execute(f"""
        COPY (
          WITH d AS (
            SELECT r.id, k.eci, k.share, k.episodes, hav_m(r.lat, r.lon, k.lat, k.lon) AS dist
            FROM lte r JOIN cluster k
              ON k.mcc = r.mcc AND k.mnc = r.mnc AND k.earfcn = r.earfcn AND k.pci = r.pci
             AND r.t >= k.valid_from - INTERVAL {a.slack_days} DAY AND r.t < k.valid_to + INTERVAL {a.slack_days} DAY
            WHERE r.lat IS NOT NULL AND r.lon IS NOT NULL),
          n AS (
            SELECT *, min(dist) OVER (PARTITION BY id) AS d1, count(*) OVER (PARTITION BY id) AS n_candidates FROM d),
          near AS (
            SELECT * FROM n WHERE dist <= {a.ambiguity_ratio} * d1 + {a.ambiguity_margin_m}),
          g AS (
            SELECT id, any_value(d1) AS d1, any_value(n_candidates) AS n_candidates, count(*) AS n_near,
                   arg_max(eci, episodes, 2) AS ecis, max(episodes, 2) AS eps, arg_max(dist, episodes, 2) AS dists,
                   arg_max(share, episodes) AS cluster_share
            FROM near GROUP BY id)
          SELECT id, ecis[1] AS eci_nearest, dists[1] AS dist_m, ecis[2] AS eci_second,
                 CASE WHEN n_near > 1 THEN dists[2] END AS second_m, eps[1] AS episodes,
                 CASE WHEN n_near > 1 THEN eps[2] END AS second_episodes, cluster_share, n_candidates, n_near,
                 CASE WHEN d1 > {a.max_km * 1000} THEN 'far'
                      WHEN n_near > 1 AND eps[1] < {a.dominance} * eps[2] THEN 'ambiguous'
                      ELSE 'ok' END AS resolve_status
          FROM g
        ) TO '{res}' (FORMAT parquet, COMPRESSION zstd)""")
    con.execute(f"""
        CREATE OR REPLACE VIEW lte_resolved AS
        SELECT l.*, r.eci_nearest, r.dist_m, r.second_m, r.eci_second, r.episodes AS cluster_episodes,
               r.second_episodes, r.cluster_share, r.n_candidates, r.n_near,
               CASE WHEN st.id IS NOT NULL THEN 'gps_stale' ELSE r.resolve_status END AS resolve_status,
               CASE WHEN st.id IS NULL AND r.resolve_status = 'ok' THEN r.eci_nearest END AS eci_resolved
        FROM lte l LEFT JOIN '{res.name}' r USING (id) LEFT JOIN gps_stale st USING (id)""")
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


def make_clusters(con: duckdb.DuckDBPyConnection, a: argparse.Namespace, name: str, gps_filter: bool) -> None:
    """A cluster per identity: median position of its clean serving records, p90 extent, validity."""
    gps = "AND id NOT IN (SELECT id FROM gps_stale)" if gps_filter else ""
    con.execute(f"""
        CREATE OR REPLACE TABLE {name} AS
        WITH clean AS (
          SELECT * FROM serving_flagged
          WHERE NOT stale_identity AND lat IS NOT NULL AND lon IS NOT NULL AND acc <= {a.max_acc} {gps}),
        c AS (
          SELECT mcc, mnc, eci, earfcn, pci, median(lat) AS lat, median(lon) AS lon, count(*) AS n,
                 count(DISTINCT dev) AS devices, min(t) AS first_t, max(t) AS last_t
          FROM clean GROUP BY mcc, mnc, eci, earfcn, pci),
        ext AS (
          SELECT k.mcc, k.mnc, k.eci, k.earfcn, k.pci, quantile_cont(hav_m(r.lat, r.lon, k.lat, k.lon), 0.9) AS p90_m
          FROM clean r JOIN c k USING (mcc, mnc, eci, earfcn, pci) GROUP BY ALL)
        SELECT c.*, i.valid_from, i.valid_to, i.share, i.episodes, ext.p90_m
        FROM c JOIN ext USING (mcc, mnc, eci, earfcn, pci) JOIN cell_identity i USING (mcc, mnc, eci, earfcn, pci)""")


if __name__ == "__main__":
    main()
