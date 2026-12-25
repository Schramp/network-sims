import math

import numpy as np

from nb_mc.rules import ConnParams, IdleParams, Slots, connected_step, idle_step, run_chains, select

IDLE = IdleParams(q_hyst=4, thresh_serving_low=6, s_intra=62, s_nonintra=10, tre_steps=1, reset_p=0.0,
                  hp_measure_p=1.0)
CONN = ConnParams(a3=3, ttt_steps=2, pref_layer=-1, a4_dbm=-110)


def slots(base, layer=None, prio=None, txh=10.0):
    base = np.atleast_2d(np.asarray(base, np.float32))
    B, C = base.shape
    layer = np.zeros((B, C), int) if layer is None else np.broadcast_to(np.asarray(layer), (B, C))
    prio = np.full((B, C), 3.0) if prio is None else np.broadcast_to(np.asarray(prio, float), (B, C))
    z = np.zeros((B, C), np.float32)
    return Slots(base=base, layer=layer, prio=prio, qmin=z - 124, txh=z + txh, txl=z + 8, qoff=z)


def step(sl, state, n=1):
    rng = np.random.default_rng(0)
    s, p, c = np.asarray(state), np.full(len(state), -1), np.zeros(len(state), int)
    for _ in range(n):
        s, p, c = idle_step(sl.base, sl, s, p, c, IDLE, rng)
    return s


def test_hysteresis_keeps_camped_cell():
    sl = slots([[-90, -88], [-90, -80]])  # B 2 dB better (< Qhyst 4) / 10 dB better
    assert step(sl, [0, 0], 3).tolist() == [0, 1]


def test_higher_priority_layer_wins_while_weaker():
    # cell 1: higher priority, 15 dB weaker but Srxlev (−95+124 = 29) > threshX,High
    sl = slots([[-80, -95]], layer=[0, 1], prio=[3, 5])
    assert step(sl, [0], 2).tolist() == [1]
    # below threshX,High (Srxlev 4 < 10): stays on the stronger low-priority cell
    sl = slots([[-80, -120]], layer=[0, 1], prio=[3, 5])
    assert step(sl, [0], 2).tolist() == [0]


def test_no_service_and_selection():
    sl = slots([[-130, -140]])
    assert select(sl.base, sl).tolist() == [-1]
    assert step(sl, [-1]).tolist() == [-1]


def test_strongest_wins_matches_gaussian_order_probability():
    rng = np.random.default_rng(1)
    n, delta, sigma = 200_000, 3.0, 8.0
    base = np.stack([np.full(n, -90.0), np.full(n, -90.0 - delta)], 1) + sigma * rng.standard_normal((n, 2))
    sl = slots(base)
    p0 = (select(sl.base, sl) == 0).mean()
    expected = 0.5 * (1 + math.erf(delta / (sigma * math.sqrt(2)) / math.sqrt(2)))
    assert abs(p0 - expected) < 0.005


def test_a3_needs_time_to_trigger():
    sl = slots([[-90, -85]])
    s, p, c = np.array([0]), np.array([-1]), np.array([0])
    s, p, c = connected_step(sl.base, sl, s, p, c, CONN)
    assert s.tolist() == [0]
    s, p, c = connected_step(sl.base, sl, s, p, c, CONN)
    assert s.tolist() == [1]


def test_chain_occupancy_sums_to_one_and_reset_forgets_start():
    sl = slots(np.tile([[-90.0, -88.0]], (2000, 1)))
    idle = IdleParams(**{**IDLE.__dict__, "reset_p": 0.2})
    res = run_chains(sl, 2.0, idle, CONN, 20, 100, 4, 20, np.random.default_rng(2))
    assert np.allclose(res.idle.sum(1), 1) and np.allclose(res.connected.sum(1), 1)
    # resets pick the strongest (cell 1 on average), hysteresis keeps it: cell 1 dominates
    assert res.idle[:, 1].mean() > 0.6
