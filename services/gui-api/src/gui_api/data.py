"""Area data, moved to the shared library ``ns_area`` (libs/area); re-exported for compatibility."""

from ns_area.area import *  # noqa: F401,F403
from ns_area.area import LINK_BUDGET_FIELDS, Area, AreaStore, CellInfo, PathLossCache, Source, colour, local_path, read_cog  # noqa: F401
