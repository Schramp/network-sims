"""Prior distributions for every uncertain quantity (docs/components/network-behaviour-mc.md §2.1).

Each prior names where its numbers come from (``source`` + optional ``reference``), so a
report can list the provenance of every parameter. Cell estimates (:class:`Estimate`) convert
to priors with :func:`prior_from_estimate`.
"""

from __future__ import annotations

from enum import Enum
from typing import Annotated, Literal, Union

from pydantic import Field, PositiveFloat, model_validator

from .base import Contract
from .cells import Estimate


class PriorSource(str, Enum):
    literature = "literature"
    measured = "measured"  # calibration run on measurement data
    expert = "expert"  # judgement, typical vendor / operator defaults
    case = "case"  # case-specific information


class _Prior(Contract):
    source: PriorSource = PriorSource.expert
    reference: str | None = None


class Fixed(_Prior):
    dist: Literal["fixed"] = "fixed"
    value: float


class Normal(_Prior):
    dist: Literal["normal"] = "normal"
    mean: float
    sd: float = Field(ge=0)
    lo: float | None = None  # truncation bounds
    hi: float | None = None

    @model_validator(mode="after")
    def _bounds(self) -> "Normal":
        if self.lo is not None and self.hi is not None and self.lo > self.hi:
            raise ValueError("lo must be <= hi")
        return self


class LogNormal(_Prior):
    dist: Literal["lognormal"] = "lognormal"
    median: PositiveFloat
    sigma_log: float = Field(ge=0, description="sd of the natural log")


class Uniform(_Prior):
    dist: Literal["uniform"] = "uniform"
    lo: float
    hi: float

    @model_validator(mode="after")
    def _bounds(self) -> "Uniform":
        if self.lo > self.hi:
            raise ValueError("lo must be <= hi")
        return self


class Triangular(_Prior):
    dist: Literal["triangular"] = "triangular"
    lo: float
    mode: float
    hi: float

    @model_validator(mode="after")
    def _bounds(self) -> "Triangular":
        if not self.lo <= self.mode <= self.hi:
            raise ValueError("need lo <= mode <= hi")
        return self


class Categorical(_Prior):
    """Discrete choice; values may be numbers or labels (e.g. a preferred layer name)."""

    dist: Literal["categorical"] = "categorical"
    values: list[float | str] = Field(min_length=1)
    weights: list[float] = Field(min_length=1)

    @model_validator(mode="after")
    def _weights(self) -> "Categorical":
        if len(self.values) != len(self.weights):
            raise ValueError("values and weights differ in length")
        if any(w < 0 for w in self.weights) or sum(self.weights) <= 0:
            raise ValueError("weights must be >= 0 with a positive sum")
        return self


Prior = Annotated[Union[Fixed, Normal, LogNormal, Uniform, Triangular, Categorical], Field(discriminator="dist")]


def prior_from_estimate(e: Estimate) -> Fixed | Normal | Uniform:
    ref = f"cell estimate ({e.source.value})"
    if e.dist == "normal":
        return Normal(mean=e.value, sd=e.spread or 0.0, lo=e.lo, hi=e.hi, source=PriorSource.case, reference=ref)
    if e.dist == "uniform":
        s = e.spread or 0.0
        lo = e.value - s if e.lo is None else max(e.value - s, e.lo)
        hi = e.value + s if e.hi is None else min(e.value + s, e.hi)
        return Uniform(lo=lo, hi=hi, source=PriorSource.case, reference=ref)
    return Fixed(value=e.value, source=PriorSource.case, reference=ref)
