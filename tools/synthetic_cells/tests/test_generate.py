import sys
from pathlib import Path

import pytest
import yaml
from osgeo import ogr, osr

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from generate import earfcn_to_mhz, generate, read_register  # noqa: E402

HERE = Path(__file__).resolve().parents[1]
MAPPING = yaml.safe_load((HERE / "nl-antenneregister.yaml").read_text())
PROFILE = yaml.safe_load((HERE / "profile-nl-lte.yaml").read_text())


@pytest.fixture
def register(tmp_path) -> str:
    """Tiny synthetic register: 2 macro sites with 4G, 1 small cell, 1 without 4G, 1 outside the bbox."""
    path = str(tmp_path / "reg.gpkg")
    ds = ogr.GetDriverByName("GPKG").CreateDataSource(path)
    srs = osr.SpatialReference()
    srs.ImportFromEPSG(28992)
    lyr = ds.CreateLayer("antennes", srs, ogr.wkbPoint)
    for name, t in [("gml_id", ogr.OFTString), ("VIERG", ogr.OFTReal), ("VIJFG", ogr.OFTReal),
                    ("MOBIELE_COMMUNICATIE", ogr.OFTReal), ("SMALL_CELL_INDICATOR", ogr.OFTString)]:
        lyr.CreateField(ogr.FieldDefn(name, t))
    rows = [("a", 80_000, 450_000, 1, 1, 1, "N"), ("a", 80_012, 450_009, 1, 0, 1, "N"),  # shared roof, 15 m apart
            ("b", 82_000, 451_000, 1, 0, 1, "N"),
            ("c", 81_000, 449_000, 1, 0, 1, "J"), ("d", 83_000, 452_000, 0, 0, 2, "N"),
            ("e", 120_000, 480_000, 6, 0, 6, "N")]
    for gid, x, y, lte, nr, mob, small in rows:
        f = ogr.Feature(lyr.GetLayerDefn())
        f.SetField("gml_id", gid); f.SetField("VIERG", lte); f.SetField("VIJFG", nr)
        f.SetField("MOBIELE_COMMUNICATIE", mob); f.SetField("SMALL_CELL_INDICATOR", small)
        g = ogr.Geometry(ogr.wkbPoint); g.AddPoint_2D(x, y); f.SetGeometry(g)
        lyr.CreateFeature(f)
    ds = None
    return path


def test_earfcn_table():
    assert earfcn_to_mhz(1500) == 1835.0 and earfcn_to_mhz(6300) == 806.0 and earfcn_to_mhz(100) == 2120.0
    with pytest.raises(ValueError):
        earfcn_to_mhz(5000)


def test_generate_from_register(register):
    rows = read_register(register, MAPPING, (77_000, 444_000, 92_000, 459_000))
    assert [r["id"] for r in rows] == ["a", "a", "c", "b", "d"]  # e outside bbox; sorted by position
    sites, cells = generate(rows, PROFILE, MAPPING["crs"], seed=1)
    # a: two 4G installations at one position -> one mast, 2 distinct operators; b, c: 1; d: no 4G -> none
    assert len(sites) == 4
    assert abs(sites[0].position.lon - sites[1].position.lon) < 0.0005  # own coordinates, same roof
    mncs = {c.id.mnc for c in cells if c.site_id in (sites[0].id, sites[1].id)}
    assert len(mncs) == 2
    ecis = [c.id.eci for c in cells]
    assert len(ecis) == len(set(ecis)) and all(c.id.mcc == "001" for c in cells)
    small = [c for c in cells if c.site_id == sites[2].id]
    assert len(small) == 1 and small[0].height_agl_m.value < 15
    macro = sorted(c.azimuth_deg.value for c in cells if c.site_id == sites[0].id and c.arfcn == 1500)
    assert len(macro) == 3 and abs((macro[1] - macro[0]) - 120) < 0.2
    # same seed -> identical list; other seed -> different
    again = generate(rows, PROFILE, MAPPING["crs"], seed=1)[1]
    assert [c.model_dump() for c in again] == [c.model_dump() for c in cells]
    assert [c.model_dump() for c in generate(rows, PROFILE, MAPPING["crs"], seed=2)[1]] != [c.model_dump() for c in cells]


def test_installation_parameters_independent_of_area(tmp_path):
    """The same installation gets the same synthetic cells whatever else is in the area."""
    profile = yaml.safe_load(open(Path(__file__).resolve().parents[1] / "profile-nl-lte.yaml"))
    def row(i, x, y):
        return {"id": f"r{i}", "x": x, "y": y, "lte": 1, "small": False}
    a = [row(1, 80_000, 450_000), row(2, 80_010, 450_005), row(3, 83_000, 451_000)]
    b = [row(1, 80_000, 450_000), row(2, 80_010, 450_005), row(4, 86_000, 452_000), row(5, 79_000, 449_000)]
    sa, ca = generate(a, profile, "EPSG:28992", seed=1)
    sb, cb = generate(b, profile, "EPSG:28992", seed=1)
    shared_a = {c.site_id: c for c in ca}
    shared_b = {c.site_id: c for c in cb}
    common = set(shared_a) & set(shared_b)
    assert len(common) >= 2  # both installations of the shared roof
    for sid in common:
        assert [c for c in ca if c.site_id == sid] == [c for c in cb if c.site_id == sid]


def test_frequency_conversion():
    from generate import mhz_to_earfcn, parse_mhz

    assert mhz_to_earfcn(1865.0) == (3, 1800) and mhz_to_earfcn(796.0) == (20, 6200)
    assert mhz_to_earfcn(1487.0) == (32, 10270) and mhz_to_earfcn(2675.0) == (7, 3300)
    assert parse_mhz("1865 MHz") == 1865.0 and parse_mhz("2.6 GHz") == 2600.0 and parse_mhz(None) is None
    with pytest.raises(ValueError):
        mhz_to_earfcn(3500.0)


def _groups_fixture():
    """Two operators: A uses 796 + 1850 MHz, B uses 806 + 2120 MHz (always together)."""
    carriers = {}
    for i in range(30):
        carriers[f"a{i}"] = {796.0, 1850.0}
        carriers[f"b{i}"] = {806.0, 2120.0}
    return carriers


def test_operator_clusters_from_carrier_cooccurrence():
    from generate import operator_clusters

    op = operator_clusters(_groups_fixture(), min_support=20, min_ratio=0.5)
    assert op[796.0] == op[1850.0] and op[806.0] == op[2120.0] and op[796.0] != op[806.0]


def test_generate_from_groups(register):
    from generate import generate_from_groups, operator_clusters, rs_power_dbm

    rows = read_register(register, MAPPING, (77_000, 444_000, 92_000, 459_000))
    for r in rows:  # link installations to antenna ids
        r["antenna_ids"] = [f"ai-{r['id']}-{round(r['x'])}"]
    a_rows = [r for r in rows if r["id"] == "a"]
    sector = lambda mhz, az, p=30.0, h=25.0: {"mhz": mhz, "azimuth": az, "power": p, "height": h,
                                             "directional": True, "id": f"{mhz}-{az}"}
    groups = {a_rows[0]["antenna_ids"][0]: [sector(796, az) for az in (0, 120, 240)] + [sector(1850, az) for az in (0, 120, 240)]
              + [sector(1850, 0)],  # duplicate row (MIMO): one cell
              a_rows[1]["antenna_ids"][0]: [sector(806, 60, p=-5), sector(2120, 60)]}
    op = operator_clusters(_groups_fixture())
    sites, cells, stats = generate_from_groups(rows, groups, op, PROFILE, MAPPING["crs"], seed=1)
    assert len(sites) == 2 and stats["without_groups"] == 2  # b and c have no antenna rows
    s1 = [c for c in cells if c.site_id == sites[0].id]
    assert len(s1) == 6 and {c.arfcn for c in s1} == {6200, 1650}
    assert s1[0].height_agl_m.value == 25.0 and s1[0].height_agl_m.source.value == "public_register"
    assert {c.id.mnc for c in s1} != {c.id.mnc for c in cells if c.site_id == sites[1].id}  # two operators
    c800 = next(c for c in s1 if c.arfcn == 6200)
    assert c800.rs_power_dbm.value == pytest.approx(rs_power_dbm(30.0, 20, PROFILE["register"]["power"]), abs=0.05)
    assert stats["power_from_prior"] == 1  # ERP -5 dBW is outside the valid range
    again = generate_from_groups(rows, groups, op, PROFILE, MAPPING["crs"], seed=1)[1]
    assert [c.model_dump() for c in again] == [c.model_dump() for c in cells]
