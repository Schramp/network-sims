# Synthetic operator cell lists

Test data: real antenna positions from a public antenna register snapshot, everything else synthetic
(MCC 001 test-network IDs, three synthetic operators, sectors, LTE carriers, heights, power), fixed seed.
Gives a known ground truth for testing the chain cell registry → propagation → network behaviour → LR.

- `nl-antenneregister.yaml`: column mapping of the register (configuration; other countries = other mapping).
- `profile-nl-lte.yaml`: synthetic network profile (operators, layers, priors).
- Outputs: `<out>.truth.json` (all attributes, `Cell`/`Site` contracts) and `<out>.operator.csv`
  (what an operator would deliver: cell id, lon, lat, azimuth, EARFCN).

Run inside the geodata image (GDAL + contracts):

```sh
docker run --rm -v "$PWD/tools/synthetic_cells:/t:ro" -v /path/to/register:/reg:ro -v /path/to/out:/out -w /t \
  ghcr.io/schramp/network-sims-geodata:latest python3 generate.py --register /reg/antennes.gpkg \
  --mapping nl-antenneregister.yaml --profile profile-nl-lte.yaml --circle 84695,450378,5000 --seed 1 --out /out/ypenburg-c2-r5km-seed1
```

Generated lists are not committed (they are derived data; keep them with the internal data).
