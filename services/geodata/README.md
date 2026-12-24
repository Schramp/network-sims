# geodata service

Dataset catalogue, canonical tiles and terrain views for the simulator pool. Design: `docs/contracts.md` section 6.

- Catalogue: `datasets.yaml` (configuration; one entry per immutable product + how to fetch it). Fetcher kinds: `wcs` (OGC WCS 2.0.1), `url_template` (pre-tiled COGs), `file` (local rasters).
- Canonical tiles: `canonical/<dataset-id>/<i>_<j>.tif` in the dataset's own CRS, 2000 px per tile edge (or the source's own tiling), Float32, nodata -9999, fetched on first use; `.empty` markers for tiles without data.
- Views: `views/<recipe-hash>.<ext>` + `.json` metadata (byte hash, grid, tiles used, GDAL version). Formats now: `cog`, `esri-ascii`, `npy`; vertical datum `native` only.

API: `GET /health`, `GET /info`, `GET /datasets`, `GET /datasets/select?layer=dtm&lon=..&lat=..` (dataset + analysis CRS), `POST /jobs` (type `terrain-view.v1`, inputs `{recipe}`), `GET /jobs/{id}`, `GET /views/{view_id}`, `GET /views/{view_id}/data`.

Store: `GEODATA_STORE=local:/data/store` (default) or `s3://bucket/prefix` with `S3_ENDPOINT_URL` and AWS credentials; S3 reads are cached in `GEODATA_CACHE`.

```sh
# build (context = repo root) and test inside the image (GDAL comes from the base image)
docker build --build-arg EXTRAS=[test] -f services/geodata/Dockerfile -t geodata:test .
docker run --rm -u 0 -w /src/geodata -v "$PWD/services/geodata/tests:/src/geodata/tests:ro" geodata:test python3 -m pytest -q tests
# run
docker run -p 8000:8000 -v geostore:/data ghcr.io/schramp/network-sims-geodata:latest
```
