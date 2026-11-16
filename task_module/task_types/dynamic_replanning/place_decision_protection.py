"""Region/Safety resource evidence at the ordinary decision checkpoint."""

from copy import deepcopy

from .decision_window import decision_end
from .route_occupancy import _frozen_world_route_rows, _route_geometry
from world_module.registry import resolve_world_route_cache
from task_module.task_types.safety_planning.occupancy import geometry


def verified_resource_uses(source, identity, *, frozen_rows=None, inherited_p0=False, preview=False):
    gt = source.get("gt") or {}
    if 'safety_choice' in gt:
        from .safety_choice_replay import resource_uses
        return resource_uses(source, identity, frozen_rows=frozen_rows, preview=preview)
    kind = source["task_type"]
    binding = source.get("world_binding") or ""
    parts = binding.split("/")
    if len(parts) != 3 or not parts[2].startswith("v"):
        raise ValueError("place_decision_world_binding_missing")
    if frozen_rows is None:
        frozen_rows = source.get("_effective_route_rows")
    if frozen_rows is None:
        frozen_rows = ((source.get("gt") or {}).get("dynamic_source_graph") or {}).get("route_records")
    if frozen_rows is None:
        path = resolve_world_route_cache(parts[0], parts[1], parts[2][1:])
        if not path:
            raise ValueError("place_decision_route_cache_missing")
        frozen_rows = _frozen_world_route_rows(str(path))
    rows = [r for r in frozen_rows if (r.get("snapshot_id") or "static_v1") == "static_v1"]
    by_id = {str(r.get("route_id")): r for r in rows if r.get("route_id")}
    character = gt.get("character") or {}
    graph = gt.get("dynamic_source_graph") or {}
    if kind == "region_aware":
        places = [*(graph.get("main_pois") or []), *(graph.get("distractors") or [])]
        if gt.get('dynamic_region_c1'):
            places += [gt['dynamic_initial_place']]
        selected = identity.get("place_ids") or ([identity['place_id']]
                   if gt.get('dynamic_region_c1') and identity.get('place_id') else [])
        origin = f"character:{character.get('character_id')}"
    elif kind == "safety_planning":
        places = [gt.get("risky_target") or {}, *(gt.get("alternatives") or []), *(gt.get("distractors") or [])]
        selected = [identity.get("place_id")]
        origin = character.get("home_place_id")
    else:
        raise ValueError("unsupported_place_decision_source")
    if not selected or not all(selected) or not origin:
        raise ValueError("place_decision_identity_missing")
    result = []
    anchor = decision_end(source.get("time_context") or {})
    for place_id in selected:
        place = next((p for p in places if p.get("place_id") == place_id), None)
        if place is None:
            raise ValueError("place_decision_poi_not_grounded")
        location = place.get("location") or {}
        geometry({"type": "Point", "coordinates": [location.get("lng"), location.get("lat")]})
        common = {"world_binding": binding, "task_time": anchor, "decision_phase": "final_p1"}
        result.append({**common, "use_ref": f"place:{place_id}", "source_ref": f"poi:{place_id}",
                       "dependency_kind": "place", "location": deepcopy(location)})
        if kind == 'region_aware' and gt.get('dynamic_region_c1'):
            requirement = (gt['dynamic_region_c1']['initial_requirement'] if inherited_p0
                           else gt['dynamic_region_c1']['target_requirement'])
            if not any(c.get('enabled',True) and c['type'] in {'route_duration_range','walking_distance_range'}
                       for c in requirement['ordinary_constraints']):
                continue
        if preview:
            result.extend(preview_route_uses(rows, origin, place_id, common))
            continue
        if kind == "safety_planning":
            from task_module.task_types.safety_planning.solver import _best_route
            witness = _best_route(origin, place_id, gt.get("route_data") or {})
            if not witness:
                raise ValueError("safety_decision_route_witness_missing")
            modes = [witness["mode"]]
        else:
            entries = (graph.get("route_data") or {}).get(f"{origin}->{place_id}") or {}
            adopted = gt.get('region_ordinary_constraints') or []
            if gt.get('dynamic_region_c1'):
                adopted = (gt['dynamic_region_c1']['initial_requirement'] if inherited_p0
                           else gt['dynamic_region_c1']['target_requirement'])['ordinary_constraints']
            constraints = [c for c in adopted
                           if c.get("enabled", True) and c.get("type") in {
                               "route_duration_range", "walking_distance_range", "walking_distance_preference"}]
            modes = list(dict.fromkeys(str(c.get("transportation_mode") or "").upper() for c in constraints))
            if not modes:
                # The existing reachability predicate returns on its first
                # positive witness. Retain that witness, not every mode read.
                modes = [mode for mode, entry in entries.items()
                         if (entry.get("duration_min", 0) if isinstance(entry, dict) else entry) > 0][:1]
            if not modes or not all(modes):
                if inherited_p0 and not constraints and not entries:
                    from task_module.task_types.region_aware.generator import _character_route_endpoint, _stage3_route_modes_for
                    endpoint = _character_route_endpoint(character)
                    point = endpoint.get('location') or {}
                    # This is the static no-route policy, not a new distance
                    # heuristic or a certificate of final P1 reachability.
                    geometry({'type': 'Point', 'coordinates': [point.get('lng'), point.get('lat')]})
                    if not _stage3_route_modes_for(character, place):
                        result[-1]['source_compatibility_diagnostic'] = {
                            'code': 'inherited_region_p0_static_no_route_policy',
                            'place_id': place_id, 'verification_status': 'inherited_not_reproved',
                        }
                        continue
                raise ValueError("region_decision_route_witness_missing")
        for mode in modes:
            matches = [r for r in rows if r.get("origin_place_id") == origin and r.get("dest_place_id") == place_id
                       and str(r.get("mode") or "").upper() == str(mode).upper()]
            if len(matches) != 1:
                raise ValueError("place_decision_route_not_uniquely_grounded")
            row = matches[0]
            route = row.get("route") or (by_id.get(str(row.get("route_ref"))) or {}).get("route") or {}
            seconds = route.get("duration_s")
            if type(seconds) not in (int, float) or seconds <= 0 or route.get("available") is False:
                raise ValueError("place_decision_route_unavailable")
            if kind == "safety_planning" and int(seconds // 60) != witness["minutes"]:
                raise ValueError("safety_decision_route_projection_mismatch")
            if kind == "region_aware":
                entry = entries.get(mode)
                if not isinstance(entry, dict) or entry.get("route_id") != row.get("route_id"):
                    raise ValueError("region_decision_route_projection_mismatch")
                if max(1, seconds // 60) != entry.get("duration_min"):
                    raise ValueError("region_decision_route_projection_mismatch")
            if not row.get("route_id"):
                raise ValueError("place_decision_route_id_missing")
            result.append({**common, "use_ref": f"access:{row['route_id']}",
                           "source_ref": f"route:{row['route_id']}", "dependency_kind": "route",
                           "geometry": _route_geometry({**row, "route": route})})
    return result


def preview_route_uses(rows, origin, place_id, common):
    """One factual access footprint, not a certificate under inherited C.

    Final replay independently binds routes under effective constraints. Missing
    or unavailable preview routes cannot establish final reachability.
    """
    candidates = [r for r in rows if r.get('origin_place_id') == origin
                  and r.get('dest_place_id') == place_id
                  and (r.get('snapshot_id') or 'static_v1') == 'static_v1']
    for row in candidates:
        route = row.get('route') or {}
        seconds = route.get('duration_s')
        if route.get('available') is False or type(seconds) not in (int, float) or seconds <= 0:
            continue
        matches = [r for r in candidates if r.get('mode') == row.get('mode')]
        if len(matches) != 1 or not row.get('route_id'):
            raise ValueError('place_decision_route_not_uniquely_grounded')
        return [{**common, 'use_ref': f"access:{row['route_id']}",
                 'source_ref': f"route:{row['route_id']}", 'dependency_kind': 'route',
                 'geometry': _route_geometry(row)}]
    return []
