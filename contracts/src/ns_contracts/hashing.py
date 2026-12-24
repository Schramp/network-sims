"""Canonical JSON and content ids.

Ids are ``sha256:<hex>`` over canonical JSON: keys sorted, no whitespace, UTF-8,
no NaN/Infinity. Pydantic models are dumped with ``exclude_none=True`` so that a
later minor version adding an optional field (default None) does not change the
id of existing objects.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

from pydantic import BaseModel

ID_PATTERN = r"^sha256:[0-9a-f]{64}$"


def to_canonical_obj(obj: Any) -> Any:
    if isinstance(obj, BaseModel):
        return obj.model_dump(mode="json", exclude_none=True, by_alias=True)
    if isinstance(obj, dict):
        return {k: to_canonical_obj(v) for k, v in obj.items() if v is not None}
    if isinstance(obj, (list, tuple)):
        return [to_canonical_obj(v) for v in obj]
    return obj


def canonical_json(obj: Any) -> bytes:
    return json.dumps(
        to_canonical_obj(obj),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")


def content_id(obj: Any) -> str:
    return "sha256:" + hashlib.sha256(canonical_json(obj)).hexdigest()


def bytes_id(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()
