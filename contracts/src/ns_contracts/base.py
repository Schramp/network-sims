from __future__ import annotations

from pydantic import BaseModel, ConfigDict


class Contract(BaseModel):
    """Base for all contract models.

    Unknown fields are ignored on input (additive evolution: an older container
    accepts messages from a newer minor version). Models are immutable so that
    their content id cannot drift after it was computed.
    """

    model_config = ConfigDict(extra="ignore", frozen=True, populate_by_name=True)
