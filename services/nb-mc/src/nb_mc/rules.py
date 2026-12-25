"""Cell-selection rules as vectorised Markov chains (network-behaviour-mc.md §3.3).

Arrays are batches of B independent chains (pixels × inner draws) over C candidate slots.
A slot holds one cell; padding slots have RSRP −inf. State = slot index, −1 = no service.

Idle (TS 36.304, simplified):
- higher-priority layers (measured with probability ``hp_measure_p`` per step): a cell with
  Srxlev > threshX,High wins; highest priority first, then strongest;
- lower-priority layers when serving Srxlev < threshServing,Low and the target Srxlev > threshX,Low;
- equal priority (own layer measured when Srxlev ≤ s_IntraSearch, other equal-priority layers
  when ≤ s_NonIntraSearch): ranking R_n − Qoffset > R_s + Qhyst;
- a target must persist ``tre_steps`` consecutive steps (Treselection);
- fresh cell selection when the serving cell is unsuitable, and at random "reset" events
  (connection release with redirection, loss of service) that make long dwells forget their start.

Connected (simplified): A4-type steering to a preferred layer when its best cell exceeds a
threshold; A3 within the serving layer (offset + hysteresis); both with time-to-trigger.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

NEG = np.float32(-np.inf)


@dataclass(frozen=True)
class Slots:
    """Candidate slots per chain (B × C); ``layer`` −1 for padding."""

    base: np.ndarray  # mean + bias + device + shadowing (fixed over time), −inf for padding
    layer: np.ndarray  # int
    prio: np.ndarray  # per slot, from its layer
    qmin: np.ndarray
    txh: np.ndarray
    txl: np.ndarray
    qoff: np.ndarray


@dataclass(frozen=True)
class IdleParams:
    q_hyst: float
    thresh_serving_low: float
    s_intra: float
    s_nonintra: float
    tre_steps: int
    reset_p: float  # per step
    hp_measure_p: float  # per step


@dataclass(frozen=True)
class ConnParams:
    a3: float  # offset + hysteresis
    ttt_steps: int
    pref_layer: int  # −1: no steering
    a4_dbm: float


def _argmax_masked(score: np.ndarray, mask: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    s = np.where(mask, score, NEG)
    return s.argmax(axis=1), mask.any(axis=1)


def select(R: np.ndarray, sl: Slots) -> np.ndarray:
    """Cell selection: best cell on the highest-priority layer with Srxlev > threshX,High, else the strongest suitable."""
    srx = R - sl.qmin
    suitable = np.isfinite(R) & (srx > 0)
    t1, any1 = _argmax_masked(sl.prio * 1000.0 + R, suitable & (srx > sl.txh))
    t2, any2 = _argmax_masked(R, suitable)
    return np.where(any1, t1, np.where(any2, t2, -1))


def idle_step(R: np.ndarray, sl: Slots, state: np.ndarray, pend: np.ndarray, cnt: np.ndarray, p: IdleParams,
              rng: np.random.Generator) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    B, C = R.shape
    ar = np.arange(B)
    srx = R - sl.qmin
    suitable = np.isfinite(R) & (srx > 0)
    has = state >= 0
    s = np.where(has, state, 0)
    Rs, srxs, ps, ls = R[ar, s], srx[ar, s], sl.prio[ar, s], sl.layer[ar, s]
    serving_ok = has & np.isfinite(Rs) & (srxs > 0)
    slot = np.arange(C)[None, :]

    measure_hp = rng.random(B) < p.hp_measure_p
    hp = suitable & (sl.prio > ps[:, None]) & (srx > sl.txh) & measure_hp[:, None]
    t_hp, any_hp = _argmax_masked(sl.prio * 1000.0 + R, hp)

    weak = srxs < p.thresh_serving_low
    lp = suitable & (sl.prio < ps[:, None]) & (srx > sl.txl) & weak[:, None]
    t_lp, any_lp = _argmax_masked(sl.prio * 1000.0 + R, lp)

    same = sl.layer == ls[:, None]
    measured = np.where(same, (srxs <= p.s_intra)[:, None], (srxs <= p.s_nonintra)[:, None])
    eq = suitable & (sl.prio == ps[:, None]) & measured & (slot != s[:, None])
    rank = R - np.where(same, 0.0, sl.qoff)
    t_eq, any_eq = _argmax_masked(rank, eq)
    better = any_eq & (rank[ar, t_eq] > Rs + p.q_hyst)

    target = np.where(any_hp, t_hp, np.where(any_lp, t_lp, np.where(better, t_eq, -1)))
    target = np.where(serving_ok, target, -1)
    cnt = np.where((target >= 0) & (target == pend), cnt + 1, np.where(target >= 0, 1, 0))
    pend = target
    resel = (target >= 0) & (cnt >= p.tre_steps)
    new = np.where(resel, target, state)
    cnt = np.where(resel, 0, cnt)

    need = ~serving_ok | (rng.random(B) < p.reset_p)
    new = np.where(need, select(R, sl), new)
    return new, pend, cnt


def connected_step(R: np.ndarray, sl: Slots, state: np.ndarray, pend: np.ndarray, cnt: np.ndarray,
                   p: ConnParams) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    B, _ = R.shape
    ar = np.arange(B)
    has = state >= 0
    s = np.where(has, state, 0)
    Rs, ls = R[ar, s], sl.layer[ar, s]
    valid = np.isfinite(R)
    if p.pref_layer >= 0:
        steer = valid & (sl.layer == p.pref_layer) & (R > p.a4_dbm) & (ls != p.pref_layer)[:, None]
        t_st, any_st = _argmax_masked(R, steer)
    else:
        t_st, any_st = np.zeros(B, int), np.zeros(B, bool)
    a3 = valid & (sl.layer == ls[:, None]) & (R > (Rs + p.a3)[:, None])
    t_a3, any_a3 = _argmax_masked(R, a3)
    target = np.where(has, np.where(any_st, t_st, np.where(any_a3, t_a3, -1)), -1)
    cnt = np.where((target >= 0) & (target == pend), cnt + 1, np.where(target >= 0, 1, 0))
    pend = target
    ho = (target >= 0) & (cnt >= p.ttt_steps)
    return np.where(ho, target, state), pend, np.where(ho, 0, cnt)


def _occupancy(acc: np.ndarray, state: np.ndarray, C: int) -> None:
    """acc (B × (C+1)) += one-hot(state), column C = no service."""
    col = np.where(state >= 0, state, C)
    acc += np.bincount(np.arange(state.size) * (C + 1) + col, minlength=acc.size).reshape(acc.shape)


@dataclass(frozen=True)
class ChainResult:
    idle: np.ndarray  # B × (C+1): time-averaged idle-camped distribution
    snapshots: np.ndarray  # J × B: idle states at connection set-up moments
    connected: np.ndarray  # B × (C+1): long-connection distribution


def run_chains(sl: Slots, sigma_f: float, idle: IdleParams, conn: ConnParams, burn_in: int, steps: int,
               n_snap: int, conn_steps: int, rng: np.random.Generator) -> ChainResult:
    B, C = sl.base.shape

    def rsrp() -> np.ndarray:
        if sigma_f <= 0:
            return sl.base
        return sl.base + np.float32(sigma_f) * rng.standard_normal((B, C), dtype=np.float32)

    state = select(rsrp(), sl)
    pend = np.full(B, -1)
    cnt = np.zeros(B, int)
    occ = np.zeros((B, C + 1), np.float32)
    snap_at = set(np.linspace(burn_in, burn_in + steps - 1, n_snap).astype(int).tolist())
    snaps = []
    for k in range(burn_in + steps):
        state, pend, cnt = idle_step(rsrp(), sl, state, pend, cnt, idle, rng)
        if k >= burn_in:
            _occupancy(occ, state, C)
        if k in snap_at:
            snaps.append(state.copy())
    occ /= steps

    cs, cp, cc = snaps[0].copy(), np.full(B, -1), np.zeros(B, int)
    cocc = np.zeros((B, C + 1), np.float32)
    burn_c = conn_steps // 5
    for k in range(burn_c + conn_steps):
        cs, cp, cc = connected_step(rsrp(), sl, cs, cp, cc, conn)
        if k >= burn_c:
            _occupancy(cocc, cs, C)
    cocc /= conn_steps
    return ChainResult(occ, np.stack(snaps), cocc)


def after_setup(sl: Slots, sigma_f: float, conn: ConnParams, chains: ChainResult, tau_steps: int,
                rng: np.random.Generator, max_work: int = 160) -> np.ndarray:
    """Distribution of the serving cell τ after connection set-up from idle (B × (C+1)).

    Control variate: idle distribution + mean change (one-hot(after) − one-hot(before)) over the
    snapshots, so the estimate is exact where no handover happens.
    """
    B, C = sl.base.shape
    out = chains.idle.copy()
    if tau_steps <= 0:
        return out
    snaps = chains.snapshots
    j_use = max(2, min(len(snaps), max_work // tau_steps))
    idx = np.linspace(0, len(snaps) - 1, j_use).astype(int)
    delta = np.zeros((B, C + 1), np.float32)
    for j in idx:
        s0 = snaps[j]
        s, p, c = s0.copy(), np.full(B, -1), np.zeros(B, int)
        for _ in range(tau_steps):
            R = sl.base + np.float32(sigma_f) * rng.standard_normal((B, C), dtype=np.float32) if sigma_f > 0 else sl.base
            s, p, c = connected_step(R, sl, s, p, c, conn)
        changed = s != s0
        if changed.any():
            rows = np.nonzero(changed)[0]
            delta[rows, np.where(s[rows] >= 0, s[rows], C)] += 1
            delta[rows, np.where(s0[rows] >= 0, s0[rows], C)] -= 1
    out += delta / len(idx)
    np.clip(out, 0, None, out=out)
    out /= np.maximum(out.sum(axis=1, keepdims=True), 1e-12)
    return out
