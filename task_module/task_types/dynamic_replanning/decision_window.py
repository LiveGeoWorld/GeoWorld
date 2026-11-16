"""Ordinary Dynamic decisions end at the planning anchor, not after travel."""

from .date_validation import _instant


def decision_end(context):
    value = (context.get("planning_window") or {}).get("activity_anchor_time") or context.get("instruction_time")
    if not value:
        raise ValueError("dynamic_decision_anchor_missing")
    _instant(value)
    return value


def history_end(source, context, uses):
    if source.get("task_type") == "itinerary" or not source.get("task_type"):
        from .date_validation import _window
        return max(_window(row)[1] for row in uses)
    return _instant(decision_end(context))
