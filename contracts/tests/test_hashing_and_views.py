import pytest
from pydantic import ValidationError

from ns_contracts import Extent, TerrainViewRecipe, TerrainViewRef, canonical_json, content_id
from ns_contracts.geodata import VIEW_SNAP_M


def test_canonical_json_is_order_independent():
    assert canonical_json({"b": 1, "a": [1.5, "x"]}) == canonical_json({"a": [1.5, "x"], "b": 1})
    assert canonical_json({"a": 1, "z": None}) == canonical_json({"a": 1})


def test_canonical_json_rejects_nan():
    with pytest.raises(ValueError):
        canonical_json({"a": float("nan")})


def test_nearby_sites_share_one_view(signalserver_input, national_dtm, crs):
    a = signalserver_input.recipe_for(national_dtm, Extent.around(crs, 84_420, 451_290, 15_000))
    b = signalserver_input.recipe_for(national_dtm, Extent.around(crs, 83_000, 452_000, 15_000))
    assert a.view_id == b.view_id


def test_view_id_changes_with_dataset_and_tools(signalserver_input, site_extent, national_dtm):
    older = national_dtm.model_copy(update={"id": "ahn4-dtm-5m"})
    base = signalserver_input.recipe_for(national_dtm, site_extent, {"gdal": "3.8.4"})
    assert base.view_id != signalserver_input.recipe_for(older, site_extent, {"gdal": "3.8.4"}).view_id
    assert base.view_id != signalserver_input.recipe_for(national_dtm, site_extent, {"gdal": "3.9.0"}).view_id


def test_view_id_stable_through_json_round_trip(signalserver_input, site_extent, national_dtm):
    r = signalserver_input.recipe_for(national_dtm, site_extent)
    again = TerrainViewRecipe.model_validate_json(r.model_dump_json())
    assert again.view_id == r.view_id == content_id(again)


def test_unsnapped_extent_rejected(crs):
    with pytest.raises(ValidationError):
        TerrainViewRecipe(
            dataset="ahn5-dtm-5m", layer="dtm",
            extent=Extent(crs=crs, x_min=1, y_min=0, x_max=VIEW_SNAP_M, y_max=VIEW_SNAP_M),
            target={"crs": "EPSG:4326", "resolution": 0.000045, "unit": "deg"},
            format="esri-ascii",
        )


def test_view_ref_must_match_recipe(signalserver_input, site_extent, national_dtm):
    r = signalserver_input.recipe_for(national_dtm, site_extent)
    TerrainViewRef.for_recipe(r)
    with pytest.raises(ValidationError):
        TerrainViewRef(view_id="sha256:" + "0" * 64, recipe=r)


def test_scene_view_has_no_target(site_extent):
    with pytest.raises(ValidationError):
        TerrainViewRecipe(
            dataset="3dbag-2026.10", layer="buildings",
            extent=site_extent.snapped(VIEW_SNAP_M),
            target={"crs": site_extent.crs, "resolution": 1, "unit": "m"},
            format="mitsuba",
        )


def test_view_declares_vertical_datum(signalserver_input, site_extent, national_dtm):
    r = signalserver_input.recipe_for(national_dtm, site_extent)
    assert r.target.vertical_datum == "native"
    nap = r.model_copy(update={"target": r.target.model_copy(update={"vertical_datum": "EPSG:5709"})})
    assert nap.view_id != r.view_id


def test_adapter_layer_must_match_dataset(signalserver_input, site_extent, national_dtm):
    dsm = type(national_dtm).model_validate({**national_dtm.model_dump(), "id": "ahn5-dsm-5m", "layer": "dsm"})
    with pytest.raises(ValueError):
        signalserver_input.recipe_for(dsm, site_extent)


def test_analysis_crs_and_dataset_selection(national_dtm, global_dem):
    from conftest import SITE
    from ns_contracts import Layer, Position, analysis_crs
    from ns_contracts.geodata import select_dataset

    assert select_dataset([global_dem, national_dtm], Layer.dtm, SITE) is national_dtm
    assert analysis_crs(national_dtm, SITE) == "EPSG:28992"  # projected dataset: its own CRS
    sydney = Position(lon=151.2, lat=-33.9)
    chosen = select_dataset([global_dem, national_dtm], Layer.dtm, sydney)
    assert chosen is global_dem
    assert analysis_crs(chosen, sydney) == "EPSG:32756"  # geographic dataset: UTM of the case


def test_dataset_unit_consistency():
    from ns_contracts import BBox, TerrainDataset

    with pytest.raises(ValidationError):
        TerrainDataset(
            id="x", layer="dtm", crs="EPSG:4326", crs_kind="geographic", vertical_datum="EPSG:3855",
            resolution=30, unit="m", coverage=BBox(lon_min=0, lat_min=0, lon_max=1, lat_max=1), licence="x",
        )
