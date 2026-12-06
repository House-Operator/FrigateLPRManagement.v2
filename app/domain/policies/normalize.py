"""Plate normalization (pure)."""

from __future__ import annotations

import re

_NON_ALNUM = re.compile(r"[^A-Z0-9]")


def normalize_plate(raw: str) -> str:
    """Uppercase, strip, and remove every non-alphanumeric character.

    Identical semantics to v1 ``re.sub(r'[^A-Z0-9]','', raw.upper().strip())``.
    """
    return _NON_ALNUM.sub("", raw.upper().strip())
