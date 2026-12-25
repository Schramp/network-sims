"""Antenna priors (no GDAL needed)."""

import math
import random
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import antenna  # noqa: E402
from ns_contracts import Cell, CellId, Estimate, Pattern3GPP, Position, Site, Source  # noqa: E402

HERE = Path(__file__).resolve().parents[1]
SETTINGS = str(HERE / "antenna-settings.yaml")


def _cell(site, eci, mhz, earfcn, height=30.0, mnc="01"):
    return Cell(id=CellId(mcc="001", mnc=mnc, technology="lte", eci=eci), site_id=site, pci=eci % 504, arfcn=earfcn,
                frequency_mhz=mhz, height_agl_m=Estimate(value=height, source=Source.public_register),
                azimuth_deg=Estimate(value=0.0, source=Source.public_register),
                tilt_deg=Estimate(value=4.0, source=Source.prior), rs_power_dbm=Estimate(value=18.0, source=Source.prior),
                pattern=Pattern3GPP(), valid_from="2026-01-01T00:00:00Z")


def _net():
    # Three sites of operator 01 on a line, 500 m and 1500 m apart (lat 52°: 1° lon ≈ 68.6 km)
    dlon = lambda m: m / (111_195 * math.cos(math.radians(52)))
    sites = [Site(id=f"s{i}", position=Position(lon=4.0 + dlon(x), lat=52.0)) for i, x in enumerate([0, 500, 2000])]
    cells = []
    for i, s in enumerate(sites):
        cells += [_cell(s.id, 10 * i + 1, 796.0, 6200), _cell(s.id, 10 * i + 2, 1850.0, 1650)]
    return sites, cells


def test_settings_load_and_sample():
    name, st, sha = antenna.load_settings(SETTINGS)
    assert name == "literature-2026-12" and len(sha) == 64
    assert antenna.load_settings(SETTINGS + ":legacy-36814")[0] == "legacy-36814"
    rng = random.Random(1)
    v = [antenna.sample({"dist": "normal", "mean": 0, "sd": 5, "lo": 0, "hi": 3}, rng) for _ in range(200)]
    assert min(v) >= 0 and max(v) <= 3
    m = [antenna.sample({"dist": "mixture", "components": [{"w": 1, "of": 6}, {"w": 0, "of": 25}]}, rng) for _ in range(20)]
    assert set(m) == {6.0}


def test_spacing_and_geometric_tilt():
    sites, cells = _net()
    _, st, _ = antenna.load_settings(SETTINGS)
    sp = antenna.nearest_spacing(sites, cells, st)
    assert sp[("s0", "mid")] == pytest.approx(500, abs=2) and sp[("s2", "mid")] == pytest.approx(1500, abs=5)
    out, stats = antenna.apply(sites, cells, st, seed=1)
    for c in out:
        g = antenna.band_group(st, c.frequency_mhz)
        lo, hi = g["tilt"]["bounds"]
        assert lo <= c.tilt_deg.value <= hi and (c.tilt_deg.lo, c.tilt_deg.hi) == (lo, hi)
        assert c.tilt_deg.dist == "normal" and c.tilt_deg.spread == g["tilt"]["estimate_sd"]
    mid = [c for c in out if c.arfcn == 1650]
    assert all(4.5 <= c.pattern.theta3db_deg <= 8 for c in mid)
    # cells of one site and band group share the antenna type
    assert len({(c.site_id, c.pattern.theta3db_deg) for c in mid}) == 3
    assert stats["mid"]["cells"] == 3 and "01" in stats["kappa"]
    again, _ = antenna.apply(sites, cells, st, seed=1)
    assert [c.model_dump() for c in again] == [c.model_dump() for c in out]


def test_geometric_rule_without_noise():
    sites, cells = _net()
    st = {"rx_height_m": 1.5, "kappa": 1.0, "groups": [{
        "name": "all", "mhz": [0, 10000], "vertical_hpbw_deg": 6, "horizontal_hpbw_deg": 65, "sla_v_db": 20,
        "a_max_db": 25, "tilt": {"model": "geometric", "offset_deg": 0, "noise_deg": 0, "bounds": [0, 12],
                                 "estimate_sd": 2}}]}
    out, _ = antenna.apply(sites, cells, st, seed=1)
    c0 = out[0]  # site s0: nearest 500 m, h 30 m -> 3 + atan(28.5/500)
    assert c0.tilt_deg.value == pytest.approx(3 + math.degrees(math.atan(28.5 / 500)), abs=0.06)
    assert c0.pattern.phi3db_deg == 65 and c0.pattern.sla_v_db == 20


def test_legacy_settings_keep_old_pattern():
    sites, cells = _net()
    _, st, _ = antenna.load_settings(SETTINGS + ":legacy-36814")
    out, _ = antenna.apply(sites, cells, st, seed=1)
    assert {c.pattern.theta3db_deg for c in out} == {10.0} and all(c.tilt_deg.lo is None for c in out)


def test_colocated_sites_are_no_neighbours():
    sites, cells = _net()
    dlon = 20 / (111_195 * math.cos(math.radians(52)))
    sites.append(Site(id="s0b", position=Position(lon=4.0 + dlon, lat=52.0)))  # same mast, other antenna id
    cells.append(_cell("s0b", 99, 1850.0, 1650))
    st = {"colocated_m": 100, "groups": [{"name": "all", "mhz": [0, 10000]}]}
    assert antenna.nearest_spacing(sites, cells, st)[("s0", "all")] == pytest.approx(500, abs=2)
    # without the exclusion the co-located antenna is the neighbour (floored at min_spacing_m, default 50 m)
    assert antenna.nearest_spacing(sites, cells, {"groups": st["groups"]})[("s0", "all")] == 50.0


def test_operator_hyperparameters_central_by_default():
    sites, cells = _net()
    _, st, _ = antenna.load_settings(SETTINGS)
    _, stats = antenna.apply(sites, cells, st, seed=7)
    assert stats["kappa"]["01"] == 1.5
    drawn = dict(st, operator_hyperparameters="draw")
    assert antenna.apply(sites, cells, drawn, seed=7)[1]["kappa"]["01"] != 1.5
    assert antenna.central({"dist": "mixture", "components": [{"w": 3, "of": 6}, {"w": 1, "of": 10}]}) == 7.0
