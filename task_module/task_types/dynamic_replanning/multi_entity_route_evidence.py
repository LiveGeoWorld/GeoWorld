"""Recover every frozen witness of Multi-entity's minimum commute value.

Read-only Dynamic adapter for exact route minutes and legacy whole-minute
projections, including ties in the recorded solver input.
"""

from copy import deepcopy
import math

from .route_occupancy import _frozen_world_route_rows, _route_geometry
from world_module.registry import resolve_world_route_cache
from shared.person_route_identity import person_route_ids, route_endpoint_matches


def tied_commute_routes(source, *, participants, venue, frozen_rows=None, requirements=None):
    binding = str(source.get("world_binding") or "")
    parts = binding.split("/")
    if len(parts) != 3 or not parts[2].startswith("v"):
        raise ValueError("multi_route_evidence_world_binding_missing")
    if frozen_rows is None:
        frozen_rows = source.get("_effective_route_rows")
    if frozen_rows is None and requirements is not None:
        frozen_rows = ((source.get('gt') or {}).get('dynamic_route_graph') or {}).get('route_records')
    if frozen_rows is None:
        path = resolve_world_route_cache(parts[0], parts[1], parts[2][1:])
        if not path:
            raise ValueError("multi_route_evidence_frozen_cache_missing")
        frozen_rows = _frozen_world_route_rows(str(path))
    rows = [row for row in frozen_rows if (row.get("snapshot_id") or "static_v1") == "static_v1"]
    by_id = {str(row.get("route_id")): row for row in rows if row.get("route_id")}
    route_data = (source.get("gt") or {}).get("route_data") or {}
    result = []
    chosen = {}
    if requirements is not None:
        from .multi_entity_c1_conditions import joint_check
        proof = joint_check(requirements, [venue], route_data, venue['place_id'])
        row = proof['candidate_results'][0]
        if row['status'] != 'feasible':
            raise ValueError('multi_C1_route_witness_unresolved')
        chosen = {r['participant']: r for r in row['travel_evidence']}
    for person in participants:
        origin_id, destination_id = person.get("home_place_id"), venue.get("place_id")
        if not person.get("character_id") or not origin_id or not destination_id:
            raise ValueError("multi_route_evidence_endpoint_identity_missing")
        # Match the solver's existing lookup, but require the recovered cache
        # rows to prove the actual endpoint identities and projected duration.
        origin = str(person.get("home_place_name", person.get("place_name", person.get("name", ""))))[:15]
        destination = str(venue.get("place_name", venue.get("name", "")))[:15]
        explicit = f"{person.get('name')}→{destination_id}"
        entry = ((explicit, route_data[explicit]) if explicit in route_data else next(((key, value) for key, value in route_data.items()
                      if origin and destination and origin in key and destination in key), None)
                 )
        if entry is None or not isinstance(entry[1], dict):
            raise ValueError("multi_route_evidence_solver_input_missing")
        values = [(mode, value) for mode, value in entry[1].items()
                  if type(value) in (int, float) and math.isfinite(value) and value >= 0]
        if requirements is not None:
            witness = chosen[person['name']]
            values = [(mode, v) for mode, v in values if mode == witness['travel_mode'] and v == witness['travel_min']]
        if not values:
            raise ValueError("multi_route_evidence_duration_missing")
        minimum = min(value for _, value in values)
        for mode, projected_minutes in values:
            if projected_minutes != minimum:
                continue
            matches = [row for row in rows if row.get("origin_place_id") == origin_id
                       and row.get("dest_place_id") == destination_id and row.get("mode") == mode]
            if not matches and origin_id in person_route_ids(person["character_id"]):
                aliases = person_route_ids(person["character_id"])
                home = {"lat": person.get("home_lat"), "lng": person.get("home_lng")}
                matches = [
                    row for row in rows
                    if row.get("origin_place_id") in aliases
                    and row.get("dest_place_id") == destination_id and row.get("mode") == mode
                    and route_endpoint_matches(row, "origin", home, person.get("home_place_name") or person.get("name"))
                ]
            if len(matches) != 1:
                raise ValueError("multi_route_evidence_frozen_route_not_unique")
            row = matches[0]
            route = row.get("route")
            if not isinstance(route, dict) and row.get("route_ref"):
                route = (by_id.get(str(row["route_ref"])) or {}).get("route")
            duration = (route or {}).get("duration_s")
            if type(duration) not in (int, float) or not math.isfinite(duration) or duration <= 0:
                raise ValueError("multi_route_evidence_frozen_duration_invalid")
            if projected_minutes not in (duration / 60, int(duration) // 60):
                raise ValueError("multi_route_evidence_static_projection_mismatch")
            if not row.get("route_id"):
                raise ValueError("multi_route_evidence_route_id_missing")
            result.append({
                "character_id": person["character_id"], "origin_place_id": row["origin_place_id"],
                "dest_place_id": destination_id, "mode": mode,
                "source_ref": f"route:{row['route_id']}", "world_binding": binding,
                "static_route_key": entry[0], "static_duration_min": projected_minutes,
                "duration_seconds": duration,
                "geometry": _route_geometry({**row, "route": deepcopy(route)}),
            })
    return result
