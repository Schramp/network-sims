"""Terrain (LiDAR) sharing: datasets, canonical tiles, recipe-keyed views.

See docs/contracts.md section 6. Nothing here is tied to one country: the
geodata service publishes the ``TerrainDataset``s it holds (e.g. a national
LiDAR DTM, a global DEM), each with its own CRS and vertical datum. A simulator
never asks for a dataset directly; it asks for a ``TerrainViewRecipe``. The
recipe hash is the view id, so a view is built once and reused by every job in
the pool that needs the same recipe.
"""

from __future__ import annotations

from enum import Enum
from typing import Literal

from pydantic import Field, PositiveFloat, model_validator

from .artefacts import ArtefactRef
from .base import Contract
from .grid import Crs, Extent, Position, utm_epsg
from .hashing import ID_PATTERN, content_id

TILE_PIXELS = 2000
"""Canonical tile edge in pixels: tile size = TILE_PIXELS × resolution (5 m → 10 km)."""

VIEW_SNAP_M = 10_000.0
"""View extents snap outward to this lattice (in the analysis CRS) so nearby jobs share views."""

VerticalDatum = Crs | Literal["ellipsoid"]
"""EPSG vertical CRS (e.g. EPSG:3855 EGM2008) or 'ellipsoid' (WGS84 ellipsoidal height)."""


def canonical_tile_size_m(resolution_m: float) -> float:
    return TILE_PIXELS * resolution_m


class Layer(str, Enum):
    dtm = "dtm"  # bare earth
    dsm = "dsm"  # surface incl. buildings, vegetation
    ndsm = "ndsm"  # DSM - DTM, obstacle height
    buildings = "buildings"  # 3D building models
    landcover = "landcover"  # land-cover / clutter classes
    env_class = "env-class"  # environment class used to index statistics profiles


class ViewFormat(str, Enum):
    cog = "cog"  # GeoTIFF (COG), any CRS
    esri_ascii = "esri-ascii"  # Signal-Server LIDAR mode
    sdf = "sdf"  # SPLAT! tiles
    npy = "npy"  # raw array + sidecar JSON (in-memory loaders, e.g. crc-covlib)
    mitsuba = "mitsuba"  # 3D scene for Sionna RT


class BBox(Contract):
    """WGS84 bounding box (degrees)."""

    lon_min: float = Field(ge=-180, le=180)
    lat_min: float = Field(ge=-90, le=90)
    lon_max: float = Field(ge=-180, le=180)
    lat_max: float = Field(ge=-90, le=90)

    def contains(self, p: Position) -> bool:
        return self.lon_min <= p.lon <= self.lon_max and self.lat_min <= p.lat <= self.lat_max


class TerrainDataset(Contract):
    """One geodata product held by the geodata service (GET /datasets).

    Examples: a national LiDAR DTM at 5 m in its national grid, a global 30 m DEM
    in EPSG:4326, a national 3D building set. The id names product + release +
    resolution and never changes meaning; a new release is a new id.
    """

    id: str = Field(pattern=r"^[a-z0-9][a-z0-9._-]*$", description="e.g. ahn5-dtm-5m, copernicus-glo30-2024-dtm")
    layer: Layer
    crs: Crs
    crs_kind: Literal["projected", "geographic"]
    vertical_datum: VerticalDatum | None = None  # None for non-height layers
    resolution: PositiveFloat
    unit: Literal["m", "deg"]
    coverage: BBox
    licence: str
    priority: int = Field(default=0, description="higher wins where datasets of one layer overlap")

    @model_validator(mode="after")
    def _check(self) -> "TerrainDataset":
        if (self.crs_kind == "geographic") != (self.unit == "deg"):
            raise ValueError("geographic datasets use degrees, projected datasets metres")
        if self.layer in (Layer.dtm, Layer.dsm, Layer.ndsm) and self.vertical_datum is None:
            raise ValueError("height layers need a vertical_datum")
        return self


def analysis_crs(dataset: TerrainDataset, site: Position) -> str:
    """Analysis CRS for a case: the terrain dataset's own CRS when projected (no
    resampling of the terrain), else the UTM zone of the case centre."""
    return dataset.crs if dataset.crs_kind == "projected" else utm_epsg(site.lat, site.lon)


def select_dataset(datasets: list[TerrainDataset], layer: Layer, site: Position) -> TerrainDataset:
    """Highest-priority dataset of ``layer`` whose coverage contains ``site``."""
    candidates = [d for d in datasets if d.layer is layer and d.coverage.contains(site)]
    if not candidates:
        raise LookupError(f"no {layer.value} dataset covers {site.lat:.4f}, {site.lon:.4f}")
    def approx_res_m(d: TerrainDataset) -> float:
        return d.resolution if d.unit == "m" else d.resolution * 111_000.0

    return max(candidates, key=lambda d: (d.priority, -approx_res_m(d)))


class TargetGrid(Contract):
    crs: Crs = Field(description="EPSG code of the view, e.g. EPSG:4326 or a projected CRS")
    resolution: PositiveFloat
    unit: Literal["m", "deg"]
    square_cells: bool = True
    vertical_datum: VerticalDatum | Literal["native"] = Field(
        default="native",
        description="heights of the view: 'native' = as the dataset, an EPSG vertical CRS, or 'ellipsoid'",
    )


class TerrainViewRecipe(Contract):
    dataset: str = Field(description="TerrainDataset.id")
    layer: Layer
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

    role: Literal["terrain", "surface", "clutter", "buildings", "env_class"] = "terrain"
    layer: Layer
    format: ViewFormat
    target: TargetGrid | None = None
    # Needed only when the job options match, e.g. {"model": ["ITU_R_P_1812"]}; None = always.
    # Keeps jobs that do not use an input free of it (no fetch, no effect on the job id).
    only_for_options: dict[str, list[str]] | None = None

    def needed_for(self, options: dict) -> bool:
        if not self.only_for_options:
            return True
        return all(options.get(k) in allowed for k, allowed in self.only_for_options.items())

    def recipe_for(
        self,
        dataset: TerrainDataset,
        extent: Extent,
        tool_versions: dict[str, str] | None = None,
    ) -> TerrainViewRecipe:
        """Build the recipe for a job extent (snapped outward to the view lattice)."""
        if dataset.layer is not self.layer:
            raise ValueError(f"adapter reads {self.layer.value}, dataset {dataset.id} is {dataset.layer.value}")
        return TerrainViewRecipe(
            dataset=dataset.id,
            layer=self.layer,
            extent=extent.snapped(VIEW_SNAP_M),
            target=self.target,
            format=self.format,
            tool_versions=tool_versions or {},
        )
