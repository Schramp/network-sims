"""Submit one propagation.v1 job for a synthetic site and wait for the result.

Stand-in for the orchestrator's case splitting (not built yet). Runs inside the
geodata image (GDAL + contracts), on the compose network:
  docker compose -f deploy/compose.yaml run --rm -v "$PWD/deploy/scripts:/scripts:ro" \
      --entrypoint python3 geodata /scripts/submit_example.py [lon lat] [model]
"""

import json
import sys
import time
import urllib.request

from osgeo import osr

from ns_contracts import (
    ComponentInfo, Extent, GeodataInputs, GridSpec, GridTarget, Position, PropagationInputs, RadioSource,
    TerrainDataset, TerrainViewRef,
)
from ns_contracts.propagation import propagation_request

ORCH, GEO, ADAPTER = "http://orchestrator:8000", "http://geodata:8000", "http://prop-crc-covlib:8000"


def get(url):
    with urllib.request.urlopen(url, timeout=60) as r:
        return json.load(r)


def post(url, body):
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers={"content-type": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.load(r)


def project(pos, crs):
    a, b = osr.SpatialReference(), osr.SpatialReference()
    a.SetFromUserInput("EPSG:4326")
    b.SetFromUserInput(crs)
    for s in (a, b):
        s.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    return osr.CoordinateTransformation(a, b).TransformPoint(pos.lon, pos.lat)[:2]


def main():
    if len(sys.argv) < 3:
        sys.exit("usage: submit_example.py <lon> <lat> [model]  (WGS84 position of a test site)")
    lon, lat = float(sys.argv[1]), float(sys.argv[2])
    model = sys.argv[3] if len(sys.argv) > 3 else "LONGLEY_RICE"
    site = Position(lon=lon, lat=lat)
    info = ComponentInfo.model_validate(get(f"{ADAPTER}/info"))
    terrain_input = info.terrain_inputs[0]
    sel = get(f"{GEO}/datasets/select?layer={terrain_input.layer.value}&lon={lon}&lat={lat}")
    dataset, crs = TerrainDataset.model_validate(sel["dataset"]), sel["analysis_crs"]
    x, y = project(site, crs)
    max_range, pixel = 5_000.0, 25.0
    geo_info = get(f"{GEO}/info")
    recipe = terrain_input.recipe_for(dataset, Extent.around(crs, x, y, max_range),
                                      tool_versions=geo_info["capabilities"]["tool_versions"])
    grid = GridSpec.covering(crs, x - max_range, y - max_range, x + max_range, y + max_range, pixel)
    inputs = PropagationInputs(
        source=RadioSource(site_id="example", position=site, height_agl_m=30, frequency_mhz=1800),
        target=GridTarget(grid=grid, window=grid.window_around(x, y, max_range)),
        geodata=GeodataInputs(terrain=TerrainViewRef.for_recipe(recipe)), max_range_m=max_range,
    )
    req = propagation_request(inputs, options={"model": model, "terrain_sampling_m": 10})
    st = post(f"{ORCH}/queue/jobs", {"implementation": info.implementation, "version": info.version,
                                      "request": req.model_dump(mode="json")})
    print("submitted", st["job_id"], "dataset", dataset.id, "crs", crs, flush=True)
    t0 = time.time()
    while st["status"] in ("queued", "running"):
        time.sleep(2)
        st = get(f"{ORCH}/queue/jobs/{st['job_id']}")
    print(f"{st['status']} after {time.time() - t0:.0f} s")
    print(json.dumps(st.get("result") or st.get("error"), indent=2)[:2500])


if __name__ == "__main__":
    main()
