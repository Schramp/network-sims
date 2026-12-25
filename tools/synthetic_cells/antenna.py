"""Antenna priors for generated cell lists: downtilt, vertical / horizontal beamwidth, side-lobe floors.

Settings come from a YAML file with named settings sets (``antenna-settings.yaml``); one set is
chosen per run, so alternatives can be compared by name. Design and sources:
docs/components/antenna-priors.md.

Tilt models:

- ``prior``: tilt drawn from a fixed distribution (independent of geometry).
- ``geometric``: planning rule, upper −3 dB edge aimed at a coverage edge κ·D away::

      tilt = g·θ3dB/2 + atan((h − h_rx) / (κ·D)) + δ + ε,   truncated to [lo, hi]

  g = edge fraction (1: upper −3 dB edge at the coverage edge, 0: beam centre), h = antenna
  height, D = distance to the nearest other site of the same operator with a cell in the same
  band group, ignoring sites within ``colocated_m`` (other antennas of the same mast / rooftop), κ ~ prior per operator, δ ~ prior per operator and band group (offset of
  the band group), ε ~ prior per cell.

Draw hierarchy (all seeded from the run seed, so a list is reproducible):

- per operator: κ, δ per band group (central values unless ``operator_hyperparameters: draw``);
- per (site, band group): vertical / horizontal beamwidth, side-lobe floors (one antenna type);
- per cell: ε.

The drawn values are the synthetic "truth". Each cell's tilt is stored as an Estimate with the
set's ``estimate_sd`` and truncation bounds, so Monte Carlo consumers draw around it within the
physical range.
"""

from __future__ import annotations

import hashlib
import math
import random
from pathlib import Path

import yaml

from ns_contracts import Cell, Estimate, Pattern3GPP, Site, Source


def load_settings(spec: str) -> tuple[str, dict, str]:
    """``path[:name]`` -> (name, settings, sha256 of the file). Without a name the file's default."""
    path, _, name = spec.partition(":")
    raw = Path(path).read_bytes()
    doc = yaml.safe_load(raw)
    name = name or doc["default"]
    if name not in doc["settings"]:
        raise SystemExit(f"antenna settings '{name}' not in {path}: {sorted(doc['settings'])}")
    return name, doc["settings"][name], hashlib.sha256(raw).hexdigest()


def central(spec) -> float:
    """Central value of a distribution spec (mean / median / midpoint; mixtures: weighted mean)."""
    if isinstance(spec, (int, float)):
        return float(spec)
    d = spec["dist"]
    if d == "fixed":
        return float(spec["value"])
    if d == "normal":
        return min(max(spec["mean"], spec.get("lo", -math.inf)), spec.get("hi", math.inf))
    if d == "lognormal":
        return float(spec["median"])
    if d == "uniform":
        return (spec["lo"] + spec["hi"]) / 2
    if d == "mixture":
        w = sum(c["w"] for c in spec["components"])
        return sum(c["w"] * central(c["of"]) for c in spec["components"]) / w
    raise ValueError(f"unknown dist {d!r}")


def sample(spec, rng: random.Random) -> float:
    """Draw from a distribution spec: a number (fixed), or {dist: normal|lognormal|uniform|mixture, ...}."""
    if isinstance(spec, (int, float)):
        return float(spec)
    d = spec["dist"]
    if d == "fixed":
        return float(spec["value"])
    if d == "normal":
        lo, hi = spec.get("lo", -math.inf), spec.get("hi", math.inf)
        for _ in range(1000):
            v = rng.gauss(spec["mean"], spec["sd"])
            if lo <= v <= hi:
                return v
        return min(max(spec["mean"], lo), hi)
    if d == "lognormal":
        return spec["median"] * math.exp(rng.gauss(0.0, spec["sigma_log"]))
    if d == "uniform":
        return rng.uniform(spec["lo"], spec["hi"])
    if d == "mixture":
        comps = spec["components"]
        u = rng.random() * sum(c["w"] for c in comps)
        for c in comps:
            u -= c["w"]
            if u <= 0:
                return sample(c["of"], rng)
        return sample(comps[-1]["of"], rng)
    raise ValueError(f"unknown dist {d!r}")


def band_group(settings: dict, mhz: float) -> dict:
    for g in settings["groups"]:
        if g["mhz"][0] <= mhz < g["mhz"][1]:
            return g
    raise ValueError(f"{mhz} MHz in no band group of the antenna settings")


def _xy(sites: list[Site]) -> dict[str, tuple[float, float]]:
    """Local metric coordinates (equirectangular around the mean latitude; fine at area scale)."""
    lat0 = math.radians(sum(s.position.lat for s in sites) / max(len(sites), 1))
    r = 6_371_000.0
    return {s.id: (math.radians(s.position.lon) * r * math.cos(lat0), math.radians(s.position.lat) * r) for s in sites}


def nearest_spacing(sites: list[Site], cells: list[Cell], settings: dict) -> dict[tuple[str, str], float]:
    """(site id, band group) -> distance to the nearest other site of the same operator in that group."""
    xy = _xy(sites)
    members: dict[tuple[str, str], set[str]] = {}
    for c in cells:
        members.setdefault((c.id.mnc, band_group(settings, c.frequency_mhz)["name"]), set()).add(c.site_id)
    default = float(settings.get("default_spacing_m", 3000.0))
    colocated = float(settings.get("colocated_m", 0.0))
    out = {}
    for (mnc, g), ids in members.items():
        ids = sorted(ids)
        for a in ids:
            ax, ay = xy[a]
            d = min((dd for b in ids if b != a and (dd := math.hypot(ax - xy[b][0], ay - xy[b][1])) > colocated),
                    default=default)
            out[(a, g)] = max(d, float(settings.get("min_spacing_m", 50.0)))
    return out


def apply(sites: list[Site], cells: list[Cell], settings: dict, seed: int) -> tuple[list[Cell], dict]:
    """Cells with tilt and pattern from the settings; plus summary statistics."""
    spacing = nearest_spacing(sites, cells, settings)
    per_op: dict[str, dict] = {}
    per_antenna: dict[tuple[str, str], dict] = {}
    out, stats = [], {}
    for c in cells:
        g = band_group(settings, c.frequency_mhz)
        name = g["name"]
        op = per_op.setdefault(c.id.mnc, {"rng": random.Random(f"{seed}:antenna:op:{c.id.mnc}")})
        # per-operator hyperparameters: drawn ("draw") or at their central value ("central", default):
        # one synthetic truth should be typical; their uncertainty stays in the cells' tilt estimate
        pick = sample if settings.get("operator_hyperparameters", "central") == "draw" else (lambda spec, _rng: central(spec))
        if "kappa" not in op:
            op["kappa"] = pick(settings.get("kappa", 1.0), op["rng"])
        if ("delta", name) not in op:
            op[("delta", name)] = pick(g["tilt"].get("offset_deg", 0.0), op["rng"])
        key = (c.site_id, name)
        if key not in per_antenna:
            rng = random.Random(f"{seed}:antenna:site:{c.site_id}:{name}")
            per_antenna[key] = {k: sample(g[k], rng) for k in ("vertical_hpbw_deg", "horizontal_hpbw_deg", "sla_v_db", "a_max_db")}
        ant = per_antenna[key]
        rng = random.Random(f"{seed}:antenna:cell:{c.id.mnc}:{c.id.eci}:{c.arfcn}")
        t = g["tilt"]
        lo, hi = t.get("bounds", [None, None])
        if t["model"] == "prior":
            tilt = sample(t["prior"], rng)
        elif t["model"] == "geometric":
            h = c.height_agl_m.value - float(settings.get("rx_height_m", 1.5))
            d = op["kappa"] * spacing[key]
            tilt = float(t.get("edge_fraction", 1.0)) * ant["vertical_hpbw_deg"] / 2 + math.degrees(math.atan2(max(h, 0.0), d)) + op[("delta", name)] \
                + sample(t.get("noise_deg", 0.0), rng)
        else:
            raise ValueError(f"unknown tilt model {t['model']!r}")
        clipped_lo = lo is not None and tilt < lo
        clipped_hi = hi is not None and tilt > hi
        tilt = min(max(tilt, -math.inf if lo is None else lo), math.inf if hi is None else hi)
        directional = c.pattern.phi3db_deg < 360 if c.pattern is not None else True
        pattern = Pattern3GPP(phi3db_deg=round(ant["horizontal_hpbw_deg"], 1) if directional else 360.0,
                              theta3db_deg=round(ant["vertical_hpbw_deg"], 2),
                              a_max_db=round(ant["a_max_db"], 1), sla_v_db=round(ant["sla_v_db"], 1))
        est = Estimate(value=round(tilt, 1), dist="normal", spread=t["estimate_sd"], source=Source.prior,
                       lo=lo, hi=hi)
        out.append(c.model_copy(update={"tilt_deg": est, "pattern": pattern}))
        s = stats.setdefault(name, {"cells": 0, "tilt_sum": 0.0, "vhpbw_sum": 0.0, "spacing": [], "clipped_lo": 0,
                                    "clipped_hi": 0, "tilts": []})
        s["cells"] += 1
        s["tilt_sum"] += tilt
        s["vhpbw_sum"] += ant["vertical_hpbw_deg"]
        s["spacing"].append(spacing[key])
        s["clipped_lo"] += clipped_lo
        s["clipped_hi"] += clipped_hi
        s["tilts"].append(tilt)
    summary = {}
    for name, s in stats.items():
        sp, tl = sorted(s["spacing"]), sorted(s["tilts"])
        q = lambda v, f: round(v[min(int(f * len(v)), len(v) - 1)], 1)
        summary[name] = {"cells": s["cells"], "mean_tilt_deg": round(s["tilt_sum"] / s["cells"], 2),
                         "tilt_q10_q50_q90": [q(tl, 0.1), q(tl, 0.5), q(tl, 0.9)],
                         "mean_vertical_hpbw_deg": round(s["vhpbw_sum"] / s["cells"], 2),
                         "spacing_q10_q50_q90_m": [round(q(sp, 0.1)), round(q(sp, 0.5)), round(q(sp, 0.9))],
                         "clipped_lo": s["clipped_lo"], "clipped_hi": s["clipped_hi"]}
    summary["kappa"] = {k: round(v["kappa"], 3) for k, v in sorted(per_op.items())}
    return out, summary
