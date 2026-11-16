"""Task-local copies from a read-only, version-bound shared route index."""

from copy import deepcopy


def dag_pairs(dag):
    return {(n.get("from_place_id"), n.get("to_place_id"))
            for day in (dag or {}).get("days", [])
            for n in day.get("timeline", [])
            if n.get("block_kind") == "transit"
            and n.get("from_place_id") and n.get("to_place_id")}


def project_rows(rows, pairs):
    # Resolve aliases against the full index BEFORE copying the local subset.
    by_id = {r.get("route_id"): r for r in rows}
    selected = []
    for row in rows:
        if (row.get("origin_place_id"), row.get("dest_place_id")) not in pairs:
            continue
        if (row.get("snapshot_id") or "static_v1") != "static_v1":
            continue
        local = deepcopy(row)
        if not isinstance(local.get("route"), dict) and local.get("route_ref"):
            local["route"] = deepcopy((by_id.get(local["route_ref"]) or {}).get("route") or {})
        selected.append(local)
    return selected


def shared_rows(source, pairs, *, required_modes=None):
    from .route_occupancy import _frozen_world_route_rows
    from world_module.registry import resolve_world_route_cache
    parts = str(source.get("world_binding") or "").split("/")
    if len(parts) != 3 or not parts[2].startswith("v"):
        raise ValueError("dynamic_route_effect_world_binding_missing")
    path = resolve_world_route_cache(parts[0], parts[1], parts[2][1:])
    if not path:
        raise ValueError("dynamic_route_effect_cache_missing")
    from .frozen_assets import route_cache_at
    from .route_authoring import current_authoring
    authoring = current_authoring()
    cache = authoring.cache_at(path) if authoring else route_cache_at(path)
    return lookup_pairs(cache, pairs, source_places(source), authoring=authoring, required_modes=required_modes)


def source_places(source):
    """Recover endpoint coordinates without using POI names as identifiers."""
    places = {}
    def visit(value):
        if isinstance(value, dict):
            if value.get("place_id") and value.get("location"):
                places[str(value["place_id"])] = value
            for child in value.values():
                visit(child)
        elif isinstance(value, list):
            for child in value:
                visit(child)
    visit(source.get("gt") or {})
    for row in (source.get("dynamic_spatial_evidence") or {}).get("places", []):
        if row.get("place_id") and row.get("location"):
            places[str(row["place_id"])] = row
    return places


def lookup_pairs(cache, pairs, places, *, authoring=None, required_modes=None):
    """Preserve exact records, then reuse static coordinate lookup for misses."""
    from task_module.task_types.route_planning.sampler import RouteSampler
    rows = project_rows(list(cache._cache.values()), pairs)
    present = {(r.get("origin_place_id"), r.get("dest_place_id"), r.get("mode")) for r in rows}
    for origin, dest in sorted(pairs):
        a, b = places.get(origin), places.get(dest)
        if not a or not b:
            if authoring is not None:
                from .route_authoring import RouteAcquisitionError
                raise RouteAcquisitionError(f"dynamic_route_endpoint_missing:{origin}->{dest}")
            continue
        if any((p.get("location") or {}).get(k) is None for p in (a, b) for k in ("lat", "lng")):
            if authoring is not None:
                from .route_authoring import RouteAcquisitionError
                raise RouteAcquisitionError(f"dynamic_route_endpoint_coordinates_missing:{origin}->{dest}")
            continue
        modes = list(RouteSampler._modes_for_distance(RouteSampler.distance(a, b)))
        modes.extend(sorted(set((required_modes or {}).get((origin, dest), ())) - set(modes)))
        for mode in modes:
            if authoring is not None:
                row = authoring.lookup(cache, a, b, mode)
                if (origin, dest, mode) not in present:
                    rows.append(row)
                continue
            if (origin, dest, mode) in present:
                continue
            row = cache.get(a, b, mode)
            if row:
                rows.append(deepcopy(row))
    return rows


def task_pairs(source):
    gt = source.get("gt") or {}
    pairs = dag_pairs(gt.get("construction_dag"))
    pairs |= dag_pairs((gt.get("scenario") or {}).get("construction_dag"))
    data = (gt.get("dynamic_source_graph") or {}).get("route_data", gt.get("route_data", {}))
    if source.get("task_type") == "multi_entity":
        for person in gt.get("participants", []):
            for venue in gt.get("candidate_places", gt.get("candidate_restaurants", [])):
                if person.get("home_place_id") and venue.get("place_id"):
                    pairs.add((person["home_place_id"], venue["place_id"]))
    else:
        for key in data:
            separator = "__TO__" if "__TO__" in key else "->"
            parts = key.split(separator)
            if len(parts) == 2:
                pairs.add(tuple(parts))
    return pairs
