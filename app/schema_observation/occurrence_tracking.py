"""Accurate per-event field-occurrence evidence, additive to legacy observations.

This is a scratch-only candidate for DataRelay Control P0-2.
It does not alter Stream/Route runtime behavior or persist source samples.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

from app.runtime.dataplane import field_occurrences


@dataclass(frozen=True)
class OccurrenceBatch:
    present_by_path: dict[str, int]
    sampled_events: int
    complete: bool
    warnings: tuple[str, ...]


def collect_occurrence_batch(
    sample: list[dict[str, Any]],
    *,
    batch_paths: Mapping[str, str],
    max_depth: int,
    max_paths: int,
    event_sample_truncated: bool = False,
    invalid_event_objects: bool = False,
) -> OccurrenceBatch:
    """Count each observed path at most once in each sampled event.

    An array may yield several nodes for one path but only one event presence.
    Complete counts are limited to the sampled Stream event-root; any configured
    truncation is flagged, not silently promoted into an exact baseline.
    """
    permitted = set(batch_paths)
    # One Rust data-plane walk per batch: per-event path presence plus the sampling
    # limits (depth, first three array members, node budget of 2 * max_paths + 1).
    counts, walk_warnings = field_occurrences(
        sample, permitted, max_depth=max_depth, max_paths=max_paths
    )
    warnings: set[str] = set(walk_warnings)

    if event_sample_truncated:
        warnings.add("event_sample_limit")
    if invalid_event_objects:
        warnings.add("non_object_events_ignored")
    if len(permitted) >= max_paths:
        warnings.add("union_path_limit")

    return OccurrenceBatch(
        present_by_path=dict(counts),
        sampled_events=len(sample),
        complete=not warnings,
        warnings=tuple(sorted(warnings)),
    )
