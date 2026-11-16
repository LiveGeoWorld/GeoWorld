"""Lossless Region C reading and read-only reuse of its static fact predicates."""

from copy import deepcopy


def read_ordinary_constraints(evidence):
    value = evidence.get("ordinary_constraints", [])
    if not isinstance(value, list) or any(not isinstance(row, dict) for row in value):
        raise ValueError("region_ordinary_constraints_schema_unresolved")
    return deepcopy(value)


def check_source_region_date(source, context):
    """Recheck frozen C0 over the replayed R+ pool at the activity timestamp."""
    from task_module.task_types.region_aware.generator import (
        _region_opening_intervals, _region_weekday_index,
    )
    gt = source["gt"]
    saved = gt["stage3_private_evidence"]
    target_id = saved["target"]["place_id"]
    places = (gt.get("dynamic_source_graph") or {}).get("main_pois") or []
    if not any(place["place_id"] == target_id for place in places):
        return {"status": "unresolved", "reason": "region_source_target_evidence_missing"}
    dated = {**source, "time_context": context,
             "gt": {**gt, "region_ordinary_constraints": read_ordinary_constraints(saved)}}
    accepted = [place["place_id"] for place in matching_places(dated, places)]
    weekday = _region_weekday_index(context)
    proof = {
        "status": "accepted" if accepted == [target_id] else "rejected",
        "target_place_id": target_id,
        "accepted_place_ids": accepted,
        "activity_time": context["instruction_time"],
        "weekday_index": weekday,
        "regular_opening_minutes": {
            place["place_id"]: _region_opening_intervals(place, weekday) for place in places
        },
    }
    if proof["status"] == "rejected":
        proof["reason"] = "region_source_c0_no_longer_locks_p0"
    return proof


def matching_places(source, places, *, route_index=None):
    """Evaluate unchanged C, not P1 direction/candidate selection.

    Call at proof time only. Missing legacy C remains the legacy solver's
    responsibility; production sources carry an explicit lossless list.
    """
    from task_module.task_types.region_aware.generator import (
        _region_constraint_matches_place, _region_weekday_index, _stage3_route_index,
    )
    from .region_distance_preference import TYPE, valid, distance, within
    gt = source.get("gt") or {}
    constraints = gt.get("region_ordinary_constraints")
    if constraints is None:
        return deepcopy(places)
    if not isinstance(constraints, list):
        raise ValueError("region_ordinary_constraints_schema_unresolved")
    constraints = [row for row in constraints if row.get("enabled", True)]
    route_types = {"route_duration_range", "walking_distance_range", TYPE}
    if route_index is None and any(row.get("type") in route_types for row in constraints):
        # Empty effective rows are meaningful (no usable routes), not a reason
        # to reload pre-event facts. Reuse the static predicate with C1 facts.
        from .source_route_effects import frozen_routes
        rows = source.get("_effective_route_rows")
        if rows is None:
            rows = frozen_routes(source)
        route_index = _stage3_route_index({"cache": rows})
    supported = {"primary_type", "district_name", "service_feature", "price_maximum",
                 "price_target_amount", "opens_by", "closes_at_or_after", *route_types}
    for row in constraints:
        if row.get("type") not in supported:
            raise ValueError(f"region_constraint_type_unresolved:{row.get('type')}")
        if row.get('type') == TYPE and not valid(row):
            raise ValueError('region_distance_preference_contract_invalid')
    weekday = (_region_weekday_index(source.get("time_context") or {})
               if any(row.get("type") in {"opens_by", "closes_at_or_after"} for row in constraints) else 0)
    def matches(place, row):
        if row['type'] == TYPE:
            return within(distance(place, gt.get('character') or {}, route_index or {}), row)
        return _region_constraint_matches_place(
            place, row, character=gt.get('character') or {}, route_index=route_index or {},
            district_names=gt.get('region_district_names') or {}, weekday_index=weekday)
    return [deepcopy(place) for place in places if all(matches(place, row) for row in constraints)]
