"""Private candidate-date checks over resolved C dependencies and event history.

Static route tasks define departure as the instruction time.  A type-specific
reader may therefore derive a route-use interval from that instruction time and
the route's already frozen duration.  ``episode_end`` remains a lifecycle
boundary and is never substituted for the route's actual use interval.
"""

from datetime import datetime, timedelta, timezone

from task_module.task_types.safety_planning.occupancy import geometry


def route_use_window(*, instruction_time: str, duration_seconds: int,
                     start_offset_seconds: int = 0) -> dict[str, str]:
    """Return the frozen route's use interval beginning at instruction time.

    This is deliberately small and deterministic: it does not call a map API,
    change a route, or infer a start from ``episode_end``.  Callers must pass
    the duration of the selected frozen route (including any explicitly
    modelled stops).
    """
    if type(start_offset_seconds) is not int or start_offset_seconds < 0:
        raise ValueError("route offset must be a nonnegative integer number of seconds")
    start = _instant(instruction_time) + timedelta(seconds=start_offset_seconds)
    if type(duration_seconds) is not int or duration_seconds <= 0:
        raise ValueError("route duration must be a positive integer number of seconds")
    end = start + timedelta(seconds=duration_seconds)
    return {"start": start.isoformat(), "end": end.isoformat()}


def _instant(value):
    stamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if stamp.tzinfo is None:
        raise ValueError("timestamp must include a timezone")
    return stamp.astimezone(timezone.utc)


def _window(row, *, event=False):
    if not event and row.get("task_time"):
        point = _instant(row["task_time"])
        return point, point, True
    window = row.get("active_window")
    if event and not isinstance(window, dict) and row.get("activation_time"):
        # Ledger state transitions are effective from activation_time until an
        # explicit replacement/end.  Missing end is intentionally unresolved
        # by callers rather than silently treated as already finished.
        window = {"start": row.get("activation_time"),
                  "end": row.get("end_time") or row.get("deactivation_time") or row.get("expires_at")}
    if not isinstance(window, dict) or not window.get("start"):
        raise ValueError("missing actual use/event window")
    start = _instant(window["start"])
    end = _instant(window["end"]) if window.get("end") else None
    if end is None and not event:
        raise ValueError("dependency use window has no end")
    if end is not None and end <= start:
        raise ValueError("window end must follow its start")
    return start, end, False


def _overlaps(use, event):
    start, end, point = use
    event_start, event_end, _ = event
    if point:
        return event_start <= start and (event_end is None or start < event_end)
    return event_start < end and (event_end is None or start < event_end)


def check_event_conflicts(*, dependencies, events, world_binding, instruction_time=None):
    """Check each C footprint against historical events, not protection rows.

    Each record has a reference, exact geometry, world_binding, and active_window
    (or task_time for a genuine point dependency). An event may have no known end.
    Empty events means the caller has loaded and verified an empty history;
    unavailable history is None and is never interpreted as empty.
    """
    result = {"status": "accepted", "conflicts": [], "issues": []}
    if not dependencies or events is None or not world_binding:
        return {**result, "status": "unresolved", "issues": [
            "resolved C dependencies, loaded event history and world binding are required"]}
    uses, history = [], []
    for label, rows, destination in (("dependency", dependencies, uses), ("event", events, history)):
        for row in rows:
            try:
                if (label == "dependency" and row.get("dependency_kind") == "route"
                        and not row.get("active_window") and not row.get("task_time")):
                    # Relative route timings become absolute only after the
                    # allocator selects the candidate instruction time. Later
                    # legs carry elapsed travel/stops as their explicit offset.
                    row = {**row, "active_window": route_use_window(
                        instruction_time=instruction_time,
                        duration_seconds=row.get("duration_seconds"),
                        start_offset_seconds=row.get("start_offset_seconds", 0),
                    )}
                if row.get("world_binding") != world_binding:
                    raise ValueError("world/city/version binding mismatch")
                if not row.get("ref"):
                    raise ValueError("record reference is missing")
                window = _window(row, event=label == "event")
                if label == "event":
                    # Preserve one canonical window for both comparison and
                    # reporting; activation-only ledger rows have no original
                    # active_window key. Never mutate the caller's history.
                    row = {**row, "active_window": {
                        "start": window[0].isoformat(),
                        "end": window[1].isoformat() if window[1] else None,
                    }}
                destination.append((row, geometry(row.get("geometry")), window))
            except (AttributeError, TypeError, ValueError) as exc:
                result["issues"].append(f"{label}: {exc}")
    for dependency, footprint, use_window in uses:
        for event, impact, event_window in history:
            if footprint.intersects(impact) and _overlaps(use_window, event_window):
                result["conflicts"].append({
                    "dependency_ref": dependency["ref"], "event_ref": event["ref"],
                    "use_window": dependency.get("active_window"),
                    "task_time": dependency.get("task_time"),
                    "event_window": event["active_window"],
                    "event_end": event["active_window"].get("end"),
                })
    result["status"] = "unresolved" if result["issues"] else (
        "rejected" if result["conflicts"] else "accepted")
    return result


class CandidateDateValidator:
    """Run type-specific C/GT comparison and geometry checks for every date.

    evaluate(source, context) returns resolved dependencies plus a status proving
    the source task's own correctness contract is preserved. That contract may
    be Boolean feasibility or multiple acceptable answers, not necessarily a
    unique POI. Missing evaluation support is unresolved, not an invalid task.
    """

    def __init__(self, *, evaluate, events, world_binding):
        self.evaluate = evaluate
        self.events = events
        self.world_binding = world_binding

    def __call__(self, source, context):
        check = self.evaluate(source, context)
        if not isinstance(check, dict) or check.get("status") not in {"accepted", "rejected", "unresolved"}:
            return {"status": "unresolved", "issues": ["invalid C/GT evaluation result"]}
        if check["status"] != "accepted":
            return check
        conflicts = check_event_conflicts(
            dependencies=check.get("dependencies"), events=self.events,
            world_binding=self.world_binding,
            instruction_time=context.get("instruction_time"),
        )
        return {"status": conflicts["status"], "source_correctness": check,
                "event_conflicts": conflicts}
