"""Private explicit-effect projection; never infer an effect from a notice title.

Callers supply script-resolved frozen footprints and profiles, not Agent claims
about affected candidate IDs. Public App messages are not rewritten here.
"""

from copy import deepcopy
import math

from task_module.task_types.safety_planning.event_bundle import circle_anchor
from task_module.task_types.safety_planning.event_contract import apply_event
from task_module.task_types.safety_planning.occupancy import geometry
from task_module.task_types.safety_planning.spacetime import TimeWindow


def resolve_circle(definition, *, world_binding, context, anchors):
    """Use Safety's one geodesic geometry for display, exposure and conflicts."""
    if not world_binding or context.get("world_binding") != world_binding:
        raise ValueError("dynamic_spatial_world_binding_unresolved")
    ref = definition.get("center_ref")
    rows = [p for p in context.get("place_evidence", []) if ref in p.get("source_refs", [])]
    if len(rows) != 1 or rows[0].get("source_refs", [None])[0] != ref or ref not in anchors:
        raise ValueError("dynamic_circle_source_not_unique")
    location = rows[0].get("location") or {}
    geometry({"type": "Point", "coordinates": [location.get("lng"), location.get("lat")]})
    resolved = circle_anchor(definition, ref, context, anchors)
    geometry(resolved["geometry"])
    return {**resolved, "world_binding": world_binding}


def project_spatial_effects(event, footprint, profiles, *, world_binding, use_time):
    """Project explicit effects on frozen POI/route profiles at an actual use.

    Profiles contain candidate_ref, dependency_kind, geometry, facts,
    source_refs and world_binding. Unknown conditions stay unknown, so the
    caller must not treat them as a proof of feasibility or unavailability.
    """
    if not world_binding or footprint.get("world_binding") != world_binding:
        raise ValueError("dynamic_spatial_world_binding_unresolved")
    basis = footprint.get("exposure_basis")
    if basis not in {"place", "route"} or not footprint.get("source_refs"):
        raise ValueError("dynamic_spatial_scope_unresolved")
    shape = geometry(footprint.get("geometry"))
    if basis == "place" and shape.geom_type not in {"Point", "Polygon", "MultiPolygon"}:
        raise ValueError("dynamic_place_scope_geometry_invalid")
    if basis == "route" and shape.geom_type not in {"LineString", "MultiLineString"}:
        raise ValueError("dynamic_route_scope_requires_frozen_segment")
    effects = event.get("effects")
    if not isinstance(effects, list) or not effects:
        raise ValueError("dynamic_explicit_effects_missing")
    for effect in effects:
        if not isinstance(effect, dict) or effect.get("kind") not in {"unavailable", "delay"}:
            raise ValueError("dynamic_explicit_effect_kind_invalid")
        conditions = effect.get("where")
        if not isinstance(conditions, list) or any(
            not isinstance(c, dict) or set(c) != {"field", "equals"}
            or not isinstance(c["field"], str) or not c["field"].strip() for c in conditions
        ):
            raise ValueError("dynamic_explicit_effect_conditions_invalid")
        if effect["kind"] == "delay":
            delay = effect.get("delay_minutes")
            mode = effect.get("transportation_mode")
            if basis != "route" or type(delay) not in (int, float) or not math.isfinite(delay) or delay <= 0:
                raise ValueError("dynamic_delay_requires_route_and_positive_amount")
            if not isinstance(mode, str) or not mode.strip():
                raise ValueError("dynamic_delay_mode_missing")
    window = {"start": event["activation_time"], "end": event["end_time"]}
    TimeWindow(**window)
    members, seen = set(), set()
    for profile in profiles:
        ref = profile.get("candidate_ref")
        if not isinstance(ref, str) or not ref or ref in seen:
            raise ValueError("dynamic_spatial_profile_not_unique")
        seen.add(ref)
        if profile.get("world_binding") != world_binding or not profile.get("source_refs"):
            raise ValueError("dynamic_spatial_profile_source_unresolved")
        if not isinstance(profile.get("facts"), dict):
            raise ValueError("dynamic_spatial_profile_facts_unresolved")
        kind = profile.get("dependency_kind")
        if kind not in {"place", "route"}:
            raise ValueError("dynamic_spatial_profile_kind_invalid")
        # Area notices concern activities, not routes merely crossing the area.
        if kind != basis:
            continue
        candidate_shape = geometry(profile.get("geometry"))
        allowed = {"Point"} if kind == "place" else {"LineString", "MultiLineString"}
        if candidate_shape.geom_type not in allowed:
            raise ValueError("dynamic_spatial_profile_geometry_invalid")
        if shape.intersects(candidate_shape):
            members.add(ref)
    projected = apply_event({"active_window": window, "effects": deepcopy(effects)},
                            profiles, scope_members=members, activity_window=use_time)
    return {"geometry": deepcopy(footprint["geometry"]),
            "source_refs": deepcopy(footprint["source_refs"]),
            "scope_members": sorted(members), "impacts": projected}
