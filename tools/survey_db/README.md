# survey_db

Loads a Network Survey NDJSON export into Parquet + DuckDB (`build_db.py`) and votes cell identities.

- Reads the export once per message type, streaming; the source is only read, and a partial last line (file
  still being appended to) is skipped.
- Device serial numbers and mission ids are stored as salted hashes (salt in a separate file, mode 600).
- Neighbour records inherit MCC/MNC from the serving record of their measurement group.
- Cell identities: some modems keep reporting the previous cell's ECI for 10-120 s after a handover, with
  the new cell's (correct) EARFCN and PCI. The channel is taken as truth and the ECI as suspect:
  - votes count episodes (runs of one ECI per subscription: device, mission, SIM slot, PLMN), not records;
  - votes are per month and `cell_identity` keeps every (ECI, EARFCN, PCI) with its validity period,
    because operators re-plan PCIs;
  - two passes: device-months with a high pass-1 stale rate (`dev_month_trust`) vote with a small weight.
  `serving_flagged.stale_identity` marks records whose identity is not valid at their time.
- Resolution: every record (serving, stale or neighbour) gets `eci_resolved` = the identity on its own
  (MCC, MNC, EARFCN, PCI), valid at its time, whose cluster (median position of clean records) is nearest;
  among about equally near candidates the one with far more episodes wins, otherwise `ambiguous`.
- Stale positions: runs of identical coordinates while the serving channel changes and the serving cells'
  clusters lie far from the frozen point (or `locationAge` is old) are `gps_stale`; they define no clusters.

Views name the Parquet files relative to the database directory: query with that directory as the
working directory (`cd db && duckdb survey.duckdb`). Measurement data and the database are internal:
never commit them.

```sh
pip install duckdb
python build_db.py --input networksurvey.json --out db --salt-file ~/.config/network-sims/survey_salt --threads 8 --memory 8GB
```
