"""Script-owned Multi-entity resource uses for Dynamic protection declarations."""

from copy import deepcopy

from task_module.task_types.multi_entity.solver import solve_coordination
from .multi_entity_route_evidence import tied_commute_routes


def verified_resource_uses(source, *, place_id, participants, scenario, verify_feasibility=True):
    gt = source.get("gt") or {}
    venues = gt.get("candidate_places") or gt.get("candidate_restaurants") or []
    venue = next((row for row in venues if row.get("place_id") == place_id), None)
    initial = gt.get('dynamic_initial_place') or {}
    if venue is None and initial.get('place_id') == place_id:
        venue = initial
    if venue is None:
        raise ValueError("multi_protection_place_not_in_frozen_source")
    if verify_feasibility:
        solved = solve_coordination(participants, venues, gt.get("route_data") or {}, scenario,
                                    target_place_id=place_id)
        plans = solved.get("acceptable_plans") or []
        if not solved.get("expected_feasible") or len(plans) != 1:
            raise ValueError("multi_protection_schedule_not_proved")
    from .decision_window import decision_end
    anchor = decision_end(source.get("time_context") or {})
    binding = source.get("world_binding")
    result = [{"use_ref": f"meeting:{place_id}", "source_ref": f"poi:{place_id}",
               "dependency_kind": "place", "world_binding": binding,
               "decision_phase": "final_p1", "location": deepcopy(venue.get("location")),
               "task_time": anchor}]
    for route in tied_commute_routes(source, participants=participants, venue=venue,
                                    requirements=scenario.get('dynamic_public_requirements')):
        # The commute proves C, but does not extend the decision window.
        result.append({"use_ref": f"commute:{route['character_id']}:{route['source_ref']}",
                       "source_ref": route["source_ref"], "dependency_kind": "route",
                       "world_binding": binding, "decision_phase": "final_p1",
                       "geometry": deepcopy(route["geometry"]),
                       "task_time": anchor})
    return result


def public_declaration_requirements(uses):
    """Author-private refs/clocks, never an Agent-provided geometry authority."""
    return [{key: deepcopy(value) for key, value in row.items()
             if key in {"use_ref", "source_ref", "dependency_kind", "active_window", "task_time", "slot_id"}}
            for row in uses]
