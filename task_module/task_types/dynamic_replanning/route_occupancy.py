"""Adapt Dynamic route scopes to the shared Safety occupancy primitives."""

from __future__ import annotations

from copy import deepcopy
from functools import lru_cache
from typing import Any

from shapely.geometry import LineString, mapping

from task_module.task_types.dynamic_replanning.date_validation import route_use_window
from shared.io import read_json
from world_module.registry import resolve_world_route_cache


def route_rows(source: dict[str, Any]) -> dict[str, dict[str, Any]]:
    gt = source.get("gt") if isinstance(source.get("gt"), dict) else {}
    # Dynamic construction is bound to the immutable world-level cache. The
    # task-local projection is materialized by SourceLoader; unrelated prior
    # event scopes are resolved lazily from the same version-bound asset.
    # ``all_routes_in_task`` is only the
    # legacy static-task view and remains a fixture/backward-compatibility
    # fallback for older sources that have no dynamic graph.
    dynamic_graph = gt.get("dynamic_route_graph")
    rows = (dynamic_graph.get("world_route_records")
            if isinstance(dynamic_graph, dict) and "world_route_records" in dynamic_graph
            else dynamic_graph.get("route_records")
            if isinstance(dynamic_graph, dict) and "route_records" in dynamic_graph
            else gt.get("all_routes_in_task"))
    if not isinstance(dynamic_graph, dict):
        graph = gt.get("dynamic_source_graph") or {}
        if "route_records" in graph:
            rows = graph["route_records"]
        elif "itinerary_dynamic_route_cache" in gt:
            rows = gt["itinerary_dynamic_route_cache"]
        elif "safety_choice" in gt:
            rows = (gt["safety_choice"].get("route_cache") or {}).get("cache", [])
    if not isinstance(rows, list):
        return {}
    return {str(row.get("route_id")): row for row in rows if isinstance(row, dict) and row.get("route_id")}


def _route_geometry(row: dict[str, Any]) -> dict[str, Any]:
    route = row.get("route") if isinstance(row.get("route"), dict) else {}
    points = route.get("polyline_points")
    if not isinstance(points, list):
        raise ValueError("shared route lacks polyline_points")
    coords = []
    for point in points:
        if not isinstance(point, dict) or point.get("lat") is None or point.get("lng") is None:
            raise ValueError("shared route has invalid polyline point")
        coords.append((float(point["lng"]), float(point["lat"])))
    if len(coords) < 2:
        raise ValueError("shared route geometry has fewer than two points")
    return mapping(LineString(coords))


def route_dependencies(source: dict[str, Any], instruction_time: str) -> list[dict[str, Any]]:
    """Build C route occupancy rows from the immutable task route projection."""
    gt = source.get("gt") if isinstance(source.get("gt"), dict) else {}
    ids = gt.get("correct_leg_route_ids")
    rows = route_rows(source)
    if not isinstance(ids, list) or not ids:
        raise ValueError("source has no selected route legs")
    result = []
    constraints = gt.get("constraints") if isinstance(gt.get("constraints"), dict) else {}
    stop_durations = constraints.get("stop_durations_min")
    if isinstance(stop_durations, list):
        if not all(type(value) is int and value >= 0 for value in stop_durations):
            raise ValueError("route stop durations are invalid")
    elif type(constraints.get("stop_duration_min")) is int and constraints["stop_duration_min"] >= 0:
        stop_durations = [constraints["stop_duration_min"]] * max(0, len(ids) - 1)
    else:
        stop_durations = []
    offset = 0
    for index, route_id in enumerate(ids):
        row = rows.get(str(route_id))
        if not row:
            raise ValueError(f"selected route is absent from shared route projection: {route_id}")
        route = row.get("route") if isinstance(row.get("route"), dict) else {}
        duration = route.get("duration_s")
        if type(duration) is not int or duration <= 0:
            raise ValueError(f"selected route has no usable duration: {route_id}")
        result.append({
            "ref": f"route:{route_id}", "dependency_kind": "route",
            "world_binding": source.get("world_binding") or source.get("city_version"),
            "geometry": _route_geometry(row), "duration_seconds": duration,
            "start_offset_seconds": offset,
            "active_window": route_use_window(
                instruction_time=instruction_time, duration_seconds=duration,
                start_offset_seconds=offset,
            ),
        })
        offset += duration
        # A route leg's C interval includes the explicitly modelled dwell at
        # each intermediate stop.  That dwell belongs between this leg and the
        # next one, so it shifts all later route segments but is not attached
        # to either segment's geometry.
        if index < len(ids) - 1 and index < len(stop_durations):
            offset += stop_durations[index] * 60
    return result


def route_boolean_dependencies(
    source: dict[str, Any], instruction_time: str, *,
    effective_overlay: dict[str, Any] | None = None,
    selected_route_ids: list[str] | None = None,
    checkpoint_time: str | None = None,
) -> list[dict[str, Any]]:
    """Protect every frozen route that can participate in the Boolean test.

    A false GT has no selected correct route. Enumerate ordered combinations
    under the unchanged non-time C, then retain each leg's actual possible
    use window. This never calls a map API or invents a route.
    """
    from .transition_builder import _route_candidates

    gt = source.get("gt") if isinstance(source.get("gt"), dict) else {}
    overlay = effective_overlay or {}
    constraints = dict(overlay.get("effective_constraints") or gt.get("constraints") or {})
    constraints.pop("time_budget_min", None)
    delays = overlay.get("delay_seconds_by_route") or {}
    candidates = _route_candidates(
        gt, effective_constraints=constraints,
        unavailable_leg_modes=overlay.get("unavailable_leg_modes") or [],
        delay_seconds_by_route=delays,
    )
    if selected_route_ids is not None:
        candidates = [candidate for candidate in candidates
                      if candidate.get("route_ids") == selected_route_ids]
        if not candidates:
            raise ValueError("selected Boolean route is not in the frozen effective candidate set")
    rows = route_rows(source)
    result: list[dict[str, Any]] = []
    seen: set[tuple[str, int, int]] = set()
    for candidate in candidates:
        offset = 0
        for leg in candidate.get("legs") or []:
            route_id = str(leg.get("route_id") or "")
            row = rows.get(route_id)
            duration = leg.get("duration_s")
            if not row or type(duration) is not int or duration <= 0:
                raise ValueError(f"Boolean route lacks frozen geometry or duration: {route_id}")
            delay = delays.get(route_id, 0)
            if type(delay) is not int or delay < 0:
                raise ValueError(f"Boolean route has invalid effective delay: {route_id}")
            duration += delay
            key = (route_id, offset, duration)
            if key not in seen:
                seen.add(key)
                item = {
                    "ref": f"route:{route_id}", "dependency_kind": "route",
                    "world_binding": source.get("world_binding") or source.get("city_version"),
                    "geometry": _route_geometry(row), "duration_seconds": duration,
                    "start_offset_seconds": offset,
                }
                if checkpoint_time is not None:
                    item["task_time"] = checkpoint_time
                else:
                    item["active_window"] = route_use_window(
                        instruction_time=instruction_time, duration_seconds=duration,
                        start_offset_seconds=offset,
                    )
                result.append(item)
            offset += duration + int(leg.get("dwell_min") or 0) * 60
    return result


def route_protection_dependencies(source: dict[str, Any], instruction_time: str) -> list[dict[str, Any]]:
    """Use the selected witness for true; the full Boolean search for false."""
    gt = source.get("gt") if isinstance(source.get("gt"), dict) else {}
    if gt.get("expected_feasible") is True:
        return route_dependencies(source, instruction_time)
    if gt.get("expected_feasible") is False:
        return route_boolean_dependencies(source, instruction_time)
    raise ValueError("route source has no Boolean static GT")


def route_episode_protections(
    source: dict[str, Any], transition: dict[str, Any],
    time_context: dict[str, Any],
) -> list[dict[str, Any]]:
    """Record the proved P0 checkpoint and post-event P1 use separately."""
    instruction_time = str(time_context.get("instruction_time") or "")
    request_time = str(time_context.get("request_time") or time_context.get("episode_start") or "")
    baseline = transition.get("baseline_solution") or {}
    final = transition.get("post_event_solution") or {}
    overlay = transition.get("post_event_solver_input") or {}
    if not instruction_time or not request_time or type(baseline.get("expected_feasible")) is not bool \
            or type(final.get("expected_feasible")) is not bool:
        raise ValueError("route episode lacks proved Boolean checkpoints and absolute times")
    initial_ids = list(baseline.get("route_ids") or []) if baseline["expected_feasible"] else None
    final_ids = list(final.get("route_ids") or []) if final["expected_feasible"] else None
    if baseline.get('solver') == 'inherited_static_gt' and baseline['expected_feasible']:
        # Ground the stored witness, without re-solving its original C.
        initial = route_dependencies(source, instruction_time)
        for row in initial:
            row.pop('active_window', None)
            row['task_time'] = request_time
    else:
        initial = route_boolean_dependencies(
            source, instruction_time, selected_route_ids=initial_ids,
            checkpoint_time=request_time,
        )
    later = route_boolean_dependencies(
        source, instruction_time, effective_overlay=overlay,
        selected_route_ids=final_ids,
        checkpoint_time=(time_context.get("planning_window") or {}).get("activity_anchor_time") or instruction_time,
    )
    return ([{**row, "decision_phase": "initial_p0"} for row in initial]
            + [{**row, "decision_phase": "final_p1"} for row in later])


def event_route_geometry(source: dict[str, Any], event: dict[str, Any]) -> dict[str, Any]:
    """Resolve a private Dynamic route scope through the shared route projection."""
    if event.get("geometry") and event.get("world_binding") == source.get("world_binding"):
        from task_module.task_types.safety_planning.occupancy import geometry
        return mapping(geometry(event["geometry"]))
    scope = event.get("route_scope")
    if not isinstance(scope, dict):
        raise ValueError("Dynamic route event lacks a private shared-route scope")
    cache_path = None
    matches = [row for row in route_rows(source).values()
               if str(row.get("origin_place_id")) == str(scope.get("origin_place_id"))
               and str(row.get("dest_place_id")) == str(scope.get("dest_place_id"))
               and str(row.get("mode")) == str(scope.get("mode"))]
    if not matches:
        binding = str(source.get("world_binding") or "").split("/")
        if len(binding) != 3 or not binding[2].startswith("v"):
            raise ValueError("Dynamic route event has no version-bound world cache")
        path = resolve_world_route_cache(binding[0], binding[1], binding[2][1:])
        if not path:
            raise ValueError("Dynamic route event world cache is unavailable")
        cache_path = str(path)
        matches = [row for row in _frozen_world_route_rows(str(path))
                   if str(row.get("origin_place_id")) == str(scope.get("origin_place_id"))
                   and str(row.get("dest_place_id")) == str(scope.get("dest_place_id"))
                   and str(row.get("mode")) == str(scope.get("mode"))]
    if len(matches) != 1:
        raise ValueError("Dynamic route event does not resolve to one shared frozen route")
    row = matches[0]
    if not isinstance(row.get("route"), dict) and row.get("route_ref"):
        if not cache_path:
            binding = str(source.get("world_binding") or "").split("/")
            if len(binding) != 3 or not binding[2].startswith("v"):
                raise ValueError("Dynamic route alias has no version-bound world cache")
            resolved_path = resolve_world_route_cache(binding[0], binding[1], binding[2][1:])
            if not resolved_path:
                raise ValueError("Dynamic route alias world cache is unavailable")
            cache_path = str(resolved_path)
        by_id = {str(item.get("route_id") or ""): item for item in _frozen_world_route_rows(cache_path)}
        canonical = by_id.get(str(row["route_ref"]), {})
        row = {**row, "route": canonical.get("route")}
    return _route_geometry(row)


@lru_cache(maxsize=8)
def _frozen_world_route_rows(path: str) -> tuple[dict[str, Any], ...]:
    from .frozen_assets import route_cache_at
    cache = route_cache_at(path)
    return tuple(cache._resolved_entry(item) for item in cache.raw_rows
                 if isinstance(item, dict) and (item.get("snapshot_id") or "static_v1") == "static_v1")


def event_for_occupancy(source: dict[str, Any], event: dict[str, Any]) -> dict[str, Any]:
    """Produce an event row consumable by the existing occupancy checker."""
    result = deepcopy(event)
    result["ref"] = str(event.get("event_id") or "")
    result["world_binding"] = source.get("world_binding") or source.get("city_version")
    result["geometry"] = event_route_geometry(source, event)
    result["active_window"] = event.get("active_window") or {
        "start": event.get("activation_time"),
        "end": event.get("end_time") or event.get("deactivation_time") or event.get("expires_at"),
    }
    return result
