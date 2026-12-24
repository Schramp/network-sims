"""Terrain (LiDAR) sharing: canonical tiles, recipe-keyed views.

See docs/contracts.md section 6. A simulator never asks for "AHN"; it asks for a
``TerrainViewRecipe``. The recipe hash is the view id, so a view is built once
and reused by every job in the pool that needs the same recipe.
"""

from __future__ import annotations

from enum import Enum
from typing import Literal

from pydantic import Field, PositiveFloat, model_validator

from .artefacts import ArtefactRef
from .base import Contract
from .grid import Crs, Extent
from .hashing import ID_PATTERN, content_id

TILE_PIXELS = 2000
"""Canonical tile edge in pixels: tile size = TILE_PIXELS × resolution (5 m → 10 km)."""

VIEW_SNAP_M = 10_000.0
"""View extents snap outward to this RD lattice so nearby jobs share views."""


def canonical_tile_size_m(resolution_m: float) -> float:
    return TILE_PIXELS * resolution_m


class Layer(str, Enum):
    ahn_dtm = "ahn-dtm"  # bare earth
    ahn_dsm = "ahn-dsm"  # surface incl. buildings, vegetation
    ndsm = "ndsm"  # DSM - DTM, obstacle height
    buildings_3dbag = "buildings-3dbag"
    landcover_worldcover = "landcover-worldcover"
    env_class = "env-class"


class ViewFormat(str, Enum):
    cog = "cog"  # GeoTIFF (COG), any CRS
    esri_ascii = "esri-ascii"  # Signal-Server LIDAR mode
    sdf = "sdf"  # SPLAT! tiles
    npy = "npy"  # raw array + sidecar JSON (in-memory loaders, e.g. crc-covlib)
    mitsuba = "mitsuba"  # 3D scene for Sionna RT


class TargetGrid(Contract):
    crs: Crs = Field(description="EPSG code of the view, e.g. EPSG:4326, EPSG:32631, EPSG:28992")
    resolution: PositiveFloat
    unit: Literal["m", "deg"]
    square_cells: bool = True
    vertical_datum: Crs | Literal["native", "ellipsoid"] = Field(
        default="native",
        description="heights of the view: 'native' = as the source (AHN: NAP, EPSG:5709), "
        "an EPSG vertical CRS (e.g. EPSG:3855 EGM2008), or 'ellipsoid' (WGS84 h)",
    )


class TerrainViewRecipe(Contract):
    layer: Layer
    release: str = Field(description="source release, e.g. ahn5, 3dbag-2026.10, copernicus-glo30-2024")
    source_resolution_m: PositiveFloat
    extent: Extent  # in the analysis CRS of the job (the grid CRS), snapped to VIEW_SNAP_M
    target: TargetGrid | None = None  # None for scenes (mitsuba)
    resampling: Literal["nearest", "bilinear", "cubic", "average"] = "bilinear"
    nodata_fill: str | None = Field(default="fillnodata-100", description="fill rule; None = keep nodata")
    format: ViewFormat
    tool_versions: dict[str, str] = Field(default_factory=dict, description="e.g. {'gdal': '3.8.4'}")

    @model_validator(mode="after")
    def _check(self) -> "TerrainViewRecipe":
        if self.format is ViewFormat.mitsuba:
            if self.target is not None:
                raise ValueError("scene views take no target grid")
        elif self.target is None:
            raise ValueError("raster views need a target grid")
        if self.extent.snapped(VIEW_SNAP_M) != self.extent:
            raise ValueError(f"extent must be snapped to the {VIEW_SNAP_M:.0f} m lattice (use Extent.snapped)")
        return self

    @property
    def view_id(self) -> str:
        return content_id(self)


class TerrainViewRef(Contract):
    """Reference used in job inputs. ``artefact`` is filled once the view exists."""

    view_id: str = Field(pattern=ID_PATTERN)
    recipe: TerrainViewRecipe
    artefact: ArtefactRef | None = None

    @model_validator(mode="after")
    def _check_id(self) -> "TerrainViewRef":
        if self.view_id != self.recipe.view_id:
            raise ValueError("view_id does not match recipe")
        return self

    @classmethod
    def for_recipe(cls, recipe: TerrainViewRecipe) -> "TerrainViewRef":
        return cls(view_id=recipe.view_id, recipe=recipe)


class TerrainInput(Contract):
    """What an adapter declares in /info: the view shape it reads."""

    role: Literal["terrain", "clutter", "buildings", "env_class"] = "terrain"
    layer: Layer
    format: ViewFormat
    target: TargetGrid | None = None

    def recipe_for(
        self,
        extent: Extent,
        release: str,
        source_resolution_m: float,
        tool_versions: dict[str, str] | None = None,
    ) -> TerrainViewRecipe:
        """Build the recipe for a job extent (snapped outward to the view lattice)."""
        return TerrainViewRecipe(
            layer=self.layer,
            release=release,
            source_resolution_m=source_resolution_m,
            extent=extent.snapped(VIEW_SNAP_M),
            target=self.target,
            format=self.format,
            tool_versions=tool_versions or {},
        )
