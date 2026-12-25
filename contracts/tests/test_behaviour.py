from datetime import datetime, timezone

import pytest
from pydantic import ValidationError

from ns_contracts import (
    CellId,
    Estimate,
    Evidence,
    EvidenceRecord,
    Hypothesis,
    LikelihoodInputs,
    Normal,
    PointLocation,
    Position,
    Source,
    Uniform,
    content_id,
    prior_from_estimate,
)
from ns_contracts.behaviour import MovingDynamics, Trajectory, TrajectoryPoint, TrajectoryVariant
from ns_contracts.priors import Categorical, Fixed


def test_prior_validation():
    with pytest.raises(ValidationError):
        Uniform(lo=2, hi=1)
    with pytest.raises(ValidationError):
        Categorical(values=[1, 2], weights=[1])
    assert Categorical(values=["800", "none"], weights=[1, 0]).values == ["800", "none"]


def test_prior_from_estimate():
    e = Estimate(value=120.0, dist="normal", spread=10.0, source=Source.public_register)
    p = prior_from_estimate(e)
    assert isinstance(p, Normal) and p.mean == 120.0 and p.sd == 10.0
    assert isinstance(prior_from_estimate(Estimate(value=3.0, source=Source.operator)), Fixed)


def test_hypothesis_needs_location_unless_moving():
    with pytest.raises(ValidationError):
        Hypothesis(id="h1")
    t0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
    traj = Trajectory(variants=[TrajectoryVariant(weight=1, points=[
        TrajectoryPoint(t=t0, position=Position(lon=4.3, lat=52.0)),
        TrajectoryPoint(t=t0.replace(minute=5), position=Position(lon=4.4, lat=52.0))])])
    Hypothesis(id="h3", dynamics=MovingDynamics(trajectory=traj))


def test_likelihood_inputs_one_operator(profile, usage):
    cell = lambda mnc, eci: EvidenceRecord(cell=CellId(mcc="001", mnc=mnc, technology="lte", eci=eci))
    hyp = Hypothesis(id="h1", location=PointLocation(position=Position(lon=4.36, lat=52.03), sigma_m=20))
    base = dict(areas=[{"area_id": "a", "model": "m"}], profile=profile, usage=usage, hypotheses=[hyp])
    LikelihoodInputs(evidence=Evidence(records=[cell("01", 1), cell("01", 2)]), **base)
    with pytest.raises(ValidationError):
        LikelihoodInputs(evidence=Evidence(records=[cell("01", 1), cell("02", 2)]), **base)


def test_profile_content_id_stable(profile):
    assert content_id(profile) == content_id(profile.model_validate(profile.model_dump(mode="json")))


def test_estimate_bounds_truncate_prior():
    from ns_contracts.cells import Estimate, Source
    from ns_contracts.priors import Normal, Uniform, prior_from_estimate

    e = Estimate(value=1.0, dist="normal", spread=2.0, source=Source.prior, lo=0.0, hi=12.0)
    p = prior_from_estimate(e)
    assert isinstance(p, Normal) and (p.lo, p.hi) == (0.0, 12.0)
    u = prior_from_estimate(Estimate(value=1.0, dist="uniform", spread=2.0, source=Source.prior, lo=0.0))
    assert isinstance(u, Uniform) and (u.lo, u.hi) == (0.0, 3.0)
    with pytest.raises(ValueError):
        Estimate(value=-1.0, dist="normal", spread=1.0, source=Source.prior, lo=0.0)
