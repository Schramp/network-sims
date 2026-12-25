"""Drawing from contract priors, and flattening a profile into named parameters.

Every outer draw θ_s is a flat dict ``{"idle.q_hyst_db": 3.2, "idle.layers.800.priority": 5, ...}``:
stored next to the results, so sensitivity analysis can regress outputs on named inputs.
"""

from __future__ import annotations

import math
from typing import Any

import numpy as np
from pydantic import BaseModel

from ns_contracts.priors import Categorical, Fixed, LogNormal, Normal, Triangular, Uniform

PRIOR_TYPES = (Fixed, Normal, LogNormal, Uniform, Triangular, Categorical)


def draw(p, rng: np.random.Generator) -> float | str:
    if isinstance(p, Fixed):
        return float(p.value)
    if isinstance(p, Normal):
        lo = -math.inf if p.lo is None else p.lo
        hi = math.inf if p.hi is None else p.hi
        if p.sd == 0:
            return float(min(max(p.mean, lo), hi))
        for _ in range(1000):  # rejection: truncation bounds are wide in practice
            v = rng.normal(p.mean, p.sd)
            if lo <= v <= hi:
                return float(v)
        return float(min(max(p.mean, lo), hi))
    if isinstance(p, LogNormal):
        return float(p.median * math.exp(rng.normal(0.0, p.sigma_log))) if p.sigma_log > 0 else float(p.median)
    if isinstance(p, Uniform):
        return float(rng.uniform(p.lo, p.hi))
    if isinstance(p, Triangular):
        return float(p.mode) if p.lo == p.hi else float(rng.triangular(p.lo, p.mode, p.hi))
    if isinstance(p, Categorical):
        w = np.asarray(p.weights, float)
        v = p.values[int(rng.choice(len(w), p=w / w.sum()))]
        return v if isinstance(v, str) else float(v)
    raise TypeError(f"not a prior: {type(p).__name__}")


def priors_of(model: BaseModel, prefix: str = "") -> dict[str, Any]:
    """All prior-valued fields of a contract model, by dotted path (list items named by their ``name``/``label``)."""
    out: dict[str, Any] = {}
    for name in type(model).model_fields:
        v = getattr(model, name)
        path = f"{prefix}{name}"
        if isinstance(v, PRIOR_TYPES):
            out[path] = v
        elif isinstance(v, BaseModel):
            out.update(priors_of(v, path + "."))
        elif isinstance(v, list):
            for i, item in enumerate(v):
                if isinstance(item, BaseModel):
                    key = getattr(item, "name", None) or getattr(item, "label", None) or str(i)
                    out.update(priors_of(item, f"{path}.{key}."))
    return out


def draw_all(priors: dict[str, Any], rng: np.random.Generator) -> dict[str, float | str]:
    """One draw of every prior, in sorted path order (stable under field reordering)."""
    return {k: draw(priors[k], rng) for k in sorted(priors)}
