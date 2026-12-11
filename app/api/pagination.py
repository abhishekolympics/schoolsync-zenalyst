"""Opaque page cursors: base64url JSON holding the position of the last row returned.

A rows cursor also pins the version, so paging a table without ?version= keeps reading the same version
even if another version is activated halfway through. Cursors carry no rights: every request is still
resolved inside the caller's school group, so a cursor edited by hand can only fail, never leak data.
"""
from __future__ import annotations

import base64
import binascii
import json
from typing import Any

from app.problems import unprocessable

_BAD = "The cursor is not valid. Use the next_cursor from the previous page, unchanged."


def encode(payload: dict[str, Any]) -> str:
    raw = json.dumps(payload, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def decode(token: str, kind: str, dataset: str) -> dict[str, Any]:
    try:
        data = json.loads(base64.urlsafe_b64decode(token + "=" * (-len(token) % 4)))
    except (binascii.Error, ValueError, UnicodeDecodeError):
        raise unprocessable("invalid_cursor", _BAD) from None
    if (not isinstance(data, dict) or data.get("k") != kind or data.get("d") != dataset
            or not _is_int(data.get("v")) or not _is_int(data.get("s"))
            or (kind == "rejected" and not isinstance(data.get("c"), str))):
        raise unprocessable("invalid_cursor", _BAD)
    return data


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0
