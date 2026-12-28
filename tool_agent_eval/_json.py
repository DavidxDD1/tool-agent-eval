"""Unambiguous UTF-8 JSON at the model and saved-run boundaries."""

from __future__ import annotations

import json
from typing import Any


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate JSON key")
    return obj


def decode_json(text: str) -> Any:
    """Reject data that cannot be written back as standard UTF-8 JSON."""
    try:
        data = json.loads(text, object_pairs_hook=_unique_object)
        # Python accepts NaN, overflowing floats and unpaired UTF-16 escapes.
        # Detect them on input, before another request or report publication.
        json.dumps(data, ensure_ascii=False, allow_nan=False).encode("utf-8")
    except RecursionError:
        raise ValueError("JSON nesting too deep") from None
    return data
