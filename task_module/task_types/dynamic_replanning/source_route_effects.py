"""Dynamic route-state projection; never edit the shared frozen route cache."""

from copy import deepcopy


def is_route_event(event):
    return (event.get("scope") or {}).get("type") == "route_operation" or event.get("state_field") in {
        "traffic.delay_minutes", "transit.operation_status"}


def frozen_routes(source):
    from .route_occupancy import route_rows, _frozen_world_route_rows
    from world_module.registry import resolve_world_route_cache
    rows = list(route_rows(source).values())
    gt = source.get("gt") or {}
    graph = gt.get("dynamic_source_graph") or {}
    dynamic_graph = gt.get('dynamic_route_graph') or {}
    has_projection = bool(rows) or isinstance(dynamic_graph.get('route_records'), list)
    if "route_records" in graph:
        rows = graph["route_records"]
        has_projection = True
    elif not rows and "itinerary_dynamic_route_cache" in gt:
        rows = gt["itinerary_dynamic_route_cache"]
        has_projection = True
    if not has_projection:
        parts = str(source.get("world_binding") or "").split("/")
        if len(parts) != 3 or not parts[2].startswith("v"):
            raise ValueError("dynamic_route_effect_world_binding_missing")
        path = resolve_world_route_cache(parts[0], parts[1], parts[2][1:])
        if not path:
            raise ValueError("dynamic_route_effect_cache_missing")
        from .route_projection import project_rows, task_pairs
        rows = project_rows(_frozen_world_route_rows(str(path)), task_pairs(source))
    rows = deepcopy([r for r in rows if (r.get("snapshot_id") or "static_v1") == "static_v1"])
    by_id = {r.get("route_id"): r for r in rows}
    for row in rows:
        if not isinstance(row.get("route"), dict) and row.get("route_ref"):
            canonical = by_id.get(row["route_ref"]) or {}
            if not isinstance(canonical.get("route"), dict):
                parts = str(source.get("world_binding") or "").split("/")
                if len(parts) != 3 or not parts[2].startswith("v"):
                    raise ValueError("dynamic_route_effect_world_binding_missing")
                path = resolve_world_route_cache(parts[0], parts[1], parts[2][1:])
                if not path:
                    raise ValueError("dynamic_route_effect_cache_missing")
                from .frozen_assets import route_cache_at
                canonical = route_cache_at(path)._resolved_entry(row)
            row["route"] = deepcopy(canonical.get("route") or {})
    return rows


def effective_rows(source, events, at_time=None):
    from .transition_builder import _replay_route_events
    rows = frozen_routes(source)
    overlay = _replay_route_events({"all_routes_in_task": rows},
        [e for e in events if is_route_event(e)], at_time=at_time)
    for row in rows:
        route = row.setdefault("route", {})
        if any(all(str(row.get(k)) == str(scope[k]) for k in scope)
               for scope in overlay["unavailable_leg_modes"]):
            route["available"] = False
        delay = overlay["delay_seconds_by_route"].get(str(row.get("route_id")), 0)
        if delay:
            if type(route.get("duration_s")) not in (int, float):
                raise ValueError("dynamic_route_effect_duration_missing")
            route["duration_s"] += delay
    return rows, overlay


def project_source(source, events, at_time=None):
    """Project only existing solver entries, with their original rounding rules."""
    result = deepcopy(source)
    native_safety = (result.get('task_type') == 'safety_planning'
                     and 'safety_choice' in result.get('gt', {})
                     and 'dynamic_route_graph' in result.get('gt', {}))
    if not any(is_route_event(e) for e in events) and not native_safety:
        return result
    rows, overlay = effective_rows(source, events, at_time)
    gt = result["gt"]
    kind = result["task_type"]
    if kind == 'safety_planning' and 'safety_choice' in gt:
        gt['safety_choice']['route_cache'] = {'cache': deepcopy(rows)}
        result['_effective_route_rows'] = rows
        result['_route_effect_events'] = deepcopy(events)
        result['_route_effect_overlay'] = overlay
        return result
    data = (gt.get("dynamic_source_graph") or {}).get("route_data", {}) if kind == "region_aware" else gt.get("route_data", {})
    original = source["gt"]
    for row in rows:
        origin, destination, mode = (row.get(k) for k in ("origin_place_id", "dest_place_id", "mode"))
        key = None
        if kind == "region_aware":
            key = f"{origin}->{destination}"
        elif kind == "safety_planning":
            key = f"{origin}__TO__{destination}"
        elif kind == "multi_entity":
            person = next((p for p in original.get("participants", []) if p.get("home_place_id") == origin), None)
            venue = next((p for p in original.get("candidate_places", original.get("candidate_restaurants", []))
                          if p.get("place_id") == destination), None)
            if person and venue:
                explicit_key = f"{person.get('name')}→{destination}"
                a = str(person.get("home_place_name", person.get("place_name", person.get("name", ""))))[:15]
                b = str(venue.get("place_name", venue.get("name", "")))[:15]
                key = explicit_key if explicit_key in data else next((k for k in data if a and b and a in k and b in k), None)
        entry = data.get(key)
        if not isinstance(entry, dict) or mode not in entry:
            continue
        route = row.get("route") or {}
        if route.get("available") is False:
            del entry[mode]  # Keep the edge: an empty graph means unconstrained in Region.
        elif str(row.get("route_id")) in overlay["delay_seconds_by_route"]:
            minutes = route["duration_s"] / 60 if kind == "multi_entity" else int(route["duration_s"] // 60)
            if isinstance(entry[mode], dict):
                entry[mode]["duration_min"] = max(1, minutes)
            else:
                entry[mode] = minutes
    result["_effective_route_rows"] = rows
    result["_route_effect_events"] = deepcopy(events)
    result["_route_effect_overlay"] = overlay
    return result


def verify_itinerary_routes(source, scenario, events):
    """Evaluate each fixed DAG transit at its own use time, not trip end."""
    from datetime import datetime, timedelta
    from .event_feedback import solver_failure
    if not any(is_route_event(e) for e in events) and not (source.get('gt') or {}).get('itinerary_dynamic_candidate_pools'):
        return {"valid": True}
    midnight = datetime.fromisoformat(source["time_context"]["instruction_time"].replace("Z", "+00:00")).replace(
        hour=0, minute=0, second=0, microsecond=0)
    uses = []
    occurrences = [datetime.fromisoformat(e['activation_time'].replace('Z', '+00:00')) for e in events]
    inherited = {(d['day'], n['node_id']): n for d in
        (((source.get('gt') or {}).get('scenario') or {}).get('construction_dag') or {}).get('days', [])
        for n in d.get('timeline', [])}
    for day in (scenario.get("construction_dag") or {}).get("days") or []:
        for node in day.get("timeline") or []:
            if node.get("block_kind") != "transit" or node.get("from_place_id") == node.get("to_place_id"):
                continue
            from task_module.task_types.itinerary.clock_precision import clock_seconds
            at = midnight + timedelta(days=day["day"] - 1, seconds=clock_seconds(node["start"]))
            capacity = clock_seconds(node["end"]) - clock_seconds(node["start"])
            if occurrences and at <= min(occurrences) and node == inherited.get((day['day'], node['node_id'])):
                uses.append({'node_id': node['node_id'], 'use_time': at.isoformat(),
                             'capacity_seconds': capacity, 'inherited_executed_use': True})
                continue
            rows, overlay = effective_rows(source, events, at)
            matches = [r for r in rows if r.get("origin_place_id") == node.get("from_place_id")
                       and r.get("dest_place_id") == node.get("to_place_id")
                       and str(r.get("mode", "")).upper() == str(node.get("mode", "")).upper()]
            usable = [r for r in matches if (r.get("route") or {}).get("available") is not False
                      and 0 < (r.get("route") or {}).get("duration_s", 0) <= capacity]
            if not usable:
                return solver_failure("itinerary_effective_route_does_not_fit_fixed_node",
                    expected={"node_id": node.get("node_id"), "available": True, "capacity_seconds": capacity},
                    actual=[{"route_id": r.get("route_id"), "available": r.get("route", {}).get("available"),
                             "duration_seconds": r.get("route", {}).get("duration_s")} for r in matches],
                    effective_inputs={"use_time": at.isoformat(), "route_overlay": overlay})
            uses.append({"node_id": node.get("node_id"), "use_time": at.isoformat(),
                "capacity_seconds": capacity, "route_overlay": overlay,
                "routes": [{"route_id": r.get("route_id"), "duration_seconds": r["route"]["duration_s"]}
                           for r in usable]})
    return {"valid": True, "route_uses": uses}


def itinerary_slot_route_cause(source, day_number, nodes, slot_index, events):
    """Prove an adjacent frozen transit became unusable within its DAG window.

    Do not use an unrelated route, an expired effect or an already infeasible
    baseline as evidence for replacing a POI. Return actual replay evidence.
    """
    from datetime import datetime, timedelta
    from shared.event_time import event_active_at
    route_events = [e for e in events if is_route_event(e)]
    if not route_events:
        return None
    midnight = datetime.fromisoformat(source["time_context"]["instruction_time"].replace("Z", "+00:00")).replace(
        hour=0, minute=0, second=0, microsecond=0)
    def at(clock):
        from task_module.task_types.itinerary.clock_precision import clock_seconds
        return midnight + timedelta(days=day_number - 1, seconds=clock_seconds(clock))
    slot = nodes[slot_index]
    for index in (slot_index - 1, slot_index + 1):
        if not 0 <= index < len(nodes):
            continue
        node = nodes[index]
        if node.get("block_kind") != "transit":
            continue
        endpoint = "to_place_id" if index < slot_index else "from_place_id"
        if node.get(endpoint) != slot.get("place_id"):
            continue
        use = at(node["start"])
        capacity = (at(node["end"]) - use).total_seconds()
        def values(rows):
            return [{"route_id": r.get("route_id"), "available": r.get("route", {}).get("available"),
                     "duration_seconds": r.get("route", {}).get("duration_s", 0)} for r in rows
                    if r.get("origin_place_id") == node.get("from_place_id")
                    and r.get("dest_place_id") == node.get("to_place_id")
                    and str(r.get("mode", "")).upper() == str(node.get("mode", "")).upper()]
        def fits(rows):
            return any(r["available"] is not False and 0 < r["duration_seconds"] <= capacity for r in rows)
        baseline = values(frozen_routes(source))
        if not fits(baseline):
            continue
        active = [e for e in route_events if event_active_at(e, use)]
        previous, contributors = baseline, []
        for count, event in enumerate(active, 1):
            rows, _ = effective_rows(source, active[:count], use)
            current = values(rows)
            if current != previous:
                contributors.append(event)
            previous = current
        if fits(previous) or not contributors:
            continue
        occurred = max(datetime.fromisoformat(e["activation_time"].replace("Z", "+00:00")) for e in contributors)
        if occurred >= min(use, at(slot["start"])):
            continue  # No retroactive change of the transit or POI use.
        return {"activation_time": occurred.isoformat(), "slot_id": slot.get("node_id"),
            "transit_node_id": node.get("node_id"), "event_refs": [e.get("event_id") for e in contributors],
            "use_time": use.isoformat(), "capacity_seconds": capacity,
            "before": baseline, "after": previous}
    return None
