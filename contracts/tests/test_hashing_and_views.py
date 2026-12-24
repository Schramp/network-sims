import pytest
from pydantic import ValidationError

from ns_contracts import Extent, TerrainViewRecipe, TerrainViewRef, canonical_json, content_id
from ns_contracts.geodata import VIEW_SNAP_M
from ns_contracts.grid import RD_NEW


def test_canonical_json_is_order_independent():
    assert canonical_json({"b": 1, "a": [1.5, "x"]}) == canonical_json({"a": [1.5, "x"], "b": 1})
    assert canonical_json({"a": 1, "z": None}) == canonical_json({"a": 1})


def test_canonical_json_rejects_nan():
    with pytest.raises(ValueError):
        canonical_json({"a": float("nan")})


def test_nearby_sites_share_one_view(signalserver_input):
    a = signalserver_input.recipe_for(Extent.around(RD_NEW, 84_420, 451_290, 15_000), "ahn5", 5)
    b = signalserver_input.recipe_for(Extent.around(RD_NEW, 83_000, 452_000, 15_000), "ahn5", 5)
    assert a.view_id == b.view_id


def test_view_id_changes_with_release_and_tools(signalserver_input, site_extent):
    base = signalserver_input.recipe_for(site_extent, "ahn5", 5, {"gdal": "3.8.4"})
    assert base.view_id != signalserver_input.recipe_for(site_extent, "ahn4", 5, {"gdal": "3.8.4"}).view_id
    assert base.view_id != signalserver_input.recipe_for(site_extent, "ahn5", 5, {"gdal": "3.9.0"}).view_id


def test_view_id_stable_through_json_round_trip(signalserver_input, site_extent):
    r = signalserver_input.recipe_for(site_extent, "ahn5", 5)
    again = TerrainViewRecipe.model_validate_json(r.model_dump_json())
    assert again.view_id == r.view_id == content_id(again)


def test_unsnapped_extent_rejected():
    with pytest.raises(ValidationError):
        TerrainViewRecipe(
            layer="ahn-dtm", release="ahn5", source_resolution_m=5,
            extent=Extent(crs=RD_NEW, x_min=1, y_min=0, x_max=VIEW_SNAP_M, y_max=VIEW_SNAP_M),
            target={"crs": "EPSG:4326", "resolution": 0.000045, "unit": "deg"},
            format="esri-ascii",
        )


def test_view_ref_must_match_recipe(signalserver_input, site_extent):
    r = signalserver_input.recipe_for(site_extent, "ahn5", 5)
    TerrainViewRef.for_recipe(r)
    with pytest.raises(ValidationError):
        TerrainViewRef(view_id="sha256:" + "0" * 64, recipe=r)


def test_scene_view_has_no_target(site_extent):
    with pytest.raises(ValidationError):
        TerrainViewRecipe(
            layer="buildings-3dbag", release="3dbag-2026.10", source_resolution_m=0.5,
            extent=site_extent.snapped(VIEW_SNAP_M),
            target={"crs": "EPSG:28992", "resolution": 1, "unit": "m"},
            format="mitsuba",
        )


def test_view_declares_vertical_datum(signalserver_input, site_extent):
    r = signalserver_input.recipe_for(site_extent, "ahn5", 5)
    assert r.target.vertical_datum == "native"
    nap = r.model_copy(update={"target": r.target.model_copy(update={"vertical_datum": "EPSG:5709"})})
    assert nap.view_id != r.view_id
