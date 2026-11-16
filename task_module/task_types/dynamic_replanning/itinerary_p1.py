"""Itinerary-specific slot projection for the shared P1 selector.

This module only builds slot-level candidate inputs.  It does not calculate
routes, opening feasibility, or a replacement itinerary; those belong after
the complete P1 POI list has been fixed.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from .p1_direction import available_dimensions, filter_candidates


def replaceable_poi_slots(menus: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Return only real POI activity slots, never personal/fixed timeline nodes."""
    result: list[dict[str, Any]] = []
    for menu in menus:
        if not isinstance(menu, Mapping):
            continue
        for collection in ("required_slots", "optional_slots"):
            for slot in menu.get(collection, []) or []:
                if not isinstance(slot, Mapping):
                    continue
                if str(slot.get("event_type") or "") == "personal_activity":
                    continue
                if not slot.get("forced_candidate_place_id"):
                    continue
                item = dict(slot)
                item.setdefault("day", menu.get("day"))
                result.append(item)
    return result


def slot_candidate_input(
    slot: Mapping[str, Any], candidates: Iterable[Mapping[str, Any]],
) -> dict[str, Any]:
    """Build the public-dimension input used by the shared selector."""
    pool = [dict(item) for item in candidates if isinstance(item, Mapping)]
    p0_id = str(slot.get("forced_candidate_place_id") or "")
    p0 = next((item for item in pool if str(item.get("place_id") or "") == p0_id), None)
    if p0 is None:
        selected = next((item for item in slot.get("candidates", []) or [] if isinstance(item, Mapping)), None)
        p0 = dict(selected) if selected else {"place_id": p0_id}
        if p0_id and not any(str(item.get("place_id") or "") == p0_id for item in pool):
            pool.insert(0, p0)
    return {
        "slot_id": str(slot.get("slot_id") or ""),
        "day": slot.get("day"),
        "time_range": slot.get('time_range'),
        "event_type": str(slot.get("event_type") or ""),
        "activity_direction": str(slot.get("category") or slot.get("event_type") or ""),
        "selected_service_type": str(p0.get("selected_service_type") or p0.get("service_type") or ""),
        "required_service_types": list(p0.get("required_service_types") or []),
        "district_id": str(p0.get("district_id") or ""),
        "candidate_pool": pool,
        "available_dimensions": available_dimensions(pool),
        "p0": p0,
    }


def choose_slot_p1(
    slot_input: Mapping[str, Any], *, change_dimensions: Iterable[str],
    occupied_place_ids: Iterable[str] = (),
) -> list[dict[str, Any]]:
    """Apply the shared dimension filter to one fixed itinerary slot."""
    p0 = slot_input.get("p0") if isinstance(slot_input.get("p0"), Mapping) else {}
    occupied = {str(value) for value in occupied_place_ids if str(value)}
    candidates = [
        item for item in slot_input.get("candidate_pool", []) or []
        if isinstance(item, Mapping) and str(item.get("place_id") or "") not in occupied
    ]
    return filter_candidates(candidates, p0, change_dimensions=change_dimensions)
