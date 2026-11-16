"""Frozen DAG uses for Dynamic protection; no new route or schedule selection."""

from copy import deepcopy
from datetime import datetime, timedelta
import re

from .route_occupancy import _route_geometry
from task_module.task_types.safety_planning.occupancy import geometry


def verified_resource_uses(source, scenario, *, verify_feasibility=True, inherited_before=None):
    gt = source.get("gt") or {}
    binding = source.get("world_binding")
    if not binding:
        raise ValueError("itinerary_protection_binding_missing")
    anchor = datetime.fromisoformat(source["time_context"]["instruction_time"].replace("Z", "+00:00"))
    if anchor.tzinfo is None:
        raise ValueError("itinerary_protection_date_missing")
    midnight = anchor.replace(hour=0, minute=0, second=0, microsecond=0)
    # Fixed arrivals/lodging are stored outside activity menus by the static
    # builder. Reuse the same frozen endpoint resolver used by route lookup.
    from .route_projection import source_places
    places = source_places(source)
    for pool in (gt.get("itinerary_dynamic_candidate_pools") or {}).values():
        for p in pool.get("candidate_pool") or []:
            places[str(p.get("place_id"))] = p
    for menu in gt.get("menus") or []:
        for kind in ("required_slots", "optional_slots"):
            for slot in menu.get(kind) or []:
                for p in slot.get("candidates") or []:
                    places[str(p.get("place_id"))] = p
    rows = []
    inherited = {(d['day'], n['node_id']): n for d in
        ((gt.get('scenario') or {}).get('construction_dag') or {}).get('days', [])
        for n in d.get('timeline', [])}
    for day in (scenario.get("construction_dag") or {}).get("days") or []:
        day_number = day["day"]
        if type(day_number) is not int or day_number < 1:
            raise ValueError("itinerary_protection_day_invalid")
        def at(clock):
            from task_module.task_types.itinerary.clock_precision import clock_seconds
            explicit = re.fullmatch(r'day([1-9]\d*) (\d{2}:\d{2}(?::\d{2})?)', str(clock))
            clock_day = int(explicit.group(1)) if explicit else day_number
            value = explicit.group(2) if explicit else clock
            return midnight + timedelta(days=clock_day - 1, seconds=clock_seconds(value))
        for node in day.get("timeline") or []:
            if not node.get("place_id") and node.get("block_kind") != "transit":
                continue
            start, end = at(node["start"]), at(node["end"])
            if end <= start or not node.get("node_id"):
                raise ValueError("itinerary_protection_node_invalid")
            ref = f"day{day_number}:{node['node_id']}"
            row = {"use_ref": ref, "slot_id": ref, "world_binding": binding,
                   "decision_phase": "final_p1", "active_window": {
                       "start": start.isoformat(), "end": end.isoformat()}}
            locked = inherited_before is not None and start <= inherited_before and node == inherited.get((day_number, node['node_id']))
            if locked:
                row['locked'] = True
            if node.get("block_kind") == "transit":
                route_cache = gt.get("itinerary_dynamic_route_cache") or []
                if source.get("_route_effect_events"):
                    from .source_route_effects import effective_rows
                    effective, _ = effective_rows(source, source["_route_effect_events"], start)
                    by_id = {r.get("route_id"): r for r in effective}
                    route_cache = [by_id.get(r.get("route_id"), r) for r in route_cache]
                matches = [(index, route) for index, route in enumerate(route_cache)
                    if route.get("origin_place_id") == node.get("from_place_id")
                    and route.get("dest_place_id") == node.get("to_place_id")
                    and str(route.get("mode") or "").upper() == str(node.get("mode") or "").upper()
                    and (route.get("route") or {}).get("available") is not False]
                if len(matches) != 1:
                    import json
                    raise ValueError("itinerary_protection_route_not_uniquely_grounded:" + json.dumps({
                        "use_ref": ref, "origin_place_id": node.get("from_place_id"),
                        "dest_place_id": node.get("to_place_id"), "required_mode": node.get("mode"),
                        "matching_count": len(matches), "available_records": [
                            {"route_id": r.get("route_id"), "mode": r.get("mode"),
                             "available": (r.get("route") or {}).get("available")}
                            for r in route_cache if r.get("origin_place_id") == node.get("from_place_id")
                            and r.get("dest_place_id") == node.get("to_place_id")]}, ensure_ascii=False))
                index, route = matches[0]
                seconds = (route.get("route") or {}).get("duration_s")
                if not isinstance(seconds, (int, float)) or seconds <= 0:
                    raise ValueError("itinerary_protection_route_duration_missing")
                if verify_feasibility and not locked and seconds > (end - start).total_seconds():
                    raise ValueError("itinerary_protection_route_duration_mismatch")
                if not verify_feasibility and seconds > (end - start).total_seconds():
                    row['source_compatibility_diagnostic'] = {
                        'reason': 'inherited_schedule_shorter_than_frozen_route',
                        'actual_seconds': seconds, 'reserved_seconds': (end - start).total_seconds(),
                        'use_ref': ref, 'blocking': False}
                row.update(dependency_kind="route", source_ref=f"gt#/itinerary_dynamic_route_cache/{index}",
                           geometry=_route_geometry(route))
            else:
                p = places.get(str(node["place_id"]))
                if p is None:
                    raise ValueError("itinerary_protection_place_not_grounded")
                location = p.get("location") or {}
                geometry({"type": "Point", "coordinates": [location.get("lng"), location.get("lat")]})
                row.update(dependency_kind="place", source_ref=f"poi:{node['place_id']}", location=deepcopy(location))
            rows.append(row)
    if not rows:
        raise ValueError("itinerary_protection_uses_missing")
    return rows
