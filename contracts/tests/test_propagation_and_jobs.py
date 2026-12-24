import pytest
from pydantic import ValidationError

from conftest import SITE_X, SITE_Y
from ns_contracts import (
    CellId,
    Estimate,
    GeodataInputs,
    GridTarget,
    JobRequest,
    PropagationInputs,
    RadioSource,
    TerrainViewRef,
    job_id,
)
from ns_contracts.propagation import propagation_request


def _inputs(grid, signalserver_input, site_extent, max_range_m=15_000.0, x=SITE_X):
    view = TerrainViewRef.for_recipe(signalserver_input.recipe_for(site_extent, "ahn5", 5))
    return PropagationInputs(
        source=RadioSource(site_id="synthetic-1", x=x, y=SITE_Y, height_agl_m=30, frequency_mhz=1815),
        target=GridTarget(grid=grid, window=grid.window_around(x, SITE_Y, max_range_m)),
        geodata=GeodataInputs(terrain=view),
        max_range_m=max_range_m,
    )


def test_job_id_is_deterministic_and_ignores_priority(grid, signalserver_input, site_extent):
    inp = _inputs(grid, signalserver_input, site_extent)
    a = propagation_request(inp, priority="batch")
    b = propagation_request(inp, priority="interactive")
    assert job_id(a, "signal-server", "1.0") == job_id(b, "signal-server", "1.0")
    assert job_id(a, "signal-server", "1.0") != job_id(a, "signal-server", "1.1")
    assert job_id(a, "signal-server", "1.0") != job_id(a, "crc-covlib", "1.0")


def test_job_request_round_trip_keeps_id(grid, signalserver_input, site_extent):
    req = propagation_request(_inputs(grid, signalserver_input, site_extent), options={"model": "itm"})
    again = JobRequest.model_validate_json(req.model_dump_json())
    assert job_id(again, "x", "1") == job_id(req, "x", "1")
    PropagationInputs.model_validate(again.inputs)


def test_terrain_view_must_cover_range(grid, signalserver_input, site_extent):
    with pytest.raises(ValidationError):
        _inputs(grid, signalserver_input, site_extent, max_range_m=40_000)


def test_unknown_fields_are_ignored(grid, signalserver_input, site_extent):
    data = _inputs(grid, signalserver_input, site_extent).model_dump(mode="json")
    data["future_field"] = 1
    PropagationInputs.model_validate(data)


def test_cell_identity_rules(cell):
    assert cell.pattern.phi3db_deg == 65
    with pytest.raises(ValidationError):
        CellId(mcc="204", mnc="99", technology="nr", eci=1)
    with pytest.raises(ValidationError):
        Estimate(value=1, dist="normal", source="prior")
