"""Sites, cells and antenna patterns.

Estimated attributes are distributions (``Estimate``) with the source of the
value, following docs/components/cell-registry.md. Propagation jobs receive point
values (one draw or the central value); the draw is part of the job inputs.
"""

from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Annotated, Literal

from pydantic import Field, model_validator

from .artefacts import ArtefactRef
from .base import Contract
from .grid import Position


class Source(str, Enum):
    """Precedence high → low: analyst > operator > public_register > derived > prior.

    ``public_register``: a national antenna register (e.g. the Dutch Antenneregister).
    """

    analyst = "analyst"
    operator = "operator"
    public_register = "public_register"
    derived = "derived"
    prior = "prior"


class Estimate(Contract):
    value: float
    dist: Literal["fixed", "normal", "uniform"] = "fixed"
    spread: float | None = Field(default=None, ge=0, description="sd (normal) or half-width (uniform)")
    source: Source
    lo: float | None = Field(default=None, description="physical lower bound (truncates the distribution)")
    hi: float | None = Field(default=None, description="physical upper bound (truncates the distribution)")

    @model_validator(mode="after")
    def _check_spread(self) -> "Estimate":
        if self.dist != "fixed" and self.spread is None:
            raise ValueError("spread is required unless dist is 'fixed'")
        if self.lo is not None and self.hi is not None and self.lo > self.hi:
            raise ValueError("lo must be <= hi")
        if (self.lo is not None and self.value < self.lo) or (self.hi is not None and self.value > self.hi):
            raise ValueError("value outside [lo, hi]")
        return self


class Technology(str, Enum):
    lte = "lte"
    nr = "nr"


class CellId(Contract):
    mcc: str = Field(pattern=r"^\d{3}$")
    mnc: str = Field(pattern=r"^\d{2,3}$")
    technology: Technology
    eci: int | None = Field(default=None, ge=0, lt=2**28)
    nci: int | None = Field(default=None, ge=0, lt=2**36)

    @model_validator(mode="after")
    def _check_identity(self) -> "CellId":
        if self.technology is Technology.lte and self.eci is None:
            raise ValueError("LTE cell needs eci")
        if self.technology is Technology.nr and self.nci is None:
            raise ValueError("NR cell needs nci")
        return self


class Site(Contract):
    id: str
    position: Position  # WGS84
    ground_height_m: float | None = None  # informative only; adapters take ground from the terrain view


class Pattern3GPP(Contract):
    """3GPP TR 36.814 parametric sector pattern. Defaults realise a ~120° sector."""

    kind: Literal["3gpp-36.814"] = "3gpp-36.814"
    phi3db_deg: float = 65.0
    theta3db_deg: float = 10.0
    a_max_db: float = 30.0
    sla_v_db: float = 30.0


class PatternTabulated(Contract):
    """Horizontal and vertical cuts (1° steps), stored as a table artefact."""

    kind: Literal["tabulated"] = "tabulated"
    table: ArtefactRef


AntennaPattern = Annotated[Pattern3GPP | PatternTabulated, Field(discriminator="kind")]


class Cell(Contract):
    id: CellId
    site_id: str
    pci: int | None = Field(default=None, ge=0, le=1007)
    arfcn: int = Field(ge=0)
    frequency_mhz: float = Field(gt=0, description="downlink centre frequency")
    height_agl_m: Estimate
    azimuth_deg: Estimate
    tilt_deg: Estimate  # electrical + mechanical, positive = down
    rs_power_dbm: Estimate  # per reference signal (RSRP reference)
    pattern: AntennaPattern = Field(default_factory=Pattern3GPP)
    valid_from: datetime
    valid_to: datetime | None = None
