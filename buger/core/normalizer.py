"""Deterministic message and path normalization for error grouping."""

from __future__ import annotations

import re

_UUID_RE = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
)
_ISO_TIMESTAMP_RE = re.compile(
    r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?(?:Z|[+-]\d{2}:?\d{2})?\b"
)
_HEX_RE = re.compile(r"\b0x[0-9a-fA-F]+\b")
_IPV4_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}(?::\d+)?\b")
_NUMBER_RE = re.compile(r"(?<![A-Za-z_])\d+(?:\.\d+)?")
_WHITESPACE_RE = re.compile(r"\s+")


def normalize_message(message: str) -> str:
    """Replace volatile tokens (UUIDs, timestamps, hex, IPs, numbers) in an error message."""
    if not message:
        return ""

    text = _UUID_RE.sub("<uuid>", message)
    text = _ISO_TIMESTAMP_RE.sub("<timestamp>", text)
    text = _HEX_RE.sub("<hex>", text)
    text = _IPV4_RE.sub("<ip>", text)
    text = _NUMBER_RE.sub("<num>", text)
    text = _WHITESPACE_RE.sub(" ", text).strip()
    return text
