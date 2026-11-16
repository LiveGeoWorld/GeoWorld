"""Assign Dynamic episode dates without mutating static source artifacts."""

from __future__ import annotations

from copy import deepcopy
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from shared.io import read_json
from task_module._shared.clustered_time import assign_clustered_time
from task_module.task_types.dynamic_replanning.route_occupancy import route_rows
from task_module.task_types.safety_planning.calendar_data import load_calendar


class DynamicTimeAssignmentError(ValueError):
    """The frozen source does not contain enough structured date information."""


REGION_DATE_PENDING = "缺少结构化日期，暂不能自动重分配"


def _itinerary_slot_use_times(source: dict[str, Any], first_day: datetime) -> dict[str, str]:
    gt = source.get("gt") if isinstance(source.get("gt"), dict) else {}
    result: dict[str, str] = {}
    for menu in gt.get("menus", []) or []:
        if not isinstance(menu, dict):
            continue
        day = menu.get("day")
        if type(day) is not int or day < 1:
            continue
        for collection in ("required_slots", "optional_slots"):
            for slot in menu.get(collection, []) or []:
                if not isinstance(slot, dict) or not slot.get("forced_candidate_place_id"):
                    continue
                slot_id = str(slot.get("slot_id") or "")
                interval = slot.get("time_range")
                if not slot_id or not isinstance(interval, (list, tuple)) or not interval:
                    continue
                try:
                    from task_module.task_types.itinerary.clock_precision import clock_seconds
                    seconds = clock_seconds(str(interval[0]))
                    day_start = first_day.replace(hour=0, minute=0, second=0, microsecond=0)
                    result[slot_id] = (day_start + timedelta(days=day - 1, seconds=seconds)).isoformat()
                except (TypeError, ValueError):
                    continue
    return result


def attach_dynamic_request_window(context: dict[str, Any], task_type: str,
                                  rng: Any, source: dict[str, Any] | None = None) -> dict[str, Any]:
    """Add a Dynamic-only request checkpoint without moving the source C clock.

    This assigns the start of the planning interaction, not event times or a
    resource-use deadline. Those are resolved by the later event construction.
    """
    result = deepcopy(context)
    raw = result.get("instruction_time") or result.get("episode_start")
    if not raw:
        raise DynamicTimeAssignmentError("dynamic source has no activity anchor")
    anchor = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    if anchor.tzinfo is None:
        raise DynamicTimeAssignmentError("dynamic activity anchor must be timezone-aware")
    if task_type == "itinerary":
        slot_times = _itinerary_slot_use_times(source or {}, anchor)
        if not slot_times:
            raise DynamicTimeAssignmentError("itinerary has no structured first-slot use time")
        first_slot = min(datetime.fromisoformat(value) for value in slot_times.values())
        anchor = first_slot
        lead_min = rng.randint(12 * 60, 48 * 60)
        scenario = "rolling_itinerary"
    elif task_type == "region_aware":
        from .region_use_time import verified_region_use_time
        try:
            anchor = verified_region_use_time(source or {}, anchor)
        except ValueError as exc:
            raise DynamicTimeAssignmentError(str(exc)) from exc
        lead_min = rng.randint(60, 180)
        scenario = "pre_use_replanning"
    elif task_type in {"route_planning", "safety_planning", "multi_entity"}:
        lead_min = rng.randint(60, 180)
        scenario = "pre_use_replanning"
    else:
        raise DynamicTimeAssignmentError(f"unsupported dynamic planning window: {task_type}")
    request_time = (anchor - timedelta(minutes=lead_min)).isoformat()
    result["request_time"] = request_time
    result["episode_start"] = request_time
    result["planning_window"] = {
        "scenario": scenario,
        "request_time": request_time,
        "activity_anchor_time": anchor.isoformat(),
        "lead_minutes": lead_min,
        "event_schedule_status": "not_assigned",
    }
    if task_type == "itinerary":
        result["planning_window"]["slot_use_times"] = slot_times
        from .planning_window import itinerary_deadline
        try:
            result["planning_window"]["end_time"] = itinerary_deadline(result, (source or {}).get("gt") or {})
            result["episode_end"] = result["planning_window"]["end_time"]
        except ValueError:
            result["planning_window"]["end_time_status"] = "explicit_end_time_unresolved"
    else:
        result["planning_window"]["end_time"] = anchor.isoformat()
    return result


def _region_date_pending(source: dict[str, Any]) -> bool:
    gt = source.get("gt") or {}
    evidence = gt.get("stage3_private_evidence") or {}
    rule = evidence.get("selected_regional_rule") or {}
    # Missing classification is unknown, not proof of a non-festival task.
    return not isinstance(rule, dict) or not _region_log_metadata(source)


def _region_log_metadata(source: dict[str, Any]) -> dict[str, Any] | None:
    """Read matching raw Stage-1 metadata when a retained log is available."""
    gt = source.get("gt") or {}
    rule = (gt.get("stage3_private_evidence") or {}).get("selected_regional_rule") or {}
    if not isinstance(rule, dict):
        return None
    category = str(rule.get("rule_category") or "").strip()
    scene = str(rule.get("scene") or "").strip()
    dates = rule.get("source_dates") or rule.get("event_dates")
    if category or scene or dates:
        return {"rule_category": category, "scene": scene, "source_dates": dates}
    root = Path(str(source.get("region_source_root") or ""))
    if not root.is_dir() or not rule.get("statement"):
        return None
    # Two retained Stage-1 layouts exist in frozen cultural artifacts: the
    # newer ``stage1_extraction`` directory and the earlier
    # ``rule_extraction`` name used by existing fixtures.
    logs = list(root.glob("region_source_pipeline_*/_work/stage1_extraction/*.json"))
    logs.extend(root.glob("region_source_pipeline_*/_work/rule_extraction/*.json"))
    for log in logs:
        try:
            payload = read_json(log)
        except (OSError, ValueError, TypeError):
            continue
        for candidate in payload.get("rule_candidates", []) if isinstance(payload, dict) else []:
            if isinstance(candidate, dict) and candidate.get("clauses") and any(
                    clause.get("statement") == rule.get("statement")
                    for clause in candidate.get("clauses", []) if isinstance(clause, dict)):
                return {"rule_category": candidate.get("rule_category", ""),
                        "scene": candidate.get("scene", ""),
                        "source_dates": (candidate.get("scope") or {}).get("time_context")}
    return None


def _local_start(context: dict[str, Any], timezone_name: str) -> datetime:
    raw = context.get("instruction_time") or context.get("episode_start")
    if not raw:
        raise DynamicTimeAssignmentError("source task has no absolute start time")
    stamp = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    if stamp.tzinfo is None:
        raise DynamicTimeAssignmentError("source task time must be timezone-aware")
    zone = ZoneInfo(timezone_name)
    # Historical static tasks sometimes serialized the host offset (+08:00)
    # while separately and correctly naming the task's city timezone.  Their
    # public/sandbox clock is the written wall time, so converting the instant
    # would silently change C (for example London 22:45 -> 14:45).  Preserve
    # the authored wall-clock fields and bind them to the declared city zone.
    # Newly written timestamps already carry the matching offset and produce
    # the same result through this path.
    return stamp.replace(tzinfo=zone)


def _previous_dynamic_times(root: Path, timezone_name: str) -> list[str]:
    values: list[str] = []
    task_root = root / "tasks"
    if not task_root.is_dir():
        return values
    for folder in task_root.iterdir():
        path = folder / "task.json"
        if not path.is_file():
            continue
        try:
            task = read_json(path)
            context = task.get("time_context") if isinstance(task, dict) else None
            raw = context.get("instruction_time") if isinstance(context, dict) else None
            if raw:
                values.append(str(raw))
        except (OSError, ValueError, TypeError):
            continue
    return values


def _festival_source_dates(source: dict[str, Any], calendar: dict[str, Any]) -> set[date] | None:
    """Read only explicit structured dates; never infer a festival date from prose."""
    gt = source.get("gt") if isinstance(source.get("gt"), dict) else {}
    evidence = gt.get("stage3_private_evidence") if isinstance(gt, dict) else {}
    rule = evidence.get("selected_regional_rule") if isinstance(evidence, dict) else {}
    if not isinstance(rule, dict):
        return None
    category = str(rule.get("rule_category") or "").casefold()
    scene = str(rule.get("scene") or "").casefold()
    if category not in {"festival", "holiday", "regional_event"} and not any(
        token in scene for token in ("festival", "holiday")
    ):
        return None
    raw = rule.get("source_dates") or rule.get("event_dates")
    if raw is None and isinstance(rule.get("active_window"), dict):
        raw = [rule["active_window"].get("start", "")[:10], rule["active_window"].get("end", "")[:10]]
    if isinstance(raw, str):
        raw = [raw]
    if isinstance(raw, list):
        dates = set()
        for value in raw:
            try:
                dates.add(date.fromisoformat(str(value)[:10]))
            except ValueError:
                parsed = None
                for pattern in ("%d %B", "%B %d", "%d %b", "%b %d"):
                    try:
                        parsed = datetime.strptime(str(value).strip(), pattern).date().replace(
                            year=calendar["year"])
                        break
                    except ValueError:
                        continue
                if parsed is not None:
                    dates.add(parsed)
        if dates:
            return {day for day in dates if day.year == calendar["year"]}
    raise DynamicTimeAssignmentError(
        "region festival source has no structured source date; prose cannot determine the date"
    )


def _selected_route_duration_seconds(source: dict[str, Any]) -> int | None:
    """Return the selected frozen route duration plus explicit stop dwell."""
    gt = source.get("gt") if isinstance(source.get("gt"), dict) else {}
    route_ids = gt.get("correct_leg_route_ids")
    rows = route_rows(source)
    if not isinstance(route_ids, list) or not rows:
        return None
    total = 0
    for route_id in route_ids:
        row = rows.get(str(route_id))
        route = row.get("route") if isinstance(row, dict) else None
        seconds = route.get("duration_s") if isinstance(route, dict) else None
        if type(seconds) is not int or seconds <= 0:
            return None
        total += seconds
    constraints = gt.get("constraints") if isinstance(gt.get("constraints"), dict) else {}
    stop_durations = constraints.get("stop_durations_min")
    if isinstance(stop_durations, list):
        if not all(type(value) is int and value >= 0 for value in stop_durations):
            return None
        total += sum(stop_durations) * 60
    elif type(constraints.get("stop_duration_min")) is int:
        if constraints["stop_duration_min"] < 0:
            return None
        total += constraints["stop_duration_min"] * 60
    return total or None


def assign_dynamic_time_context(*, source: dict[str, Any], output_root: Path,
                                rng: Any, candidate_checker: Any = None) -> tuple[dict[str, Any], dict[str, Any]]:
    """Create a Dynamic-only time context and audit from a static source copy.

    Static source files are never opened for writing. The original local clock
    is retained; ordinary task weekdays remain fixed, while Itinerary uses its
    explicit construction-DAG start weekday because that is part of its C/GT
    contract.
    """
    original = deepcopy(source.get("time_context") or {})
    city_id = str(source.get("city_id") or "")
    task_type = str(source.get("task_type") or "")
    if task_type == "region_aware":
        evidence = (source.get("gt") or {}).get("stage3_private_evidence") or {}
        include_date = evidence.get("include_calendar_date")
        if type(include_date) is not bool:
            raise DynamicTimeAssignmentError("region_source_date_visibility_missing")
        if include_date:
            if candidate_checker is not None:
                checked = candidate_checker(original)
                if isinstance(checked, dict) and checked.get("status") in {"rejected", "unresolved"}:
                    raise DynamicTimeAssignmentError(str(checked.get("reason") or "region_fixed_date_rejected"))
            return attach_dynamic_request_window(original, task_type, rng, source), {
                "status": "retained_public_region_date", "planning_request_assigned": True,
            }
    try:
        calendar = load_calendar(city_id)
    except (OSError, ValueError, KeyError) as exc:
        if task_type == "region_aware":
            raise DynamicTimeAssignmentError(f"region_calendar_unavailable:{exc}") from exc
        return original, {"status": "calendar_unavailable", "reason": str(exc)}
    local = _local_start(original, calendar["timezone"])
    # Safety already uses the reviewed allocator. Keep its verified date for the
    # Dynamic copy while still making the source boundary explicit.
    if task_type == "safety_planning":
        return attach_dynamic_request_window(original, task_type, rng), {
            "status": "reused_safety_allocator_date", "date": local.date().isoformat(),
            "planning_request_assigned": True,
        }
    required_weekday = local.weekday()
    gt = source.get("gt") if isinstance(source.get("gt"), dict) else {}
    dag = gt.get("construction_dag") if isinstance(gt, dict) else {}
    if task_type == "itinerary" and isinstance(dag, dict):
        value = dag.get("start_weekday_index")
        if isinstance(value, int):
            # Itinerary construction uses Sunday=0, while ``date.weekday``
            # (and the calendar allocator) uses Monday=0.
            required_weekday = (value - 1) % 7
    try:
        context, audit = assign_clustered_time(
            calendar=calendar,
            previous_times=_previous_dynamic_times(Path(output_root), calendar["timezone"]),
            source_dates=None,
            available_minutes=lambda _day: [local.hour * 60 + local.minute],
            rng=rng,
            required_minute=local.hour * 60 + local.minute,
            required_weekday=required_weekday,
            candidate_checker=candidate_checker,
        )
    except ValueError as exc:
        # No candidate with an auditable C/event relationship is a construction
        # limitation, not proof that the static source has no valid solution.
        raise DynamicTimeAssignmentError(str(exc)) from exc
    old_start_raw = original.get("episode_start") or original.get("instruction_time")
    old_end_raw = original.get("episode_end")
    new_start = datetime.fromisoformat(context["instruction_time"])
    route_duration = _selected_route_duration_seconds(source) if task_type == "route_planning" else None
    if route_duration is not None:
        # Static route semantics define instruction_time as departure.  Do not
        # carry a legacy synthetic episode_end into the route-use interval.
        context["episode_end"] = (new_start + timedelta(seconds=route_duration)).isoformat()
    elif old_start_raw and old_end_raw:
        old_start = datetime.fromisoformat(str(old_start_raw).replace("Z", "+00:00"))
        old_end = datetime.fromisoformat(str(old_end_raw).replace("Z", "+00:00"))
        duration = old_end - old_start
        if duration.total_seconds() > 0:
            context["episode_end"] = (new_start + duration).isoformat()
    context["source"] = "dynamic_clustered_date_assignment.v1"
    context["allocation_audit"] = audit
    result_audit = {"status": "reassigned", **audit}
    if task_type == "itinerary" and isinstance(dag, dict) and isinstance(
            dag.get("start_weekday_index"), int):
        result_audit.update({
            "weekday_origin": "construction_dag.start_weekday_index",
            "required_weekday": required_weekday,
            "source_date_weekday": local.weekday(),
        })
    context = attach_dynamic_request_window(context, task_type, rng, source)
    result_audit["planning_request_assigned"] = True
    return context, result_audit
