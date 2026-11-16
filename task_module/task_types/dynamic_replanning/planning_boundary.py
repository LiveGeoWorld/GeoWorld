"""Check authored publication times against the assigned Dynamic window."""

from task_module.task_types.safety_planning.spacetime import _instant


def validate_planning_boundary(source, events):
    context = source.get("time_context") or {}
    request = context.get("request_time")
    window = context.get("planning_window") or {}
    # Legacy solver-only fixtures have no derived Dynamic request clock.
    # The formal allocator supplies request_time for every new episode.
    if not request:
        return
    start = _instant(request)
    anchor = window.get("activity_anchor_time") or context.get("instruction_time")
    if not anchor:
        raise ValueError("dynamic_execution_anchor_missing")
    end = _instant(anchor)
    if end <= start:
        raise ValueError("dynamic_planning_window_invalid")
    for event in events:
        occurred = _instant(str(event.get("activation_time") or ""))
        if occurred <= start:
            raise ValueError("dynamic_event_not_after_initial_request")
        if source.get("task_type") != "itinerary" and occurred >= end:
            raise ValueError("dynamic_event_outside_pre_execution_window")
