import pytest
from pydantic import ValidationError

from conftest import SITE, SITE_X, SITE_Y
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


def _inputs(grid, signalserver_input, site_extent, dataset, max_range_m=15_000.0):
    view = TerrainViewRef.for_recipe(signalserver_input.recipe_for(dataset, site_extent))
    return PropagationInputs(
        source=RadioSource(
            site_id="synthetic-1", position=SITE, height_agl_m=30, frequency_mhz=1815
        ),
        target=GridTarget(grid=grid, window=grid.window_around(SITE_X, SITE_Y, max_range_m)),
        geodata=GeodataInputs(terrain=view),
        max_range_m=max_range_m,
    )


def test_job_id_is_deterministic_and_ignores_priority(grid, signalserver_input, site_extent, national_dtm):
    inp = _inputs(grid, signalserver_input, site_extent, national_dtm)
    a = propagation_request(inp, priority="batch")
    b = propagation_request(inp, priority="interactive")
    assert job_id(a, "signal-server", "1.0") == job_id(b, "signal-server", "1.0")
    assert job_id(a, "signal-server", "1.0") != job_id(a, "signal-server", "1.1")
    assert job_id(a, "signal-server", "1.0") != job_id(a, "crc-covlib", "1.0")


def test_job_request_round_trip_keeps_id(grid, signalserver_input, site_extent, national_dtm):
    req = propagation_request(_inputs(grid, signalserver_input, site_extent, national_dtm), options={"model": "itm"})
    again = JobRequest.model_validate_json(req.model_dump_json())
    assert job_id(again, "x", "1") == job_id(req, "x", "1")
    PropagationInputs.model_validate(again.inputs)


def test_terrain_view_must_be_in_grid_crs(grid, signalserver_input, national_dtm):
    from ns_contracts import Extent

    utm_extent = Extent.around("EPSG:32631", 590_000, 5_767_000, 15_000)
    with pytest.raises(ValidationError):
        _inputs(grid, signalserver_input, utm_extent, national_dtm)


def test_unknown_fields_are_ignored(grid, signalserver_input, site_extent, national_dtm):
    data = _inputs(grid, signalserver_input, site_extent, national_dtm).model_dump(mode="json")
    data["future_field"] = 1
    PropagationInputs.model_validate(data)


def test_cell_identity_rules(cell):
    assert cell.pattern.phi3db_deg == 65
    with pytest.raises(ValidationError):
        CellId(mcc="204", mnc="99", technology="nr", eci=1)
    with pytest.raises(ValidationError):
        Estimate(value=1, dist="normal", source="prior")


def test_label_and_priority_do_not_change_job_id():
    from ns_contracts import JobRequest, job_id

    r = JobRequest(type="t.v1", inputs={"a": 1})
    assert job_id(r, "i", "1") == job_id(r.model_copy(update={"label": "x", "priority": "interactive"}), "i", "1")
