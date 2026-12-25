import json

import numpy as np
import pytest
import rasterio
from pyproj import Transformer

from ns_contracts import CellId, Position
from ns_contracts.behaviour import (
    AreaLocation,
    BehaviourMapInputs,
    Evidence,
    EvidenceRecord,
    Hypothesis,
    LikelihoodInputs,
    PointLocation,
    Sampling,
)
from nb_mc.compute import run_likelihood, run_map

CRS = "EPSG:28992"

FAST = Sampling(outer_draws=4, inner_draws=4, chain_steps=40, burn_in=10, snapshots=4, connected_steps=20, seed=7)


def ll(x, y):
    lon, lat = Transformer.from_crs(CRS, "EPSG:4326", always_xy=True).transform(x, y)
    return Position(lon=lon, lat=lat)


def areas(area):
    status, manifest = area
    return [(status, manifest, "fs")]


def test_map_probabilities(area, profile, usage, tmp_path):
    inputs = BehaviourMapInputs(areas=[{"area_id": "sha256:area", "model": "fs"}], mcc="001", mnc="01",
                                profile=profile, usage=usage, pixel_size_m=250, top_k=3, sampling=FAST)
    r = run_map(inputs, areas(area), str(tmp_path / "out"))
    tif, js = r["files"][0][0], r["files"][1][0]
    meta = json.loads(open(js).read())
    assert [c["key"] for c in meta["cells"]] == ["001-01-1", "001-01-2", "001-01-3"]  # operator 02 excluded
    assert meta["calibration"] == "literature-priors" and len(meta["draws"]) == 4
    with rasterio.open(tif) as ds:
        b = ds.read()
        idx, prob, other, none = b[:3], b[3:6], b[6], b[7]
        total = prob.sum(0) + other + none
        assert np.allclose(total, 1, atol=1e-4)
        # pixel east of site a, between the sites: cell 1 (a east) or 3 (b west) dominate
        row, col = ds.index(84_600, 450_000)
        assert int(idx[0, row, col]) in (0, 2) and prob[0, row, col] > 0.4
        # west of site a: cell 2 (a west)
        row, col = ds.index(83_700, 450_000)
        assert int(idx[0, row, col]) == 1


def evidence(eci, record_type=None):
    return Evidence(records=[EvidenceRecord(cell=CellId(mcc="001", mnc="01", technology="lte", eci=eci),
                                            record_type=record_type)])


def lik_inputs(profile, usage, ev, **kw):
    hyps = [Hypothesis(id="west", location=PointLocation(position=ll(83_500, 450_000), sigma_m=50)),
            Hypothesis(id="east", location=PointLocation(position=ll(85_000, 450_000), sigma_m=50)),
            Hypothesis(id="box", location=AreaLocation(polygon=[ll(83_400, 449_900), ll(83_600, 449_900),
                                                                ll(83_600, 450_100), ll(83_400, 450_100)]))]
    return LikelihoodInputs(areas=[{"area_id": "sha256:area", "model": "fs"}], profile=profile, usage=usage,
                            evidence=ev, hypotheses=hyps, pixel_size_m=50, sampling=kw.get("sampling", FAST))


def test_likelihood_ranks_hypotheses_and_is_reproducible(area, profile, usage, tmp_path):
    inputs = lik_inputs(profile, usage, evidence(2))  # cell 2 points west
    r1 = run_likelihood(inputs, areas(area), str(tmp_path / "a"))
    pair = {(p["numerator"], p["denominator"]): p["log10_lr"] for p in r1["summary"]["pairs"]}
    assert pair[("west", "east")]["median"] > 1  # west much more likely for a west-facing cell
    assert pair[("west", "box")]["q05"] > -1 and pair[("west", "box")]["q95"] < 1  # overlapping hypotheses
    r2 = run_likelihood(inputs, areas(area), str(tmp_path / "b"))
    assert r1["summary"] == r2["summary"]  # seeds: identical inputs give identical outputs
    res = json.loads(open(r1["files"][0][0]).read())
    assert len(res["draws"]) == FAST.outer_draws and "idle.q_hyst_db" in res["draws"][0]["theta"]


def test_unknown_cell_falls_to_epsilon_floor(area, profile, usage, tmp_path):
    r = run_likelihood(lik_inputs(profile, usage, evidence(999)), areas(area), str(tmp_path))
    assert r["summary"]["pairs"][0]["log10_lr"]["median"] == pytest.approx(0, abs=1e-6)
    assert json.loads(open(r["files"][0][0]).read())["records_not_in_area"] == 1


def test_multiple_records_and_record_types(area, profile, usage, tmp_path):
    ev = Evidence(records=evidence(2, "sms").records + evidence(2, "data").records + evidence(2, "voice_end").records)
    r = run_likelihood(lik_inputs(profile, usage, ev), areas(area), str(tmp_path))
    single = run_likelihood(lik_inputs(profile, usage, evidence(2, "sms")), areas(area), str(tmp_path / "s"))
    lr3 = r["summary"]["pairs"][0]["log10_lr"]["median"]
    lr1 = single["summary"]["pairs"][0]["log10_lr"]["median"]
    assert lr3 > lr1  # more records, more evidence; less than 3x because they share the shadowing realisation
