"""Shared column classification helpers for profilers and drift monitoring."""

from __future__ import annotations

import re

_IDENTIFIER_TOKEN_RE = re.compile(
    r"(?:^|[_\-\s])(?:id|ids|uuid|guid|pk|key|row_id|record_id)$"
    r"|^(?:id|uuid|guid|pk)$"
)


def is_identifier_column_name(col_name: object) -> bool:
    """Return True if *col_name* is named like a primary key or identifier column.

    Avoids substring false positives such as ``valid``, ``paid``, ``width``,
    ``video``, ``hidden``, ``provide``, ``liquid``, ``acid``, or ``hybrid``.
    """
    if col_name is None:
        return False
    raw = str(col_name).strip()
    if not raw:
        return False
    # Split camelCase / PascalCase boundaries (e.g. customerId -> customer_Id)
    normalized = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", raw).lower()
    return bool(_IDENTIFIER_TOKEN_RE.search(normalized))
