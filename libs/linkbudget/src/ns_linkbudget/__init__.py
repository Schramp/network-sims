"""Shared link budget (docs/components/propagation.md: one common step for all simulators).

    RSRP = rs_power_dbm + G_max + A(φ, θ) − path_loss_db + rx_gain_dbi − losses_db

- ``path_loss_db``: isotropic path loss from a propagation adapter (antenna not applied).
- ``A(φ, θ)``: 3GPP TR 36.814 sector pattern (≤ 0 dB), φ = horizontal angle off the cell azimuth,
  θ = angle below the horizon minus the down-tilt.
- Geometry in a projected, metric CRS. Azimuths are taken relative to grid north; the
  difference with true north (meridian convergence) is a few degrees at most in national
  grids and UTM, small against a 65° beam, and is ignored here.
- Elevation angle from antenna height above ground minus receiver height (flat-earth
  geometry). Optional ground heights (same grid) refine it.

numpy only; nodata in the path loss stays nodata.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from ns_contracts import Cell, Pattern3GPP

NODATA = -9999.0
DEFAULT_MAX_GAIN_DBI = 17.0


@dataclass(frozen=True)
class Antenna:
    azimuth_deg: float
    tilt_deg: float  # positive = down
    height_agl_m: float
    rs_power_dbm: float  # reference-signal power per resource element at the antenna port
    max_gain_dbi: float = DEFAULT_MAX_GAIN_DBI
    phi3db_deg: float = 65.0
    theta3db_deg: float = 10.0
    a_max_db: float = 30.0
    sla_v_db: float = 30.0

    @classmethod
    def from_cell(cls, cell: Cell, max_gain_dbi: float = DEFAULT_MAX_GAIN_DBI) -> "Antenna":
        """Point values of a Cell (central values of its estimates)."""
        p = cell.pattern
        if not isinstance(p, Pattern3GPP):
            raise NotImplementedError("tabulated patterns not supported yet")
        return cls(
            azimuth_deg=cell.azimuth_deg.value, tilt_deg=cell.tilt_deg.value, height_agl_m=cell.height_agl_m.value,
            rs_power_dbm=cell.rs_power_dbm.value, max_gain_dbi=max_gain_dbi,
            phi3db_deg=p.phi3db_deg, theta3db_deg=p.theta3db_deg, a_max_db=p.a_max_db, sla_v_db=p.sla_v_db,
        )


def pattern_db(ant: Antenna, phi_deg: np.ndarray, theta_deg: np.ndarray) -> np.ndarray:
    """3GPP TR 36.814 Table A.2.1.1-2 combined pattern (dB, ≤ 0).

    ``phi_deg``: horizontal angle off boresight in (-180, 180]; ``theta_deg``: angle below horizon.
    """
    a_h = -np.minimum(12.0 * (phi_deg / ant.phi3db_deg) ** 2, ant.a_max_db)
    a_v = -np.minimum(12.0 * ((theta_deg - ant.tilt_deg) / ant.theta3db_deg) ** 2, ant.sla_v_db)
    return -np.minimum(-(a_h + a_v), ant.a_max_db)


def angles(ant: Antenna, dx: np.ndarray, dy: np.ndarray, rx_height_m: float,
           ground_tx_m: float | None = None, ground_rx_m: np.ndarray | None = None) -> tuple[np.ndarray, np.ndarray]:
    """Horizontal angle off boresight and elevation angle below horizon for offsets (dx east, dy north)."""
    bearing = np.degrees(np.arctan2(dx, dy))  # clockwise from grid north
    phi = (bearing - ant.azimuth_deg + 180.0) % 360.0 - 180.0
    dz = ant.height_agl_m - rx_height_m
    if ground_tx_m is not None and ground_rx_m is not None:
        dz = dz + (ground_tx_m - ground_rx_m)
    d = np.hypot(dx, dy)
    theta = np.degrees(np.arctan2(dz, np.maximum(d, 1.0)))
    return phi, theta


def geometry(dx: np.ndarray, dy: np.ndarray, tx_height_m: float, rx_height_m: float,
             ground_tx_m: float | None = None, ground_rx_m: np.ndarray | None = None) -> tuple[np.ndarray, np.ndarray]:
    """Bearing from the antenna (deg clockwise from grid north) and elevation angle below horizon.

    Independent of azimuth and tilt, so the sectors of one radio source share it.
    """
    bearing = np.degrees(np.arctan2(dx, dy))
    dz = tx_height_m - rx_height_m
    if ground_tx_m is not None and ground_rx_m is not None:
        dz = dz + (ground_tx_m - ground_rx_m)
    theta = np.degrees(np.arctan2(dz, np.maximum(np.hypot(dx, dy), 1.0)))
    return bearing, theta


def rsrp_from_geometry(path_loss_db: np.ndarray, ant: Antenna, bearing_deg: np.ndarray, theta_deg: np.ndarray,
                       rx_gain_dbi: float = 0.0, losses_db: float = 0.0) -> np.ndarray:
    """RSRP (dBm) from path loss and precomputed geometry (see :func:`geometry`)."""
    pl = np.asarray(path_loss_db, dtype=np.float64)
    phi = (bearing_deg - ant.azimuth_deg + 180.0) % 360.0 - 180.0
    out = ant.rs_power_dbm + ant.max_gain_dbi + pattern_db(ant, phi, theta_deg) - pl + rx_gain_dbi - losses_db
    return np.where(pl == NODATA, NODATA, out).astype(np.float32)


def rsrp(path_loss_db: np.ndarray, ant: Antenna, dx: np.ndarray, dy: np.ndarray, rx_height_m: float = 1.5,
         rx_gain_dbi: float = 0.0, losses_db: float = 0.0,
         ground_tx_m: float | None = None, ground_rx_m: np.ndarray | None = None) -> np.ndarray:
    """RSRP (dBm) for path losses at offsets dx/dy (metres) from the antenna. Works for grids and point lists."""
    bearing, theta = geometry(dx, dy, ant.height_agl_m, rx_height_m, ground_tx_m, ground_rx_m)
    return rsrp_from_geometry(path_loss_db, ant, bearing, theta, rx_gain_dbi, losses_db)


def grid_offsets(geotransform: tuple, width: int, height: int, site_x: float, site_y: float) -> tuple[np.ndarray, np.ndarray]:
    """dx, dy (metres) of pixel centres relative to the site, for a north-up geotransform."""
    gt = geotransform
    xs = gt[0] + (np.arange(width) + 0.5) * gt[1]
    ys = gt[3] + (np.arange(height) + 0.5) * gt[5]
    return np.meshgrid(xs - site_x, ys - site_y)


def rsrp_grid(path_loss_db: np.ndarray, geotransform: tuple, site_x: float, site_y: float, ant: Antenna,
              **kw) -> np.ndarray:
    h, w = path_loss_db.shape
    dx, dy = grid_offsets(geotransform, w, h, site_x, site_y)
    return rsrp(path_loss_db, ant, dx, dy, **kw)
