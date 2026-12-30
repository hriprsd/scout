"""Content-addressed hashing for card invalidation."""

from __future__ import annotations

import hashlib
from pathlib import Path


# Generated dumps can be gigabytes. The start is plenty for a card.
MAX_SOURCE_BYTES = 5_000_000


def read_source(path: Path) -> bytes:
    with open(path, "rb") as f:
        return f.read(MAX_SOURCE_BYTES)


def content_hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()[:12]


def file_hash(path: Path) -> str:
    try:
        return content_hash(read_source(path))
    except (OSError, PermissionError):
        return "unreadable"
