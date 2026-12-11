"""Deterministic error fingerprint generation for grouping recurring errors."""

from __future__ import annotations

import hashlib


def generate_fingerprint(
    *,
    error_type: str,
    normalized_message: str,
    project: str = "default",
    module: str | None = None,
    function_name: str | None = None,
) -> str:
    """Generate a stable SHA-256 hex fingerprint for an error group."""
    parts = (
        project.strip() or "default",
        error_type.strip(),
        normalized_message.strip(),
        (module or "").strip(),
        (function_name or "").strip(),
    )
    payload = "\0".join(parts).encode("utf-8", errors="replace")
    return hashlib.sha256(payload).hexdigest()
