# survey_db

Loads a Network Survey NDJSON export into Parquet + DuckDB (`build_db.py`) and votes cell identities.

- Reads the export once per message type, streaming; the source is only read, and a partial last line (file
  still being appended to) is skipped.
- Device serial numbers and mission ids are stored as salted hashes (salt in a separate file, mode 600).
- Neighbour records inherit MCC/MNC from the serving record of their measurement group.
- `cell`: per ECI the majority (EARFCN, PCI) over its serving records. Some devices report a stale ECI
  (of a previous cell) with the radio channel of the current one; a real cell has one (EARFCN, PCI),
  so the majority identifies it and `serving_flagged.stale_identity` marks the minority records.
  `stale_by_model` gives the rate per device model.

Measurement data and the database are internal: never commit them.

```sh
pip install duckdb
python build_db.py --input networksurvey.json --out db --salt-file ~/.config/network-sims/survey_salt --threads 8 --memory 8GB
```
