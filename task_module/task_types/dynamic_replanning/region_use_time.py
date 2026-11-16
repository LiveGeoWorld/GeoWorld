"""Region activity clock from its verified plan, not the legacy date anchor."""

from task_module.task_types.region_aware.solver import solve_region_plan


def verified_region_use_time(source, date_anchor):
    gt = source.get("gt") or {}
    if 'region_decision' in gt:
        # Native Contextual Choice stores a public instruction/activity clock,
        # not the legacy solver's generated 10:00 schedule. Inherit that clock
        # without re-proving P0 or turning an old default into a new constraint.
        return date_anchor
    graph = gt.get("dynamic_source_graph") or {}
    solved = solve_region_plan(
        gt.get("constraints") or [], graph.get("main_pois") or gt.get("main_pois") or [],
        graph.get("distractors") or gt.get("distractors") or [],
        graph.get("route_data") or gt.get("route_data") or {}, gt.get("character") or {})
    plan = solved.get("expected_plan") or {}
    events = plan.get("events") or []
    if not solved.get("expected_feasible") or not events:
        raise ValueError("region_activity_plan_not_proved")
    selected = set(plan.get("selected_place_ids") or [])
    if not selected or {row.get("place_id") for row in events} != selected:
        raise ValueError("region_activity_plan_identity_mismatch")
    starts = []
    for event in events:
        clock = str(event.get("start") or "")
        try:
            hour, minute = map(int, clock.split(":"))
            if not (0 <= hour < 24 and 0 <= minute < 60):
                raise ValueError("out of day")
        except (TypeError, ValueError):
            raise ValueError(f"region_activity_clock_invalid:{clock}") from None
        starts.append(date_anchor.replace(hour=hour, minute=minute, second=0, microsecond=0))
    # A stored source plan must not be silently overwritten when it describes
    # the same target but a different clock. The legacy instruction timestamp
    # is deliberately NOT treated as an explicit user constraint.
    stored = gt.get("expected_plan") or {}
    if set(stored.get("selected_place_ids") or []) == selected:
        existing = {row.get("place_id"): row.get("start") for row in stored.get("events") or []}
        for event in events:
            if event["place_id"] in existing and existing[event["place_id"]] != event["start"]:
                raise ValueError(f"region_source_plan_clock_conflict:{event['place_id']}:"
                                 f"{existing[event['place_id']]}!={event['start']}")
    return min(starts)
