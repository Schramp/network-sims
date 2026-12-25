"""Map and likelihood jobs on top of the engine (network-behaviour-mc.md §2.5, §3.5)."""

from __future__ import annotations

import json
import math
from functools import partial
from pathlib import Path

import numpy as np
from pyproj import Transformer

from ns_contracts.behaviour import (
    AreaLocation,
    BehaviourMapInputs,
    LikelihoodInputs,
    PointLocation,
    StaticDynamics,
)
from ns_contracts.grid import WGS84

from .engine import World, draw_thetas, kind_of, run_parallel


DEFAULT_MARGIN_M = 1_000.0


def lattice(xmin: float, ymin: float, xmax: float, ymax: float, step: float):
    """Pixel centres on the CRS lattice (multiples of ``step``) covering a box: (xs, ys, x0, y1)."""
    x0, y0 = math.floor(xmin / step) * step, math.floor(ymin / step) * step
    x1, y1 = math.ceil(xmax / step) * step, math.ceil(ymax / step) * step
    xs = x0 + (np.arange(round((x1 - x0) / step)) + 0.5) * step
    ys = y1 - (np.arange(round((y1 - y0) / step)) + 0.5) * step
    return xs, ys, x0, y1


def chunks_of(px: np.ndarray, py: np.ndarray, size: int) -> list[tuple[np.ndarray, np.ndarray]]:
    return [(px[i:i + size], py[i:i + size]) for i in range(0, px.size, size)]


# --- map ----------------------------------------------------------------------------------------

def reduce_map(world: World, outs: list, kind: str) -> tuple[np.ndarray, np.ndarray]:
    """Mean over draws of P(cell | x): dense (P × (K+1)) incl. no-service column, and mean ε."""
    P = outs[0].cand.shape[0]
    K = world.n
    acc = np.zeros(P * (K + 1), np.float64)
    eps = 0.0
    for o in outs:
        d = o.dist[kind].mean(axis=1)  # P × (W+1), mean over inner draws
        col = np.concatenate([np.where(o.cand >= 0, o.cand, -1), np.full((P, 1), K)], axis=1)
        ok = col >= 0
        rows = np.repeat(np.arange(P)[:, None], col.shape[1], 1)
        acc += np.bincount((rows * (K + 1) + col)[ok], weights=((1 - o.epsilon) * d)[ok], minlength=acc.size)
        eps += o.epsilon
    S = len(outs)
    dense = acc.reshape(P, K + 1) / S
    dense[:, :K] += (eps / S) / K
    return dense.astype(np.float32), np.float32(eps / S)


def run_map(inputs: BehaviourMapInputs, areas: list[tuple[dict, dict, str]], out_dir: str,
            workers: int = 1, chunk: int = 1024) -> dict:
    from ns_area import Area

    world = World([(Area(st, man), label) for st, man, label in areas], inputs.mcc, inputs.mnc, inputs.profile)
    if inputs.bbox is not None:
        b = inputs.bbox
        t = Transformer.from_crs(WGS84, world.crs, always_xy=True)
        bx, by = t.transform([b.lon_min, b.lon_max, b.lon_min, b.lon_max], [b.lat_min, b.lat_min, b.lat_max, b.lat_max])
        box = (min(bx), min(by), max(bx), max(by))
    else:
        m = min(world.areas[0].range_m, DEFAULT_MARGIN_M)  # sites' extent plus a margin
        box = (world.x.min() - m, world.y.min() - m, world.x.max() + m, world.y.max() + m)
    xs, ys, x0, y1 = lattice(*box, inputs.pixel_size_m)
    mx, my = np.meshgrid(xs, ys)
    px, py = mx.ravel(), my.ravel()
    draws = draw_thetas(world, inputs.profile, inputs.usage, inputs.sampling)
    kind = kind_of(inputs.record_type)
    parts = run_parallel((areas, inputs.mcc, inputs.mnc, inputs.profile), chunks_of(px, py, chunk), draws,
                         inputs.sampling, (kind,), partial(_map_topk, kind=kind, k=inputs.top_k), workers)
    idx = np.concatenate([p[0] for p in parts]).reshape(len(ys), len(xs), -1)
    prob = np.concatenate([p[1] for p in parts]).reshape(len(ys), len(xs), -1)
    other = np.concatenate([p[2] for p in parts]).reshape(len(ys), len(xs))
    none = np.concatenate([p[3] for p in parts]).reshape(len(ys), len(xs))

    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    tif = out / "serving-probability.tif"
    write_map(tif, world.crs, x0, y1, inputs.pixel_size_m, idx, prob, other, none)
    cells = [{"index": i, "key": k, "arfcn": c.cell.arfcn, "layer": world.layer_names[world.layer[i]]
              if world.layer[i] >= 0 else None, "x": c.x, "y": c.y, "lon": c.lon, "lat": c.lat, "colour": c.colour}
             for i, (k, c) in enumerate(zip(world.keys, world.info))]
    meta = {"crs": world.crs, "pixel_size_m": inputs.pixel_size_m, "width": len(xs), "height": len(ys),
            "origin": [x0, y1], "top_k": inputs.top_k, "record_kind": kind,
            "bands": [f"cell_{i + 1}" for i in range(inputs.top_k)] + [f"p_{i + 1}" for i in range(inputs.top_k)]
            + ["p_other", "p_none"],
            "calibration": inputs.profile.calibration, "cells": cells,
            "draws": [d.theta for d in draws]}
    js = out / "serving-probability.json"
    js.write_text(json.dumps(meta, separators=(",", ":")))
    return {"files": [(str(tif), "image/tiff; application=geotiff", "raster"), (str(js), "application/json", "table")],
            "summary": {"pixels": int(px.size), "cells": world.n, "draws": len(draws),
                        "mean_p_none": float(none.mean()), "calibration": inputs.profile.calibration}}


def _map_topk(world: World, outs: list, kind: str, k: int):
    dense, _ = reduce_map(world, outs, kind)
    K = world.n
    p_cells = dense[:, :K]
    kk = min(k, K)
    top = np.argsort(-p_cells, axis=1)[:, :kk]
    ptop = np.take_along_axis(p_cells, top, 1)
    if kk < k:
        top = np.pad(top, ((0, 0), (0, k - kk)), constant_values=-1)
        ptop = np.pad(ptop, ((0, 0), (0, k - kk)))
    other = np.clip(p_cells.sum(axis=1) - ptop.sum(axis=1), 0, None)
    return top.astype(np.int32), ptop.astype(np.float32), other.astype(np.float32), dense[:, K]


def write_map(path: Path, crs: str, x0: float, y1: float, step: float, idx, prob, other, none) -> None:
    import rasterio
    from rasterio.transform import from_origin

    h, w, k = idx.shape
    bands = [idx[..., i].astype(np.float32) for i in range(k)] + [prob[..., i] for i in range(k)] + [other, none]
    with rasterio.open(path, "w", driver="GTiff", width=w, height=h, count=len(bands), dtype="float32", crs=crs,
                       transform=from_origin(x0, y1, step, step), tiled=True, blockxsize=256, blockysize=256,
                       compress="deflate") as ds:
        for i, b in enumerate(bands, 1):
            ds.write(b, i)


# --- likelihood ---------------------------------------------------------------------------------

def hypothesis_pixels(h, crs: str, step: float) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Pixel centres (lattice) and weights p(x | H), summing to 1."""
    if not isinstance(h.dynamics, StaticDynamics):
        raise NotImplementedError(f"v0 supports static hypotheses only (hypothesis {h.id}: {h.dynamics.kind})")
    t = Transformer.from_crs(WGS84, crs, always_xy=True)
    loc = h.location
    if isinstance(loc, PointLocation):
        cx, cy = t.transform(loc.position.lon, loc.position.lat)
        r = 3 * loc.sigma_m + step
        xs, ys, _, _ = lattice(cx - r, cy - r, cx + r, cy + r, step)
        mx, my = np.meshgrid(xs, ys)
        px, py = mx.ravel(), my.ravel()
        d2 = (px - cx) ** 2 + (py - cy) ** 2
        w = np.exp(-0.5 * d2 / loc.sigma_m ** 2) * (d2 <= (3 * loc.sigma_m) ** 2)
        if w.sum() == 0:
            w[np.argmin(d2)] = 1.0
    elif isinstance(loc, AreaLocation):
        vx, vy = t.transform([p.lon for p in loc.polygon], [p.lat for p in loc.polygon])
        vx, vy = np.asarray(vx), np.asarray(vy)
        xs, ys, _, _ = lattice(vx.min(), vy.min(), vx.max(), vy.max(), step)
        mx, my = np.meshgrid(xs, ys)
        px, py = mx.ravel(), my.ravel()
        w = inside(px, py, vx, vy).astype(float)
        if w.sum() == 0:
            d2 = (px - vx.mean()) ** 2 + (py - vy.mean()) ** 2
            w[np.argmin(d2)] = 1.0
    else:
        raise NotImplementedError(f"location kind {type(loc).__name__}")
    keep = w > 0
    return px[keep], py[keep], w[keep] / w[keep].sum()


def inside(px: np.ndarray, py: np.ndarray, vx: np.ndarray, vy: np.ndarray) -> np.ndarray:
    """Even-odd point in polygon."""
    res = np.zeros(px.size, bool)
    n = len(vx)
    for i in range(n):
        j = (i - 1) % n
        cond = (vy[i] > py) != (vy[j] > py)
        xint = (vx[j] - vx[i]) * (py - vy[i]) / np.where(vy[j] == vy[i], 1e-12, vy[j] - vy[i]) + vx[i]
        res ^= cond & (px < xint)
    return res


def _likelihood_reduce(world: World, outs: list, records: list[tuple[int, str]]):
    """Per draw: P(E | x, θ_s) per point (S × P); records share each inner draw's shadowing."""
    res = []
    K = world.n
    for o in outs:
        P, N, _ = next(iter(o.dist.values())).shape
        prod = np.ones((P, N), np.float64)
        for g, kind in records:
            d = o.dist[kind]
            if g < 0:
                prob = np.zeros((P, N))
            else:
                slot = np.argmax(o.cand == g, axis=1)
                has = (o.cand == g).any(axis=1)
                prob = np.where(has[:, None], d[np.arange(P), :, slot], 0.0)
            prod *= (1 - o.epsilon) * prob + o.epsilon / K
        res.append(prod.mean(axis=1))
    return np.stack(res)


def run_likelihood(inputs: LikelihoodInputs, areas: list[tuple[dict, dict, str]], out_dir: str, workers: int = 1,
                   chunk: int = 256) -> dict:
    from ns_area import Area

    rec0 = inputs.evidence.records[0].cell
    world = World([(Area(st, man), label) for st, man, label in areas], rec0.mcc, rec0.mnc, inputs.profile)
    step = inputs.pixel_size_m
    pix: dict[tuple[int, int], int] = {}
    hyp_w = []
    for h in inputs.hypotheses:
        px, py, w = hypothesis_pixels(h, world.crs, step)
        ids = [pix.setdefault((int(round(x / step - 0.5)), int(round(y / step - 0.5))), len(pix)) for x, y in zip(px, py)]
        hyp_w.append((np.array(ids), w))
    keys = np.array(list(pix), float)
    ux, uy = (keys[:, 0] + 0.5) * step, (keys[:, 1] + 0.5) * step

    records = []
    for r in inputs.evidence.records:
        key = f"{r.cell.mcc}-{r.cell.mnc}-{r.cell.eci}"
        records.append((world.index.get(key, -1), kind_of(r.record_type)))
    kinds = tuple(sorted({k for _, k in records}))
    usages = {h.usage for h in inputs.hypotheses if h.usage is not None}
    if usages:
        raise NotImplementedError("v0: one usage profile per job (set it on the job, not per hypothesis)")
    draws = draw_thetas(world, inputs.profile, inputs.usage, inputs.sampling)
    parts = run_parallel((areas, rec0.mcc, rec0.mnc, inputs.profile), chunks_of(ux, uy, chunk), draws,
                         inputs.sampling, kinds, partial(_likelihood_reduce, records=records), workers)
    L = np.concatenate(parts, axis=1)  # S × U
    like = np.stack([L[:, ids] @ w for ids, w in hyp_w], axis=1)  # S × H
    log10 = np.log10(np.maximum(like, 1e-300))

    hyps = []
    for j, h in enumerate(inputs.hypotheses):
        hyps.append({"id": h.id, "label": h.label, "pixels": int(hyp_w[j][0].size),
                     "log10_likelihood": summary(log10[:, j])})
    pairs = []
    for a in range(len(hyps)):
        for b in range(a + 1, len(hyps)):
            pairs.append({"numerator": hyps[a]["id"], "denominator": hyps[b]["id"],
                          "log10_lr": summary(log10[:, a] - log10[:, b])})
    unknown = [r.cell.eci for r, (g, _) in zip(inputs.evidence.records, records) if g < 0]
    result = {"calibration": inputs.profile.calibration, "records": len(records),
              "records_not_in_area": len(unknown), "hypotheses": hyps, "pairs": pairs,
              "draws": [{"theta": d.theta, "log10_likelihood": {h["id"]: float(log10[d.s, j])
                                                               for j, h in enumerate(hyps)}} for d in draws]}
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    path = out / "likelihood.json"
    path.write_text(json.dumps(result, indent=1))
    return {"files": [(str(path), "application/json", "table")],
            "summary": {"hypotheses": hyps, "pairs": pairs, "calibration": inputs.profile.calibration}}


def summary(v: np.ndarray) -> dict:
    v = np.asarray(v, float)
    return {"median": float(np.median(v)), "mean": float(v.mean()), "q05": float(np.quantile(v, 0.05)),
            "q95": float(np.quantile(v, 0.95)), "sd": float(v.std(ddof=1)) if v.size > 1 else 0.0,
            "mc_se": float(v.std(ddof=1) / math.sqrt(v.size)) if v.size > 1 else None, "draws": int(v.size)}
