"""Shared file policy for portable runtime tool bundles."""
from __future__ import annotations

from pathlib import PurePosixPath


NON_RUNTIME_BUNDLE_SUFFIXES = frozenset({".pdb"})


def is_runtime_bundle_file(path: str) -> bool:
    """Return whether a build output file is required by the distributed runtime."""
    return PurePosixPath(path).suffix.casefold() not in NON_RUNTIME_BUNDLE_SUFFIXES
