import numpy as np
import pytest

from ns_linkbudget import NODATA, Antenna, pattern_db, rsrp, rsrp_grid

ANT = Antenna(azimuth_deg=90, tilt_deg=4, height_agl_m=30, rs_power_dbm=18, max_gain_dbi=17)


def test_pattern_boresight_and_limits():
    assert pattern_db(ANT, np.array(0.0), np.array(4.0)) == 0.0
    assert pattern_db(ANT, np.array(65 / 2), np.array(4.0)) == pytest.approx(-3.0)  # half-power beamwidth
    assert pattern_db(ANT, np.array(180.0), np.array(4.0)) == -30.0                  # front-to-back cap
    assert pattern_db(ANT, np.array(0.0), np.array(4 + 5.0)) == pytest.approx(-3.0)  # vertical half-power
    assert pattern_db(ANT, np.array(180.0), np.array(80.0)) == -30.0                 # combined cap


def test_rsrp_point_on_boresight():
    # receiver due east (azimuth 90) at the distance where elevation equals the tilt: pattern 0 dB
    d = (30 - 1.5) / np.tan(np.radians(4))
    r = rsrp(np.array([120.0]), ANT, np.array([d]), np.array([0.0]))
    assert r[0] == pytest.approx(18 + 17 - 120, abs=1e-4)


def test_back_lobe_and_nodata_on_grid():
    pl = np.full((3, 3), 100.0)
    pl[0, 0] = NODATA
    gt = (-1500.0, 1000.0, 0.0, 1500.0, 0.0, -1000.0)  # 3x3 km, site at centre pixel
    r = rsrp_grid(pl, gt, 0.0, 0.0, ANT)
    assert r[0, 0] == NODATA
    east, west = r[1, 2], r[1, 0]
    assert east - west == pytest.approx(30 - abs(pattern_db(ANT, np.array(0.0), np.array(np.degrees(np.arctan2(28.5, 1000))))), abs=0.01)


def test_from_cell():
    from datetime import datetime, timezone
    from ns_contracts import Cell, CellId, Estimate

    c = Cell(id=CellId(mcc="001", mnc="01", technology="lte", eci=1), site_id="s", arfcn=1500, frequency_mhz=1835,
             height_agl_m=Estimate(value=25, source="prior"), azimuth_deg=Estimate(value=200, source="operator"),
             tilt_deg=Estimate(value=6, source="derived"), rs_power_dbm=Estimate(value=15, source="prior"),
             valid_from=datetime(2026, 1, 1, tzinfo=timezone.utc))
    a = Antenna.from_cell(c)
    assert (a.azimuth_deg, a.tilt_deg, a.height_agl_m, a.rs_power_dbm, a.phi3db_deg) == (200, 6, 25, 15, 65)
