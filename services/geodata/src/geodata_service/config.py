"""Dataset catalogue: TerrainDataset + fetch spec per entry, loaded from YAML."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Literal

import yaml
from pydantic import BaseModel, Field, PositiveFloat, PositiveInt

from ns_contracts import TerrainDataset


class WcsFetch(BaseModel):
    """OGC WCS 2.0.1 GetCoverage in the dataset CRS, resampled server-side."""

    kind: Literal["wcs"] = "wcs"
    url: str
    coverage_id: str
    native_resolution: PositiveFloat
    max_request_px: PositiveInt = 1000
    nodata: float | None = None
    axis_x: str = "x"
    axis_y: str = "y"


class UrlTemplateFetch(BaseModel):
    """Source already tiled (e.g. 1° COG tiles); one canonical tile = one source tile."""

    kind: Literal["url_template"] = "url_template"
    url: str
    tile_size: PositiveFloat


class FileFetch(BaseModel):
    """Local raster(s) (tests, manual imports). Paths may be globs."""

    kind: Literal["file"] = "file"
    paths: list[str]


FetchSpec = Annotated[WcsFetch | UrlTemplateFetch | FileFetch, Field(discriminator="kind")]


class DatasetEntry(BaseModel):
    dataset: TerrainDataset
    fetch: FetchSpec

    @property
    def tile_size(self) -> float:
        """Canonical tile edge in dataset units."""
        from ns_contracts.geodata import TILE_PIXELS

        if isinstance(self.fetch, UrlTemplateFetch):
            return self.fetch.tile_size
        return TILE_PIXELS * self.dataset.resolution


class Catalogue(BaseModel):
    datasets: list[DatasetEntry]

    def get(self, dataset_id: str) -> DatasetEntry:
        for e in self.datasets:
            if e.dataset.id == dataset_id:
                return e
        raise KeyError(dataset_id)

    @classmethod
    def load(cls, path: str | Path) -> "Catalogue":
        cat = cls.model_validate(yaml.safe_load(Path(path).read_text()))
        ids = [e.dataset.id for e in cat.datasets]
        if len(ids) != len(set(ids)):
            raise ValueError("duplicate dataset ids in catalogue")
        return cat
