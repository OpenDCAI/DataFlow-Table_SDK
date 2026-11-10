"""Bounded examples: repeated values should not consume the prompt budget."""

from __future__ import annotations


def representative_values(series, count: int, scan_limit: int = 128) -> list[str]:
    if count <= 0 or scan_limit <= 0:
        return []
    # A prefix sample is not a claim about the full column's domain or nullness.
    return (series.iloc[:scan_limit].dropna().astype(str)
            .drop_duplicates().head(count).tolist())
