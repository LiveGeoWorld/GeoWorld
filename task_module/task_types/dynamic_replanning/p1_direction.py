"""Shared first-stage P1 direction selection primitives.

This module deliberately stops before task-specific C/route/time solving.  It
normalizes only candidate-owned POI attributes, validates a structured Agent
direction, and provides deterministic complexity sampling.  Source adapters
remain responsible for deciding whether a dimension is meaningful for their
task type and for computing post-P1 constraints.
"""

from __future__ import annotations

import random
from collections.abc import Iterable, Mapping
from typing import Any


COMPLEXITY_WEIGHTS: tuple[tuple[str, float], ...] = (
    ("low", 0.30),
    ("medium", 0.40),
    ("high", 0.30),
)

# Only candidate-owned, directly queryable dimensions belong here.  Route,
# distance, time-window and opening-state values are intentionally absent.
COMMON_DIMENSIONS = (
    "service_category",
    "service_subtype",
    "coarse_region",
    "rating_band",
)


def sample_complexity(rng: random.Random) -> str:
    """Sample the confirmed 30/40/30 target-result complexity distribution."""
    draw = rng.random()
    cumulative = 0.0
    for level, weight in COMPLEXITY_WEIGHTS:
        cumulative += weight
        if draw < cumulative:
            return level
    return COMPLEXITY_WEIGHTS[-1][0]


def _first(record: Mapping[str, Any], *paths: tuple[str, ...]) -> Any:
    for path in paths:
        value: Any = record
        for key in path:
            if not isinstance(value, Mapping):
                value = None
                break
            value = value.get(key)
        if value is not None and value != "":
            return value
    return None


def normalize_candidate(record: Mapping[str, Any]) -> dict[str, Any]:
    """Return canonical pre-selection attributes without deriving new facts."""
    category = _first(
        record,
        ("service_category",), ("service_type",), ("category",),
        ("app_projection", "category"),
    )
    subtype = _first(
        record,
        ("service_subtype",), ("primary_type",), ("google_primary_type",),
        ("app_projection", "google_primary_type"),
        ("map_projection", "google_primary_type"),
    )
    region = _first(
        record,
        ("coarse_region",), ("district_id",), ("region_id",),
    )
    rating = _first(
        record,
        ("rating",), ("map_projection", "rating"),
        ("map_projection", "google_place_details", "rating"),
    )
    rating_band = _rating_band(rating)
    return {
        "service_category": _text(category),
        "service_subtype": _text(subtype),
        "coarse_region": _text(region),
        "rating_band": rating_band,
    }


def _text(value: Any) -> str:
    return str(value).strip() if value is not None else ""


def _rating_band(value: Any) -> str:
    try:
        score = float(value)
    except (TypeError, ValueError):
        return ""
    if score < 3.5:
        return "below_3_5"
    if score < 4.0:
        return "3_5_to_3_9"
    if score < 4.5:
        return "4_0_to_4_4"
    return "4_5_plus"


def available_dimensions(records: Iterable[Mapping[str, Any]]) -> list[str]:
    """Return dimensions with usable values for every supplied candidate.

    The first implementation is conservative: a dimension is exposed to the
    direction Agent only when the current candidate pool has no missing value.
    A later task-specific adapter may choose a stricter coverage threshold.
    """
    normalized = [normalize_candidate(record) for record in records]
    if not normalized:
        return []
    return [
        name for name in COMMON_DIMENSIONS
        if all(str(item.get(name) or "").strip() for item in normalized)
    ]


def validate_direction(
    payload: Mapping[str, Any] | None,
    *,
    allowed: Iterable[str],
) -> list[str]:
    """Validate Agent output and return unique canonical dimensions."""
    if not isinstance(payload, Mapping):
        return []
    raw = payload.get("change_dimensions")
    if not isinstance(raw, list):
        return []
    allowed_set = set(allowed)
    result: list[str] = []
    for item in raw:
        name = str(item).strip()
        if name in allowed_set and name not in result:
            result.append(name)
    return result


def filter_candidates(
    candidates: Iterable[Mapping[str, Any]],
    p0: Mapping[str, Any],
    *,
    change_dimensions: Iterable[str],
) -> list[dict[str, Any]]:
    """Filter real candidates whose selected dimensions differ from P0.

    Unselected dimensions are deliberately not hard equality constraints.  No
    candidate is synthesized and missing selected values never count as a
    difference.
    """
    dimensions = list(dict.fromkeys(str(item) for item in change_dimensions))
    baseline = normalize_candidate(p0)
    result: list[dict[str, Any]] = []
    for candidate in candidates:
        if not isinstance(candidate, Mapping):
            continue
        normalized = normalize_candidate(candidate)
        if not all(
            normalized.get(name) and normalized.get(name) != baseline.get(name)
            for name in dimensions
        ):
            continue
        if candidate == p0:
            continue
        result.append(dict(candidate))
    return result
