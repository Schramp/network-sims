# Synthetic operator cell lists

Test data from a public antenna register snapshot, fixed seed. Two modes:

- **groups** (`--groups`, preferred): the register's per-antenna rows give each cell's position,
  height, azimuth (main beam direction), carrier (EARFCN) and power (ERP converted to RS power per
  resource element). Operators are derived from carrier co-occurrence (carriers used together at one
  installation belong to one operator); they get synthetic labels 01, 02, ... Synthetic: MCC 001
  cell ids, operator labels, tilt; register values become estimates with stated spreads.
  Installations without LTE rows get cells too, each with an origin in `truth.json` (`stats.cell_origin`):
  `dss` (5G NR rows on one of the operator's LTE carriers: shared carrier), `derived` (geometry and
  operator from other mobile rows, LTE carrier set drawn from the operator's observed sets, median ERP),
  `prior` (no usable rows: everything drawn). One site per (installation, operator); non-LTE carriers
  get their operator from co-occurrence with LTE carriers per installation, nationally.
- **installations**: positions only; sectors, carriers, heights and power drawn from the profile.
Gives a known ground truth for testing the chain cell registry → propagation → network behaviour → LR.

- `nl-antenneregister.yaml`: column mapping of the register (configuration; other countries = other mapping).
- `profile-nl-lte.yaml`: synthetic network profile (operators, layers, priors).
- Outputs: `<out>.truth.json` (all attributes, `Cell`/`Site` contracts) and `<out>.operator.csv`
  (what an operator would deliver: cell id, lon, lat, azimuth, EARFCN).

Run inside the geodata image (GDAL + contracts):

```sh
docker run --rm -v "$PWD/tools/synthetic_cells:/t:ro" -v /path/to/register:/reg:ro -v /path/to/out:/out -w /t \
  ghcr.io/schramp/network-sims-geodata:latest python3 generate.py --register /reg/antennes.gpkg \
  --groups /reg/antennes_groepen.ndjson.gz --antenna antenna-settings.yaml:literature-2026-12 \
  --mapping nl-antenneregister.yaml --profile profile-nl-lte.yaml --circle 84695,450378,5000 --seed 1 --out /out/ypenburg-c2-r5km-seed1
```

Snapshots: `tools/register_snapshot/wfs_snapshot.py` (whole WFS layer, paged, dated NDJSON + metadata;
never bounding-box queries). For the Dutch register: layers `ms:Antennes` (installations) and
`ms:Antennes_Groepen` (antennas; `AI_ID` links to the installation's `ANT_IDS`).

Generated lists are not committed (they are derived data; keep them with the internal data).

## Antenna priors

`--antenna antenna-settings.yaml[:name]` sets tilt, vertical / horizontal beamwidth and side-lobe
floors per band group from a named settings set (default `literature-2026-12`; `legacy-36814` is
the earlier behaviour). Add a set to the YAML to try alternatives; the list records the set's name,
values and file hash. Design and sources: `docs/components/antenna-priors.md`. Tests without GDAL:
`python -m pytest tests/test_antenna.py` (needs `ns_contracts` and `pyyaml`).
