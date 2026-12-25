"""Monte Carlo engine: outer parameter draws × inner fading draws → P(cell | x) and P(E | H).

network-behaviour-mc.md §3–4. v0: static dynamics; records of one static hypothesis share the
shadowing realisation (inner draw) and differ in temporal fluctuation and regime.
"""

from __future__ import annotations

import math
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, replace
from multiprocessing import get_context

import numpy as np

from ns_area import Area, PathLossCache
from ns_area.sampling import cell_geometry
from ns_contracts import Cell
from ns_contracts.behaviour import Sampling, StatisticsProfile, UsageProfile
from ns_contracts.priors import prior_from_estimate
from ns_linkbudget import Antenna, rsrp_from_geometry

from .priors import draw, draw_all, priors_of
from .rules import ConnParams, IdleParams, Slots, after_setup, run_chains

TOP_CANDIDATES = 16
RECORD_KINDS = ("delay", "data", "connected")  # τ = record delay / τ = burst + inactivity / long connection


def kind_of(record_type: str | None) -> str:
    return {"voice_end": "connected", "data": "data"}.get(record_type or "", "delay")


def seed_of(*parts: int) -> np.random.SeedSequence:
    return np.random.SeedSequence([int(p) & 0xFFFFFFFF for p in parts])


# --- world: the operator's cells over one or more model areas -----------------------------------

class World:
    """Operator cells (global index over all model areas) with layer, site and source structure."""

    def __init__(self, areas: list[tuple[Area, str]], mcc: str, mnc: str, profile: StatisticsProfile):
        self.areas = [a for a, _ in areas]
        self.labels = [m for _, m in areas]
        crs = {a.crs for a in self.areas}
        if len(crs) != 1:
            raise ValueError(f"model areas differ in analysis CRS: {sorted(crs)}")
        self.crs = crs.pop()
        self.mcc, self.mnc = mcc, mnc
        info = {}
        for a in self.areas:
            for c in a.cells:
                if c.cell.id.mcc == mcc and c.mnc == mnc:
                    info.setdefault(c.key, c)
        if not info:
            raise ValueError(f"no cells of operator {mcc}-{mnc} in the areas")
        self.keys = sorted(info)
        self.index = {k: i for i, k in enumerate(self.keys)}
        self.info = [info[k] for k in self.keys]
        self.cells: list[Cell] = [c.cell for c in self.info]
        self.layer_names = [layer.name for layer in profile.idle.layers]
        self.layer = np.array([self._layer(c.arfcn, profile) for c in self.cells], np.int64)
        sites: dict[tuple, int] = {}
        sources: dict[tuple, int] = {}
        site, source = [], []
        for c in self.info:
            sk = (round(c.x), round(c.y))
            site.append(sites.setdefault(sk, len(sites)))
            source.append(sources.setdefault((sk, c.cell.frequency_mhz, c.antenna.height_agl_m), len(sources)))
        self.site = np.array(site, np.int64)
        self.source = np.array(source, np.int64)
        self.x = np.array([c.x for c in self.info])
        self.y = np.array([c.y for c in self.info])

    @staticmethod
    def _layer(arfcn: int, profile: StatisticsProfile) -> int:
        for i, layer in enumerate(profile.idle.layers):
            if any(lo <= arfcn <= hi for lo, hi in layer.arfcn_ranges):
                return i
        return -1

    @property
    def n(self) -> int:
        return len(self.keys)

    def geometry(self, cache: PathLossCache, px: np.ndarray, py: np.ndarray) -> list[list[tuple]]:
        """Per model area: (global cell, point indices, path loss, bearing, elevation) for the operator's cells."""
        out = []
        for a in self.areas:
            entries = []
            for i, where, pl, bearing, theta in cell_geometry(a, cache, px, py, self.mnc):
                g = self.index.get(a.cells[i].key)
                if g is not None and self.layer[g] >= 0:
                    entries.append((g, where, pl, bearing, theta))
            out.append(entries)
        return out


# --- outer draws θ_s ----------------------------------------------------------------------------

@dataclass(frozen=True)
class Draw:
    s: int
    theta: dict  # flat named parameters (stored for sensitivity analysis)
    model: int  # index into World.areas
    antennas: list[Antenna]  # per global cell (drawn azimuth / tilt / power; height at its central value)


def draw_thetas(world: World, profile: StatisticsProfile, usage: UsageProfile, sampling: Sampling) -> list[Draw]:
    prof_priors = priors_of(profile)
    usage_priors = {f"usage.{k}": v for k, v in priors_of(usage).items()}
    stats = {m.label: m for m in profile.models}
    missing = [m for m in world.labels if m not in stats]
    if missing:
        raise ValueError(f"profile has no statistics for models {missing}")
    w = np.array([stats[m].weight for m in world.labels], float)
    out = []
    for s in range(sampling.outer_draws):
        rng = np.random.default_rng(seed_of(sampling.seed, s, 0))
        theta = draw_all(prof_priors, rng)
        theta.update(draw_all(usage_priors, rng))
        model = int(rng.choice(len(w), p=w / w.sum()))
        theta["model"] = world.labels[model]
        ants = []
        for c, info in zip(world.cells, world.info):
            ants.append(replace(info.antenna, azimuth_deg=draw(prior_from_estimate(c.azimuth_deg), rng),
                                tilt_deg=draw(prior_from_estimate(c.tilt_deg), rng),
                                rs_power_dbm=draw(prior_from_estimate(c.rs_power_dbm), rng)))
        out.append(Draw(s, theta, model, ants))
    return out


@dataclass(frozen=True)
class Params:
    prio: np.ndarray  # per layer
    qmin: np.ndarray
    txh: np.ndarray
    txl: np.ndarray
    qoff: np.ndarray
    idle: IdleParams
    conn: ConnParams
    sigma: float
    rho_site: float
    rho_band: float
    sigma_f: float
    offset_db: float  # model bias + device offset
    epsilon: float
    p_connected: float  # probability that the phone was already connected
    tau_steps: dict  # per record kind


def params(theta: dict, world: World, sampling: Sampling) -> Params:
    t = theta
    L = world.layer_names
    lay = lambda f, default=None: np.array([float(t.get(f"idle.layers.{n}.{f}", default)) for n in L])
    pref = t["connected.preferred_layer"]
    rate = t["usage.burst_rate_per_h"] / 3600.0
    conn_len = t["usage.burst_duration_s"] + t["connected.inactivity_timer_s"]
    dt = sampling.connected_step_s
    return Params(
        prio=lay("priority"), qmin=lay("q_rxlevmin_dbm"), txh=lay("thresh_x_high_db"), txl=lay("thresh_x_low_db"),
        qoff=lay("q_offset_freq_db", 0.0),
        idle=IdleParams(
            q_hyst=t["idle.q_hyst_db"], thresh_serving_low=t["idle.thresh_serving_low_db"],
            s_intra=t["idle.s_intrasearch_db"], s_nonintra=t["idle.s_nonintrasearch_db"],
            tre_steps=max(1, round(t["idle.t_reselection_s"] / sampling.step_s)),
            reset_p=min(1.0, t["idle.reset_rate_per_h"] * sampling.step_s / 3600.0),
            hp_measure_p=min(1.0, sampling.step_s / 60.0)),
        conn=ConnParams(a3=t["connected.a3_offset_db"] + t["connected.hysteresis_db"],
                        ttt_steps=max(1, round(t["connected.time_to_trigger_s"] / dt)),
                        pref_layer=L.index(pref) if isinstance(pref, str) and pref in L else -1,
                        a4_dbm=t["connected.a4_threshold_dbm"]),
        sigma=t["shadowing.sigma_db"], rho_site=min(max(t["shadowing.site_correlation"], 0.0), 1.0),
        rho_band=min(max(t["shadowing.band_correlation"], 0.0), 1.0), sigma_f=t["shadowing.temporal_sigma_db"],
        offset_db=t[f"models.{t['model']}.bias_db"] + t["device_offset_db"],
        epsilon=min(max(t["epsilon"], 0.0), 1.0),
        p_connected=1.0 - math.exp(-rate * conn_len),
        tau_steps={"delay": max(0, round(t["usage.record_delay_s"] / dt)), "data": max(0, round(conn_len / dt))},
    )


# --- one chunk of pixels under one draw ---------------------------------------------------------

def mean_rsrp(world: World, geo_model: list[tuple], ants: list[Antenna], n_points: int) -> np.ndarray:
    m = np.full((n_points, world.n), -np.inf, np.float32)
    for g, where, pl, bearing, theta in geo_model:
        m[where, g] = rsrp_from_geometry(pl, ants[g], bearing, theta)
    return m


def candidates(world: World, mean: np.ndarray, prune_db: float, top: int = TOP_CANDIDATES) -> np.ndarray:
    """Candidate cells per point (P × W, −1 = none): strongest ``top`` within ``prune_db`` of the best,
    plus the best cell of every layer (priority layers may win while weaker)."""
    P, K = mean.shape
    k = min(top, K)
    part = np.argpartition(-mean, k - 1, axis=1)[:, :k] if k < K else np.tile(np.arange(K), (P, 1))
    best = mean.max(axis=1, keepdims=True)
    vals = np.take_along_axis(mean, part, 1)
    part = np.where(np.isfinite(vals) & (vals >= best - prune_db), part, -1)
    cols = [part]
    for li in range(len(world.layer_names)):
        ml = np.where(world.layer[None, :] == li, mean, -np.inf)
        a = ml.argmax(axis=1)
        cols.append(np.where(np.isfinite(ml[np.arange(P), a]), a, -1)[:, None])
    cand = np.concatenate(cols, axis=1)
    W = cand.shape[1]
    for j in range(1, W):  # drop duplicates (a cell must have one slot: one shadowing value)
        dup = (cand[:, :j] == cand[:, j:j + 1]).any(axis=1)
        cand[:, j] = np.where(dup, -1, cand[:, j])
    return cand


def _first_same(ids: np.ndarray) -> np.ndarray:
    """Per slot: first slot in the row with the same id (shared shadowing component)."""
    P, W = ids.shape
    first = np.tile(np.arange(W), (P, 1))
    for j in range(1, W):
        for i in range(j):
            hit = (ids[:, i] == ids[:, j]) & (first[:, j] == j) & (ids[:, j] >= 0)
            first[:, j] = np.where(hit, i, first[:, j])
    return first


@dataclass(frozen=True)
class ChunkOut:
    cand: np.ndarray  # P × W global cell per slot (−1 none)
    dist: dict  # record kind -> (P, N, W+1) distribution over slots (+ no service)
    epsilon: float


def simulate_chunk(world: World, geo: list[list[tuple]], d: Draw, sampling: Sampling, kinds: tuple[str, ...],
                   n_points: int, chunk_id: int) -> ChunkOut:
    p = params(d.theta, world, sampling)
    rng = np.random.default_rng(seed_of(sampling.seed, d.s, 1, chunk_id))
    mean = mean_rsrp(world, geo[d.model], d.antennas, n_points)
    mean += np.float32(p.offset_db)
    cand = candidates(world, mean, sampling.prune_db)
    P, W = cand.shape
    N = sampling.inner_draws
    valid = cand >= 0
    cs = np.where(valid, cand, 0)
    mslot = np.where(valid, np.take_along_axis(mean, cs, 1), -np.inf).astype(np.float32)
    layer = np.where(valid, world.layer[cs], -1)
    site_first = _first_same(np.where(valid, world.site[cs], -1))
    src_first = _first_same(np.where(valid, world.source[cs], -1))

    rep = lambda a: np.repeat(a, N, axis=0)
    B = P * N
    zc = rng.standard_normal((B, 1), dtype=np.float32)
    zsite = np.take_along_axis(rng.standard_normal((B, W), dtype=np.float32), rep(site_first), 1)
    zsrc = np.take_along_axis(rng.standard_normal((B, W), dtype=np.float32), rep(src_first), 1)
    shadow = p.sigma * (math.sqrt(p.rho_site) * zc + math.sqrt(1 - p.rho_site) * (
        math.sqrt(p.rho_band) * zsite + math.sqrt(1 - p.rho_band) * zsrc))
    base = (rep(mslot) + shadow).astype(np.float32)
    lb = rep(layer)
    li = np.where(lb >= 0, lb, 0)
    pad = lambda arr, fill: np.where(lb >= 0, arr[li], fill).astype(np.float32)
    slots = Slots(base=base, layer=lb, prio=pad(p.prio, -1e3), qmin=pad(p.qmin, 0.0), txh=pad(p.txh, 0.0),
                  txl=pad(p.txl, 0.0), qoff=pad(p.qoff, 0.0))
    chains = run_chains(slots, p.sigma_f, p.idle, p.conn, sampling.burn_in, sampling.chain_steps,
                        sampling.snapshots, sampling.connected_steps, rng)
    dist = {}
    for kind in kinds:
        if kind == "connected" or p.tau_steps[kind] >= sampling.connected_steps:
            dk = chains.connected  # long connections: the connected-regime distribution
        else:
            dk = p.p_connected * chains.connected + (1 - p.p_connected) * after_setup(
                slots, p.sigma_f, p.conn, chains, p.tau_steps[kind], rng)
        dist[kind] = dk.reshape(P, N, W + 1)
    return ChunkOut(cand, dist, p.epsilon)


# --- parallel driver ----------------------------------------------------------------------------

_W: dict = {}


def _init(world_args: tuple, cache_items: int) -> None:
    areas, mcc, mnc, profile = world_args
    _W["world"] = World([(Area(st, man), label) for st, man, label in areas], mcc, mnc, profile)
    _W["cache"] = PathLossCache(cache_items)


def _run_chunk(args: tuple):
    chunk_id, px, py, draws, sampling, kinds, reducer = args
    world, cache = _W["world"], _W["cache"]
    geo = world.geometry(cache, px, py)
    return chunk_id, reducer(world, [simulate_chunk(world, geo, d, sampling, kinds, px.size, chunk_id) for d in draws])


def run_parallel(world_args: tuple, chunks: list[tuple[np.ndarray, np.ndarray]], draws: list[Draw],
                 sampling: Sampling, kinds: tuple[str, ...], reducer, workers: int, cache_items: int = 1500) -> list:
    """Apply ``reducer(world, [ChunkOut per draw])`` to every chunk; results in chunk order."""
    jobs = [(i, px, py, draws, sampling, kinds, reducer) for i, (px, py) in enumerate(chunks)]
    if workers <= 1:
        _init(world_args, cache_items)
        res = [_run_chunk(j) for j in jobs]
    else:
        with ProcessPoolExecutor(workers, mp_context=get_context("spawn"), initializer=_init,
                                 initargs=(world_args, cache_items)) as pool:
            res = list(pool.map(_run_chunk, jobs))
    return [r for _, r in sorted(res, key=lambda t: t[0])]
