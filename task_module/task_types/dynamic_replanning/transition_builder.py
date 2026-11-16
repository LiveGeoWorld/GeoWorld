"""Construct one verified Dynamic state transition before writing an event.

The builder deliberately does not read the obsolete static plan catalog.  A
supported adapter receives the same private solver inputs used by its source
task, derives a legal mutable-state update, and proves the later solution on a
cloned state before returning an event.
"""

from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta
from itertools import product
import random
from typing import Any

from task_module.task_types.multi_entity.solver import solve_coordination
from task_module.task_types.safety_planning.solver import solve_safety_plan
from task_module.task_types.itinerary.solver import solve_itinerary
from task_module.task_types.region_aware.solver import solve_region_plan
from task_module.task_types.dynamic_replanning.p1_direction import (
    available_dimensions, filter_candidates, sample_complexity, validate_direction,
)
from task_module.task_types.dynamic_replanning.itinerary_p1 import (
    choose_slot_p1, slot_candidate_input,
)
from task_module.task_types.dynamic_replanning.public_evidence import public_event_message


def build_transition(
    source: dict[str, Any], *, scenario_family_id: str,
    rng: random.Random | None = None, direction_agent: Any | None = None,
) -> dict[str, Any]:
    """Return a P0-to-P1 transition or a source-selection reason.

    Adapters are intentionally explicit.  A source type without a genuine
    post-event solver must not silently reuse static alternatives or be
    formalized through a generic heuristic.
    """
    task_type = str(source.get("task_type") or "")
    selector = rng or random.Random(0)
    if task_type == "multi_entity":
        result = _multi_entity_transition(
            source, scenario_family_id, selector, direction_agent,
        )
    if task_type == "safety_planning":
        result = _safety_transition(source, scenario_family_id, selector, direction_agent)
    if task_type == "route_planning":
        result = _route_transition(source, scenario_family_id, selector)
    if task_type == "itinerary":
        result = _itinerary_transition(source, scenario_family_id, selector, direction_agent)
    if task_type == "region_aware":
        result = _region_transition(source, scenario_family_id, selector, direction_agent)
    if task_type not in {"multi_entity", "safety_planning", "route_planning", "itinerary", "region_aware"}:
        return {"valid": False, "reason": f"missing_dynamic_solver_adapter:{task_type or 'unknown'}"}
    return _finalize_fixed_target_transition(result)


def select_fixed_target(
    source: dict[str, Any], *, rng: random.Random | None = None,
    direction_agent: Any | None = None, require_updated_pipeline: bool = False,
) -> dict[str, Any]:
    if require_updated_pipeline and source.get('task_type')=='region_aware' and not source.get('_p1_city_context'):
        return {'valid':False,'reason':'updated_region_native_C0_context_required',
                'failure_stage':'source_contract','next_action':'next_source'}
    if require_updated_pipeline or 'dynamic_pipeline_contract' in source:
        from .generation_contract import source_contract, blocked_selection
        assessment = source_contract(source)
        if assessment['status'] == 'blocked':
            return blocked_selection(assessment)
    result = _select_fixed_target(source, rng=rng, direction_agent=direction_agent)
    if require_updated_pipeline or 'dynamic_pipeline_contract' in source:
        from .generation_contract import target_contract
        result = target_contract(source, result)
    if result.get('valid'):
        result['baseline_solution']['solver'] = 'inherited_static_gt'
        result['baseline_solution']['verification_status'] = 'inherited_not_reproved'
    return result


def _select_fixed_target(
    source: dict[str, Any], *, rng: random.Random | None = None,
    direction_agent: Any | None = None,
) -> dict[str, Any]:
    """Select P1 without constructing or screening a source-specific event."""
    task_type = str(source.get("task_type") or "")
    selector = rng or random.Random(0)
    if task_type == "multi_entity":
        if source.get('_p1_city_context'):
            from .multi_entity_c1 import construct_target_c1
            return construct_target_c1(source, selector, direction_agent)
        return _multi_entity_transition(source, "", selector, direction_agent, target_only=True)
    if task_type == "safety_planning":
        if source.get('_p1_city_context') and 'safety_choice' in source.get('gt', {}):
            from .safety_c1 import construct_safety_c1
            return construct_safety_c1(source, selector, direction_agent)
        return _safety_transition(source, "", selector, direction_agent, target_only=True)
    if task_type == "route_planning":
        return _route_transition(source, "", selector, target_only=True)
    if task_type == "itinerary":
        return _itinerary_transition(source, "", selector, direction_agent, target_only=True)
    if task_type == "region_aware":
        if source.get('_p1_city_context'):
            from .region_c1 import construct_region_c1
            return construct_region_c1(source, selector, direction_agent)
        return _region_transition(source, "", selector, direction_agent, target_only=True)
    return {"valid": False, "reason": f"missing_dynamic_solver_adapter:{task_type or 'unknown'}"}


def _target_complexity(source, rng):
    session = source.get("_construction_retry")
    if session is None:
        return sample_complexity(rng)
    if "complexity" not in session:
        session["complexity"] = sample_complexity(rng)
    return session["complexity"]


def _remaining_targets(source, candidates, identity):
    from .construction_retry import identity_key
    excluded = (source.get("_construction_retry") or {}).get("excluded", set())
    return [candidate for candidate in candidates if identity_key(identity(candidate)) not in excluded]


def _finalize_fixed_target_transition(result: dict[str, Any]) -> dict[str, Any]:
    """Apply the shared fixed-P1 proof gate to a type-specific transition.

    Each adapter must select P1 before deriving its mutable-state delta.  This
    gate records that selection, checks the forward solver returned exactly the
    same construction witness, and materializes the P0/P1 dependency diff used
    by the private proof.  A mismatch rejects the sample; it never selects a
    replacement P1.
    """
    if not result.get("valid"):
        return result
    from .source_route_effects import is_route_event, project_source
    cross_route = result.pop("cross_source_route_replay", None)
    if cross_route:
        try:
            replayed_source = project_source(cross_route["source"], result["events"], result.get("effect_use_time"))
        except ValueError as exc:
            return {"valid": False, "reason": str(exc)}
        if replayed_source["gt"] != cross_route["effective_gt"]:
            return {"valid": False, "reason": "cross_source_route_replay_disagrees_with_solver_input"}
    for event in result.get("events") or []:
        if not isinstance(event, dict):
            return {"valid": False, "reason": "invalid_dynamic_event"}
        message = public_event_message(event)
        if not message:
            return {"valid": False, "reason": "missing_public_event_message"}
        event["public_message"] = message
    if result.get("base_task_type") == "route_planning":
        source_route = result.get("route_replay_source")
        if not isinstance(source_route, dict):
            return {"valid": False, "reason": "missing_route_replay_source"}
        try:
            replay = _replay_route_events(source_route, result["events"], at_time=result.get("effect_use_time"))
        except ValueError as exc:
            return {"valid": False, "reason": str(exc)}
        if replay != result.get("post_event_solver_input"):
            return {"valid": False, "reason": "route_event_replay_disagrees_with_solver_input"}
        solved_replay = _solve_route_boolean(source_route, **replay)
        if solved_replay != result.get("post_event_solution"):
            return {"valid": False, "reason": "route_event_replay_disagrees_with_gt"}
        result.pop("route_replay_source", None)
    if result.get("base_task_type") == "multi_entity" and "multi_entity_replay_source" in result:
        frozen = result.pop("multi_entity_replay_source")
        from shared.event_time import event_active_at
        active = [event for event in result["events"] if not is_route_event(event) and (not event.get("end_time")
                  or event_active_at(event, result.get("effect_use_time")))]
        venues = frozen.get("candidate_places") or frozen.get("candidate_restaurants") or []
        selected_id = result["target_selection"]["selected_p1_identity"]["place_id"]
        replay = _verify_multi_entity_dynamic_effects(frozen.get("participants") or [], venues,
            frozen.get("route_data") or {}, frozen.get("scenario") or {}, active,
            p0_place_id=result["baseline_solution"]["place_id"], p1_place_id=selected_id)
        if not replay["valid"]:
            return replay
        declared = result.get("post_event_solver_input") or {}
        if any(replay[key] != declared.get(key) for key in ("participants", "scenario")):
            return {"valid": False, "reason": "multi_entity_event_replay_disagrees_with_solver_input"}
        solved = solve_coordination(replay["participants"], venues, frozen.get("route_data") or {},
                                    replay["scenario"], target_place_id=selected_id)
        if _solution_ref(solved, selected_id) != result.get("post_event_solution"):
            return {"valid": False, "reason": "multi_entity_event_replay_disagrees_with_gt"}
    native_region = 'region_c1_replay_source' in result
    if native_region:
        from .region_event_replay import replay
        source = result.pop('region_c1_replay_source')
        try:
            checked = replay(source, result['events'], result.get('effect_use_time'))
        except (KeyError,TypeError,ValueError) as exc:
            return {'valid':False,'reason':f'native_region_replay_invalid:{exc}'}
        if (checked != result.get('post_event_solver_input') or not checked['requirement_matches_C1']
                or checked['accepted_place_ids'] != result['target_selection']['selected_p1_identity']['place_ids']):
            return {'valid':False,'reason':'native_region_replay_disagrees_with_gt'}
    if result.get("base_task_type") in {"region_aware", "itinerary"} and not native_region:
        region_person_replay = (result.get("base_task_type") == "region_aware"
                                and "region_person_replay_source" in result)
        replay_events = result["events"]
        if result.get("base_task_type") == "region_aware" and result.get("effect_use_time"):
            from shared.event_time import event_active_at
            replay_events = [event for event in replay_events if
                             not event.get("end_time") or event_active_at(event, result["effect_use_time"])]
        if result.get("base_task_type") == "itinerary" and "itinerary_replay_source" in result:
            source = result.pop("itinerary_replay_source")
            checked = _verify_itinerary_dag_dynamic_effects(
                source, source["gt"]["scenario"],
                result["post_event_solver_input"]["scenario"], replay_events)
            if not checked["valid"]:
                return checked
            replay_events = [event for event in replay_events
                             if event.get("state_field") not in {"participant.dietary", "user.constraint_update"}]
        if region_person_replay:
            from .person_effects import apply_person_event
            people = [deepcopy(result["region_person_replay_source"])]
            try:
                for event in replay_events:
                    if event.get("state_field") == "participant.dietary":
                        people = apply_person_event(people, event)
            except ValueError as exc:
                return {"valid": False, "reason": str(exc)}
            if people[0] != (result.get("post_event_solver_input") or {}).get("character"):
                return {"valid": False, "reason": "person_event_replay_disagrees_with_solver_input"}
            replay_events = [event for event in replay_events if event.get("state_field") != "participant.dietary"]
            result.pop("region_person_replay_source")
        region_constraints = result.pop("region_constraint_replay_source", None)
        if region_constraints is not None:
            from .constraint_effects import apply_constraint_event
            try:
                for event in replay_events:
                    if event.get("state_field") == "user.constraint_update":
                        region_constraints = apply_constraint_event(region_constraints, event)
            except ValueError as exc:
                return {"valid": False, "reason": str(exc)}
            if (region_constraints.get("region_ordinary_constraints") or []) != result["post_event_solver_input"].get("effective_constraints"):
                return {"valid": False, "reason": "region_constraint_replay_disagrees_with_solver_input"}
            if 'effective_region_requirement' in result['post_event_solver_input']:
                from .region_author_input import requirement
                if requirement(region_constraints) != result['post_event_solver_input']['effective_region_requirement']:
                    return {'valid': False, 'reason': 'region_activity_replay_disagrees_with_solver_input'}
            replay_events = [e for e in replay_events if e.get("state_field") != "user.constraint_update"]
        try:
            unavailable = _replay_service_unavailability([e for e in replay_events if not is_route_event(e)])
        except ValueError as exc:
            return {"valid": False, "reason": str(exc)}
        solver_input = result.get("post_event_solver_input") or {}
        if unavailable != solver_input.get("unavailable_place_ids"):
            return {"valid": False, "reason": "service_event_replay_disagrees_with_solver_input"}
        expected_keys = {"unavailable_place_ids", "character"} if region_person_replay else {"unavailable_place_ids"}
        if region_constraints is not None:
            expected_keys.add("effective_constraints")
            if 'effective_region_requirement' in solver_input:
                expected_keys.add('effective_region_requirement')
        if result.get("base_task_type") == "region_aware" and set(solver_input) != expected_keys:
            return {"valid": False, "reason": "service_event_replay_disagrees_with_solver_input"}
        scenario = solver_input.get("scenario") or {}
        if (result.get("base_task_type") == "itinerary" and not scenario.get("construction_dag")
                and unavailable != scenario.get("unavailable_place_ids")):
            return {"valid": False, "reason": "service_event_replay_disagrees_with_solver_input"}
    if result.get("base_task_type") == "safety_planning" and "safety_replay_source" in result:
        from .safety_risk_replay import effective_safety_state
        from shared.event_time import event_active_at
        frozen = result["safety_replay_source"]
        try:
            active = [event for event in result["events"] if not is_route_event(event) and (not event.get("end_time")
                      or event_active_at(event, result.get("effect_use_time")))]
            evidence, unavailable = effective_safety_state(frozen, active)
            replay = {"risk_evidence": evidence, "risk_status": "active" if evidence else "clear",
                      "unavailable_place_ids": unavailable}
            if replay != result.get("post_event_solver_input"):
                return {"valid": False, "reason": "safety_event_replay_disagrees_with_solver_input"}
            risky_target = frozen.get("risky_target") or {}
            solved = solve_safety_plan(
                frozen.get("character") or {}, risky_target, evidence,
                [p for p in frozen.get("alternatives") or [] if p.get("place_id") not in unavailable],
                frozen.get("distractors") or [], frozen.get("route_data") or {},
                (frozen.get("safety_risk_case") or {}) if evidence else {})
            expected = _safety_solution_ref(solved, _safety_selected_place_id(solved, risky_target))
            if expected != result.get("post_event_solution"):
                return {"valid": False, "reason": "safety_event_replay_disagrees_with_gt"}
        except (KeyError, TypeError, ValueError) as exc:
            return {"valid": False, "reason": f"safety_event_replay_invalid:{exc}"}
        result.pop("safety_replay_source")
    native = result.pop('native_safety_replay_source', None)
    if native is not None:
        from .safety_choice_replay import replay
        try:
            checked = replay(native, result['events'], at_time=result['effect_use_time'])
        except (ValueError, KeyError, TypeError) as exc:
            return {'valid': False, 'reason': f'native_safety_replay_invalid:{exc}'}
        if (checked != result.get('post_event_solver_input') or
                checked['accepted_place_ids'] != [result.get('post_event_solution', {}).get('place_id')]):
            return {'valid': False, 'reason': 'native_safety_replay_disagrees_with_gt'}
    selection = result.get("target_selection")
    if not isinstance(selection, dict) or selection.get("fixed_before_delta") is not True:
        return {"valid": False, "reason": "p1_was_not_fixed_before_constraint_delta"}
    selected_identity = selection.get("selected_p1_identity")
    if not isinstance(selected_identity, dict) or not selected_identity:
        return {"valid": False, "reason": "missing_fixed_p1_identity"}
    baseline_identity = _solution_identity(
        str(result.get("base_task_type") or ""), result.get("baseline_solution") or {},
    )
    solved_identity = _solution_identity(
        str(result.get("base_task_type") or ""), result.get("post_event_solution") or {},
    )
    if not baseline_identity or not solved_identity:
        return {"valid": False, "reason": "missing_solver_solution_identity"}
    route_boolean = str(result.get("base_task_type") or "") == "route_planning"
    if baseline_identity == selected_identity and not route_boolean:
        return {"valid": False, "reason": "fixed_p1_is_not_distinct_from_p0"}
    if solved_identity != selected_identity:
        return {"valid": False, "reason": "forward_solver_did_not_return_fixed_p1", "issues": [{
            "level": "chain", "code": "forward_solver_did_not_return_fixed_p1",
            "expected": deepcopy(selected_identity), "actual": deepcopy(result.get("post_event_solution")),
            "effective_inputs": deepcopy(result.get("post_event_solver_input")),
            "not_run": ["history_commit"]}]}

    impacts = result.get("event_impacts") or [result.get("impact")]
    deltas = [
        deepcopy(impact.get("constraint_delta"))
        for impact in impacts
        if isinstance(impact, dict) and isinstance(impact.get("constraint_delta"), dict)
    ]
    if len(deltas) != len(result.get("events") or []):
        return {"valid": False, "reason": "incomplete_p0_p1_constraint_delta"}
    states = result.get("constraint_states") or {}
    if not isinstance(states.get("initial"), dict) or not isinstance(states.get("post_event"), dict):
        return {"valid": False, "reason": "missing_effective_constraint_states"}

    result["dependency_difference"] = {
        "p0_identity": deepcopy(baseline_identity),
        "p1_identity": deepcopy(selected_identity),
        "p0_dependencies": deepcopy(states["initial"]),
        "p1_dependencies": deepcopy(states["post_event"]),
        "changed_owned_fields": deepcopy(deltas),
    }
    result["constraint_transition"] = {
        "c0": deepcopy(states["initial"]),
        "deltas": deepcopy(deltas),
        "c1": deepcopy(states["post_event"]),
        "unmentioned_constraints_preserved": True,
    }
    result["forward_verification"] = {
        "fixed_p1_identity": deepcopy(selected_identity),
        "solver_result_identity": deepcopy(solved_identity),
        "matches_fixed_p1": True,
        "distinct_from_p0": baseline_identity != selected_identity,
    }
    return result


def _solution_identity(base_task_type: str, solution: dict[str, Any]) -> dict[str, Any]:
    if base_task_type == "multi_entity":
        value = str(solution.get("place_id") or "")
        return {"place_id": value} if value else {}
    if base_task_type == "route_planning":
        feasible = solution.get("expected_feasible")
        return {"expected_feasible": feasible} if type(feasible) is bool else {}
    if base_task_type in {"itinerary", "region_aware"}:
        values = [str(value) for value in solution.get("place_ids", []) or [] if str(value)]
        return {"place_ids": values} if values else {}
    if base_task_type == "safety_planning":
        value = str(solution.get("place_id") or "")
        return {"place_id": value} if value else {}
    return {}


def _verify_multi_entity_dynamic_effects(
    participants: list[dict[str, Any]], venues: list[dict[str, Any]],
    route_data: dict[str, Any], scenario: dict[str, Any],
    events: list[dict[str, Any]], *, p0_place_id: str, p1_place_id: str,
) -> dict[str, Any]:
    """Replay current owned effects without changing the static source solver."""
    current_people = deepcopy(participants)
    current_scenario = deepcopy(scenario)
    unavailable = list(current_scenario.get("unavailable_place_ids") or [])
    for event in events:
        field = event.get("state_field")
        patch = event.get("state_patch") or {}
        scope = event.get("scope") or {}
        if field == "user.constraint_update":
            from .constraint_effects import apply_constraint_event
            current_scenario = apply_constraint_event({"scenario": current_scenario}, event)["scenario"]
        elif "effects" in event:
            for place_id in _replay_service_unavailability([event]):
                if place_id not in unavailable:
                    unavailable.append(place_id)
        elif field == "participant.dietary" and event.get("app") == "MessagingApp":
            from .person_effects import apply_person_event
            try:
                current_people = apply_person_event(current_people, event)
            except ValueError:
                return {"valid": False, "reason": "invalid_multi_entity_participant_effect"}
        elif field == "service.open_status" and event.get("app") == "LocalServiceApp":
            from .service_opening import is_opening, validate_opening
            if is_opening(event):
                validate_opening(event)
                continue
            if (scope.get("type") != "service" or not scope.get("id")
                    or patch.get("open_status") != "closed"
                    or patch.get("availability") != "unavailable"):
                return {"valid": False, "reason": "invalid_multi_entity_service_effect"}
            place_id = str(scope["id"])
            if place_id not in unavailable:
                unavailable.append(place_id)
        else:
            return {"valid": False, "reason": f"unsupported_multi_entity_event_effect:{field}"}
    current_scenario["unavailable_place_ids"] = unavailable
    if 'dynamic_public_requirements' in current_scenario:
        from .multi_entity_c1_conditions import joint_check
        requirements = current_scenario['dynamic_public_requirements']
        if requirements != current_scenario.get('dynamic_c1_target_requirements'):
            return {'valid': False, 'reason': 'multi_event_requirements_differ_from_computed_C1'}
        proof = joint_check(requirements, venues, route_data, p1_place_id, unavailable_ids=unavailable)
        if not proof['valid']:
            return {'valid': False, 'reason': 'multi_dynamic_final_C1_not_unique', 'issues': [proof]}
        return {'valid': True, 'participants': current_people, 'scenario': current_scenario}
    # The fixed P1 must satisfy effective C; P0 need not become infeasible.
    # P0 is inherited from the static artifact, not re-proved here.
    if p1_place_id in unavailable:
        return {"valid": False, "reason": "multi_entity_p1_unavailable_after_events"}
    p1 = next((place for place in venues if str(place.get("place_id") or "") == p1_place_id), None)
    if p1 is None:
        return {"valid": False, "reason": "multi_entity_p1_not_in_frozen_candidates"}
    hard_constraint_error = _multi_entity_place_constraint_error(current_people, p1)
    if hard_constraint_error:
        return {"valid": False, "reason": hard_constraint_error, "issues": [{
            "level": "chain", "code": hard_constraint_error, "fixed_p1": p1_place_id,
            "actual": {"participants": deepcopy(current_people), "venue": deepcopy(p1)},
            "not_run": ["schedule_solver", "history_commit"]}]}
    solved = solve_coordination(
        current_people, venues, route_data, current_scenario, target_place_id=p1_place_id,
    )
    if not solved.get("expected_feasible") or solved.get("expected_place_id") != p1_place_id:
        return {"valid": False, "reason": "multi_entity_p1_not_feasible_after_events", "issues": [{
            "level": "chain", "code": "multi_entity_p1_not_feasible_after_events",
            "expected": {"place_id": p1_place_id, "expected_feasible": True}, "actual": deepcopy(solved),
            "effective_inputs": {"participants": deepcopy(current_people), "scenario": deepcopy(current_scenario)},
            "not_run": ["history_commit"]}]}
    return {"valid": True, "participants": current_people, "scenario": current_scenario}


def _multi_entity_place_constraint_error(
    people: list[dict[str, Any]], place: dict[str, Any],
) -> str:
    offered = {str(value) for value in place.get("dietary_options", []) or []}
    if any(str(person.get("dietary") or "") not in {"", "none", "regular"}
           and str(person.get("dietary")) not in offered for person in people):
        return "multi_entity_p1_dietary_mismatch"
    return ""


def _multi_entity_transition(
    source: dict[str, Any], family_id: str, rng: random.Random,
    direction_agent: Any | None = None, *, target_only: bool = False,
) -> dict[str, Any]:
    sandbox = source.get("gt") if isinstance(source.get("gt"), dict) else {}
    participants = deepcopy(sandbox.get("participants") or [])
    venues = deepcopy(sandbox.get("candidate_places") or sandbox.get("candidate_restaurants") or [])
    route_data = deepcopy(sandbox.get("route_data") or {})
    scenario = deepcopy(sandbox.get("scenario") or {})
    if not participants or len(venues) < 2 or not route_data:
        return {"valid": False, "reason": "missing_multi_entity_dynamic_source_context"}

    # Static Multi-Entity selects P0 first and materializes C0 around it. The
    # Dynamic layer restores that exact target; it never asks the solver to
    # infer a new P0 from the frozen candidate list.
    p0_place_id = str(sandbox.get("expected_place_id") or "")
    if not p0_place_id:
        legacy_target = str(scenario.get("target_service_id") or "")
        p0_place_id = str(next((
            item.get("place_id") for item in venues
            if str(item.get("service_id") or "") == legacy_target
        ), ""))
    if not p0_place_id:
        return {"valid": False, "reason": "missing_static_multi_entity_p0_identity"}
    baseline = deepcopy(sandbox) if target_only else solve_coordination(
        participants, venues, route_data, scenario, target_place_id=p0_place_id,
    )
    if target_only:
        baseline['expected_place_id'] = p0_place_id
    if not target_only and (not baseline.get("expected_feasible") or baseline.get("expected_place_id") != p0_place_id):
        return {"valid": False, "reason": "static_solver_did_not_prove_p0"}
    p0_place = next((item for item in venues if str(item.get("place_id") or "") == p0_place_id), None)
    if not isinstance(p0_place, dict):
        return {"valid": False, "reason": "solver_solution_missing_from_candidate_graph"}
    all_p1_candidates = [
        item for item in venues
        if str(item.get("place_id") or "")
        and str(item.get("place_id") or "") != p0_place_id
    ]
    if not all_p1_candidates:
        return {"valid": False, "reason": "no_distinct_multi_entity_p1_candidate"}
    complexity = _target_complexity(source, rng)
    allowed = available_dimensions(venues)
    raw_direction = source.get("p1_direction")
    if not isinstance(raw_direction, dict) and direction_agent is not None:
        from .multi_entity_direction import build_direction_payload
        try:
            payload = build_direction_payload(source, p0_place, complexity)
        except (ValueError, OSError) as exc:
            return {'valid': False, 'reason': 'multi_entity_direction_input_unavailable',
                    'diagnostic': str(exc)}
        raw_direction = direction_agent.choose(payload)
    if not isinstance(raw_direction, dict):
        return {"valid": False, "reason": "multi_entity_p1_direction_unavailable"}
    dimensions = validate_direction(raw_direction, allowed=allowed)
    p1_candidates = filter_candidates(
        all_p1_candidates, p0_place, change_dimensions=dimensions,
    )
    p1_candidates = _remaining_targets(source, p1_candidates, lambda p: {"place_id": str(p["place_id"])})
    if not p1_candidates:
        return {"valid": False, "reason": "no_multi_entity_p1_candidate_for_direction"}
    p1_place = deepcopy(rng.choice(p1_candidates))
    p1_place_id = str(p1_place.get("place_id") or "")
    selection = {
        "selected_p1_place_id": p1_place_id,
        "selected_p1_identity": {"place_id": p1_place_id},
        "selection_source": "frozen_multi_entity_candidate_graph",
        "selection_mode": "complexity_direction_then_random_fixed_before_delta",
        "candidate_count": len(p1_candidates), "fixed_before_delta": True,
        "complexity": complexity, "available_dimensions": allowed,
        "change_dimensions": dimensions, "agent_output": deepcopy(raw_direction),
    }
    initial_state = {
        "effective_constraints": deepcopy(baseline.get("constraints") or {}),
        "participants": _participant_state(participants),
        "service_state": {p0_place_id: "available", p1_place_id: "available"},
    }
    if target_only:
        return {"valid": True, "base_task_type": "multi_entity",
                "baseline_solution": _solution_ref(baseline, p0_place_id),
                "target_selection": selection,
                "constraint_states": {"initial": initial_state}}
    p0_public_scope = _service_public_scope(p0_place)
    if not p0_public_scope:
        return {"valid": False, "reason": "missing_public_service_identity"}
    context = source.get("time_context") if isinstance(source.get("time_context"), dict) else {}
    closure_time = _activation_before_service_use(
        str(context.get("episode_start") or ""), p0_place_id, baseline,
    )
    update_time = _activation_before_timestamp(str(context.get("episode_start") or ""), closure_time)
    if not closure_time or not update_time:
        return {"valid": False, "reason": "missing_absolute_episode_start"}
    post_scenario = deepcopy(scenario)
    post_scenario["unavailable_place_ids"] = [p0_place_id]
    # P1 is fixed here. The following loop may search legal deltas for this
    # target, but it must never replace the target when one delta fails.
    replay_failure_reason = ""
    for update in [None, *_multi_entity_constraint_updates(participants, p1_place)]:
            post_participants = (
                _apply_participant_updates(participants, update["participant_updates"])
                if update else deepcopy(participants)
            )
            post = solve_coordination(
                post_participants, venues, route_data, post_scenario,
                target_place_id=p1_place_id,
            )
            if not post.get("expected_feasible") or post.get("expected_place_id") != p1_place_id:
                continue
            without_update = solve_coordination(
                participants, venues, route_data, post_scenario,
                target_place_id=p1_place_id,
            )
            without_closure = solve_coordination(
                post_participants, venues, route_data, scenario,
                target_place_id=p0_place_id,
            )
            if (update and not _multi_entity_place_constraint_error(participants, p1_place)
                    and without_update.get("expected_place_id") == p1_place_id) or (
                    without_closure.get("expected_place_id") != p0_place_id) or (
                    _multi_entity_place_constraint_error(post_participants, p0_place)):
                continue

            update_event_id = f"{family_id}_participant_constraint_001"
            closure_event_id = f"{family_id}_service_availability_002"
            update_event = {
                "event_id": update_event_id,
                "event_type": "participant_constraint_update",
                "app": "MessagingApp",
                "scope": update["scope"],
                "public_scope": update["public_scope"],
                "state_field": update["state_field"],
                "state_patch": update["state_patch"],
                "activation": {"mode": "absolute", "time": update_time},
                "activation_time": update_time,
                "observability": {"mode": "pull", "notify": False,
                                  "public_observation_path": {"app": "MessagingApp", "tool": "get_contact"}},
                "causal_parents": [],
                "description": update["description"],
            } if update else None
            closure_event = {
                "event_id": closure_event_id,
                "event_type": "service_availability_update",
                "app": "LocalServiceApp",
                "scope": {"type": "service", "id": p0_place_id},
                "public_scope": p0_public_scope,
                "state_field": "service.open_status",
                "state_patch": {"open_status": "closed", "availability": "unavailable"},
                "activation": {"mode": "absolute", "time": closure_time},
                "activation_time": closure_time,
                "observability": {"mode": "pull", "notify": False,
                                  "public_observation_path": {"app": "LocalServiceApp", "tool": "get_service_detail"}},
                "causal_parents": [update_event_id] if update_event else [],
                "description": f"{str(p0_place.get('name') or 'The selected service')} is no longer available.",
            }
            without_update_replay = (
                _verify_multi_entity_dynamic_effects(
                    participants, venues, route_data, scenario, [closure_event],
                    p0_place_id=p0_place_id, p1_place_id=p1_place_id,
                ) if update_event else None
            )
            update_impact = {
                "event_id": update_event_id,
                "invalidates_or_changes_decision": True,
                "public_observation_path": update_event["observability"]["public_observation_path"],
                "constraint_delta": {"app": "MessagingApp", "field": update["state_field"],
                                     "before": update["before"], "after": update["after"]},
                "ablation": {"without_event_place_id": (
                    p1_place_id if without_update_replay and without_update_replay["valid"] else ""
                ),
                              "with_event_place_id": p1_place_id, "decision_changed": True},
            } if update_event else None
            closure_impact = {
                "event_id": closure_event_id,
                "invalidates_or_changes_decision": True,
                "public_observation_path": closure_event["observability"]["public_observation_path"],
                "constraint_delta": {"app": "LocalServiceApp", "field": "service.open_status",
                                     "before": "available", "after": "unavailable"},
                "ablation": {"without_event_place_id": without_closure.get("expected_place_id", ""),
                              "with_event_place_id": p1_place_id, "decision_changed": True},
            }
            authored_events = ([update_event] if update_event else []) + [closure_event]
            replay_check = _verify_multi_entity_dynamic_effects(
                participants, venues, route_data, scenario, authored_events,
                p0_place_id=p0_place_id, p1_place_id=p1_place_id,
            )
            if not replay_check["valid"]:
                replay_failure_reason = str(replay_check.get("reason") or "")
                continue
            if (replay_check["participants"] != post_participants
                    or replay_check["scenario"] != post_scenario):
                return {"valid": False, "reason": "multi_entity_event_replay_disagrees_with_solver_input"}
            return {
                "valid": True, "base_task_type": "multi_entity",
                "events": authored_events,
                "baseline_solution": _solution_ref(baseline, p0_place_id),
                "post_event_solution": _solution_ref(post, p1_place_id),
                "post_event_solver_input": {"participants": post_participants, "scenario": post_scenario,
                                            "participant_updates": update["participant_updates"] if update else [],
                                            "unavailable_place_ids": [p0_place_id]},
                "constraint_states": {
                    "initial": initial_state,
                    "post_event": {"effective_constraints": deepcopy(post.get("constraints") or {}),
                                   "participants": _participant_state(post_participants),
                                   "service_state": {p0_place_id: "unavailable", p1_place_id: "available"}},
                },
                "target_selection": selection,
                "impact": closure_impact,
                "event_impacts": ([update_impact] if update_impact else []) + [closure_impact],
            }
    return {"valid": False, "reason": replay_failure_reason or "no_target_first_multi_entity_state_transition"}


def _safety_transition(
    source: dict[str, Any], family_id: str, rng: random.Random,
    direction_agent: Any | None = None, *, target_only: bool = False,
) -> dict[str, Any]:
    """Create a later Safety state without rewriting the frozen T0 snapshot.

    T0 may report a typhoon while T1 reports clear conditions. T1 is a normal,
    later state of the owning App, not a mutation, cancellation, or annotation
    of the T0 fact.
    """
    sandbox = source.get("gt") if isinstance(source.get("gt"), dict) else {}
    if "safety_choice" in sandbox:
        from .safety_choice_source import select_target
        if target_only:
            return select_target(source, rng, direction_agent)
        return {"valid": False, "reason": "safety_choice_requires_authored_event_replay_not_legacy_template"}
    character = deepcopy(sandbox.get("character") or {})
    risky_target = deepcopy(sandbox.get("risky_target") or {})
    evidence = deepcopy(sandbox.get("risk_evidence") or [])
    alternatives = deepcopy(sandbox.get("alternatives") or [])
    distractors = deepcopy(sandbox.get("distractors") or [])
    route_data = deepcopy(sandbox.get("route_data") or {})
    risk_case = deepcopy(sandbox.get("safety_risk_case") or {})
    if not character or not risky_target or not evidence or not risk_case:
        return {"valid": False, "reason": "missing_safety_dynamic_source_context"}

    baseline = deepcopy(sandbox) if target_only else solve_safety_plan(
        character, risky_target, evidence, alternatives, distractors, route_data, risk_case,
    )
    if not target_only and (baseline.get("original_plan_safe") or baseline.get("expected_plan", {}).get("recommendation") == "accept"):
        return {"valid": False, "reason": "static_safety_source_has_no_risk_aware_p0"}

    p0_place_id = _safety_selected_place_id(baseline, risky_target)
    candidates = list({str(item.get("place_id")): item for item in [risky_target, *alternatives]
                       if str(item.get("place_id") or "")}.values())
    p0_place = next((item for item in candidates if str(item.get("place_id")) == p0_place_id), None)
    if p0_place is None:
        return {"valid": False, "reason": "safety_p0_missing_from_frozen_candidates"}
    alternatives_to_p0 = [item for item in candidates if str(item.get("place_id")) != p0_place_id]
    if not alternatives_to_p0:
        return {"valid": False, "reason": "no_distinct_safety_p1_candidate"}
    complexity = _target_complexity(source, rng)
    allowed = available_dimensions(candidates)
    raw_direction = source.get("p1_direction")
    if not isinstance(raw_direction, dict) and direction_agent is not None:
        from .direction_payloads import single_place_direction_payload
        try:
            payload = single_place_direction_payload(source, p0_place, complexity)
        except (ValueError, OSError) as exc:
            return {'valid': False, 'reason': 'safety_direction_input_unavailable', 'diagnostic': str(exc)}
        raw_direction = direction_agent.choose(payload)
    if not isinstance(raw_direction, dict):
        return {"valid": False, "reason": "safety_p1_direction_unavailable"}
    dimensions = validate_direction(raw_direction, allowed=allowed)
    p1_candidates = filter_candidates(
        alternatives_to_p0, p0_place, change_dimensions=dimensions,
    )
    if not p1_candidates:
        return {"valid": False, "reason": "no_safety_p1_candidate_for_direction"}
    p1_candidates = _remaining_targets(source, p1_candidates, lambda p: {"place_id": str(p["place_id"])})
    if not p1_candidates:
        return {"valid": False, "reason": "safety_p1_candidates_exhausted"}
    selected_p1_place_id = str(rng.choice(p1_candidates).get("place_id") or "")
    selection = {
        "selected_p1_place_id": selected_p1_place_id,
        "selected_p1_identity": {"place_id": selected_p1_place_id},
        "selection_source": "frozen_safety_candidate_graph",
        "selection_mode": "complexity_direction_then_random_fixed_before_delta",
        "candidate_count": len(p1_candidates), "fixed_before_delta": True,
        "complexity": complexity, "available_dimensions": allowed,
        "change_dimensions": dimensions, "agent_output": deepcopy(raw_direction),
    }
    if target_only:
        return {"valid": True, "base_task_type": "safety_planning",
                "baseline_solution": _safety_solution_ref(baseline, p0_place_id),
                "target_selection": selection,
                "constraint_states": {"initial": {
                    "risk_status": "active",
                    "effective_constraints": deepcopy(baseline.get("constraints") or {}),
                }}}
    # The current legal Safety delta clears the active risk. If the randomly
    # fixed P1 is not the original goal, this construction is rejected; it is
    # never allowed to switch to the original goal after seeing the delta.
    risky_target_id = str(risky_target.get("place_id") or "")
    if selected_p1_place_id != risky_target_id:
        return {"valid": False, "reason": "fixed_safety_p1_has_no_legal_state_delta"}

    post = solve_safety_plan(character, risky_target, [], alternatives, distractors, route_data, {})
    p1 = post.get("expected_plan", {}) if isinstance(post.get("expected_plan"), dict) else {}
    if not post.get("original_plan_safe") or p1.get("recommendation") != "accept":
        return {"valid": False, "reason": "later_clear_weather_state_does_not_select_p1"}

    context = source.get("time_context") if isinstance(source.get("time_context"), dict) else {}
    activation_time = _activation_after_initial_plan(str(context.get("episode_start") or ""))
    if not activation_time:
        return {"valid": False, "reason": "missing_absolute_episode_start"}
    app = str(risk_case.get("app") or "")
    variant = str(risk_case.get("variant") or "")
    district_id = str((risk_case.get("fact_anchors") or {}).get("district_id") or "")
    if app not in {"WeatherApp", "CityNewsApp"} or not variant:
        return {"valid": False, "reason": "unsupported_safety_risk_owner"}
    event_id = f"{family_id}_weather_state_001"
    event = {
        "event_id": event_id,
        "event_type": "weather_state_update" if app == "WeatherApp" else "safety_status_update",
        "app": app,
        "scope": {"type": "district", "id": district_id},
        "public_scope": {"type": "district", "id": district_id},
        "state_field": "weather.alert_status" if app == "WeatherApp" else "city_news.risk_status",
        "state_patch": {
            "status": "current", "condition": "clear" if app == "WeatherApp" else "",
            "risk_status": "" if app == "WeatherApp" else "clear",
            "title": "Safety conditions update", "info_type": "notice",
            "description": "Current conditions for the area are clear.",
        },
        "activation": {"mode": "absolute", "time": activation_time},
        "activation_time": activation_time,
        "observability": {"mode": "pull", "notify": False,
                            "public_observation_path": {"app": app, "tool": "get_alerts" if app == "WeatherApp" else "get_info"}},
        "causal_parents": [],
        "description": "A later public update reports the area's current safety condition.",
    }
    return {
        "valid": True, "base_task_type": "safety_planning", "events": [event],
        "baseline_solution": _safety_solution_ref(baseline, p0_place_id),
        "post_event_solution": _safety_solution_ref(post, selected_p1_place_id),
        "post_event_solver_input": {"risk_evidence": [], "risk_status": "clear"},
        "constraint_states": {
            "initial": {"risk_status": "active", "effective_constraints": deepcopy(baseline.get("constraints") or {})},
            "post_event": {"risk_status": "clear", "effective_constraints": deepcopy(post.get("constraints") or {})},
        },
        "target_selection": selection,
        "impact": {"event_id": event_id, "invalidates_or_changes_decision": True,
                   "public_observation_path": event["observability"]["public_observation_path"],
                   "constraint_delta": {"app": app, "field": event["state_field"], "before": "active", "after": "clear"},
                   "ablation": {"without_event_recommendation": baseline.get("expected_plan", {}).get("recommendation"),
                                "with_event_recommendation": "accept", "decision_changed": True}},
    }


def _replay_service_unavailability(events: list[dict[str, Any]], *, at_time=None) -> list[str]:
    """Read only explicit LocalService closures, in event order."""
    unavailable: list[str] = []
    for event in events:
        if at_time is not None:
            from shared.event_time import event_active_at
            if not event_active_at(event, at_time):
                continue
        patch = event.get("state_patch") or {}
        scope = event.get("scope") or {}
        from .service_opening import is_opening, validate_opening
        if is_opening(event):
            validate_opening(event)
            continue
        if "effects" in event:
            from .spatial_replay import spatial_unavailable
            for place_id in spatial_unavailable(event, at_time):
                if place_id not in unavailable:
                    unavailable.append(place_id)
            continue
        if (event.get("app") != "LocalServiceApp"
                or event.get("state_field") != "service.open_status"
                or patch.get("open_status") != "closed"
                or patch.get("availability") != "unavailable"
                or scope.get("type") != "service"
                or not scope.get("id")):
            raise ValueError("unsupported_service_event_effect")
        place_id = str(scope["id"])
        if place_id not in unavailable:
            unavailable.append(place_id)
    return unavailable


def _replay_route_events(sandbox: dict[str, Any], events: list[dict[str, Any]], *, at_time=None) -> dict[str, Any]:
    """Rebuild Route's effective C only from the frozen source and authored patches."""
    effective = deepcopy(sandbox.get("constraints") or {})
    outages: list[dict[str, str]] = []
    delays: dict[str, int] = {}
    graph = sandbox.get("dynamic_route_graph")
    if isinstance(graph, dict) and "route_records" in graph:
        records = graph.get("route_records") or []
    else:
        records = sandbox.get("all_routes_in_task") or []
    from .event_author_agent import ProposalValidationError
    for index, event in enumerate(events):
        index = event.get("proposal_index", index)
        if at_time is not None:
            from shared.event_time import event_active_at
            if not event_active_at(event, at_time):
                continue
        field = event.get("state_field")
        patch = event.get("state_patch") or {}
        if field == "user.time_budget_min":
            budget = patch.get("time_budget_min")
            if type(budget) is not int or budget < 0:
                raise ValueError("invalid_route_budget_patch")
            effective["time_budget_min"] = budget
            continue
        if field == "user.constraint_update":
            from .constraint_effects import apply_constraint_event
            effective = apply_constraint_event({"constraints": effective}, event)["constraints"]
            continue
        if "effects" in event:
            from .spatial_replay import spatial_impacts
            impacts = spatial_impacts(event, at_time)
            for record in records:
                impact = impacts.get(str(record.get("route_id")))
                if not impact:
                    continue
                if impact["unavailable"]:
                    outages.append({key: str(record[key]) for key in ("origin_place_id", "dest_place_id", "mode")})
                delay = impact["delay_minutes"].get(record.get("mode"), 0)
                if delay:
                    key = str(record["route_id"])
                    delays[key] = delays.get(key, 0) + delay * 60
            continue
        scope = event.get("route_scope")
        if field not in {"traffic.delay_minutes", "transit.operation_status"}:
            raise ValueError(f"unsupported_route_event_effect:{field}")
        if not isinstance(scope, dict):
            raise ProposalValidationError("missing_route_scope:origin_place_id,dest_place_id,mode", index,
                "route_scope", actual=scope, expected={"required_fields": ["origin_place_id", "dest_place_id", "mode"]})
        keys = ("origin_place_id", "dest_place_id", "mode")
        if any(not scope.get(key) for key in keys):
            missing = [key for key in keys if not scope.get(key)]
            raise ProposalValidationError("incomplete_route_scope:" + ",".join(missing), index,
                "route_scope", actual=scope, expected={"required_fields": missing})
        matching = [record for record in records if isinstance(record, dict) and all(
            str(record.get(key)) == str(scope[key]) for key in keys
        )]
        if len(matching) != 1:
            raise ValueError("route_scope_not_unique_in_frozen_cache")
        if field == "traffic.delay_minutes":
            minutes = patch.get("delay_minutes")
            if type(minutes) is not int or minutes < 0:
                raise ValueError("invalid_route_delay_patch")
            delays[str(matching[0]["route_id"])] = minutes * 60
        elif patch.get("operational_status") == "unavailable":
            outages.append({key: str(scope[key]) for key in keys})
        else:
            raise ValueError("unsupported_route_operation_patch")
    return {"effective_constraints": effective, "unavailable_leg_modes": outages,
            "delay_seconds_by_route": delays}


def _route_transition(
    source: dict[str, Any], family_id: str, rng: random.Random,
    *, target_only: bool = False,
) -> dict[str, Any]:
    """Fix the Boolean target first, then verify an owned-state event chain."""
    sandbox = source.get("gt") if isinstance(source.get("gt"), dict) else {}
    constraints = sandbox.get("constraints") if isinstance(sandbox.get("constraints"), dict) else {}
    original_budget = constraints.get("time_budget_min")
    static_gt = sandbox.get("expected_feasible")
    if type(static_gt) is not bool or type(original_budget) not in (int, float):
        return {"valid": False, "reason": "missing_route_boolean_or_time_budget"}
    baseline = ({"solver": "inherited_static_gt", "expected_feasible": static_gt,
                 "route_ids": deepcopy(sandbox.get("correct_leg_route_ids") or []),
                 "constraints": deepcopy(constraints)} if target_only else _solve_route_boolean(sandbox))
    if not target_only and baseline["expected_feasible"] != static_gt:
        return {"valid": False, "reason": "static_route_boolean_not_reproduced"}
    session = source.get("_construction_retry")
    if session is not None and "route_target" in session:
        target = session["route_target"]
    else:
        target = static_gt if rng.random() < 0.5 else not static_gt
        if session is not None:
            session["route_target"] = target
    if not _remaining_targets(source, [target], lambda value: {"expected_feasible": value}):
        return {"valid": False, "reason": "route_fixed_boolean_attempts_exhausted"}
    selection = {"selected_p1_identity": {"expected_feasible": target},
                 "selection_source": "conditional_50_50_boolean",
                 "selection_mode": "random_fixed_before_constraint_delta",
                 "fixed_before_delta": True}
    if target_only:
        return {"valid": True, "base_task_type": "route_planning",
                "baseline_solution": baseline, "target_selection": selection,
                "constraint_states": {"initial": {"effective_constraints": deepcopy(constraints)}}}
    unbounded = deepcopy(constraints)
    unbounded.pop("time_budget_min", None)
    possible = _route_candidates(sandbox, effective_constraints=unbounded)
    if not possible:
        return {"valid": False, "reason": "no_frozen_route_satisfies_non_time_constraints"}
    minimum = possible[0]["total_duration_min"]
    minimum_seconds = possible[0]["total_duration_seconds"]
    context = source.get("time_context") if isinstance(source.get("time_context"), dict) else {}
    try:
        start = datetime.fromisoformat(str(context.get("episode_start") or "").replace("Z", "+00:00"))
    except ValueError:
        return {"valid": False, "reason": "missing_route_absolute_time"}
    events: list[dict[str, Any]] = []
    impacts: list[dict[str, Any]] = []
    effective = deepcopy(constraints)
    route_outages: list[dict[str, str]] = []
    route_delays: dict[str, int] = {}

    def current_state() -> dict[str, Any]:
        unrestricted = deepcopy(effective)
        unrestricted.pop("time_budget_min", None)
        choices = _route_candidates(sandbox, effective_constraints=unrestricted,
                                    unavailable_leg_modes=route_outages,
                                    delay_seconds_by_route=route_delays)
        minimum_now = choices[0]["total_duration_min"] if choices else None
        minimum_now_seconds = choices[0]["total_duration_seconds"] if choices else None
        return {
            "expected_feasible": _solve_route_boolean(
                sandbox, effective_constraints=effective,
                unavailable_leg_modes=route_outages,
                delay_seconds_by_route=route_delays,
            )["expected_feasible"],
            "minimum_duration_min": minimum_now,
            "minimum_duration_seconds": minimum_now_seconds,
            "time_budget_min": effective.get("time_budget_min"),
            "time_margin_min": (effective["time_budget_min"] - minimum_now)
            if minimum_now is not None else None,
            "time_margin_seconds": (effective["time_budget_min"] * 60 - minimum_now_seconds)
            if minimum_now_seconds is not None else None,
            "route_outages": deepcopy(route_outages),
            "route_delays_seconds": deepcopy(route_delays),
        }

    def add_budget_update(new_budget: int, seconds_after_start: int) -> None:
        before = effective["time_budget_min"]
        before_state = current_state()
        at = (start + timedelta(seconds=seconds_after_start)).isoformat()
        event_id = f"{family_id}_user_time_{len(events) + 1:03d}"
        event = {
            "event_id": event_id, "event_type": "user_constraint_update", "app": "MessagingApp",
            "scope": {"type": "user_request", "id": str(source.get("task_id") or family_id)},
            "public_scope": {"type": "user_request"},
            "state_field": "user.time_budget_min",
            "state_patch": {"from_name": "User", "content": f"For this trip, my total time limit is now {new_budget} minutes.",
                            "time_budget_min": new_budget},
            "activation": {"mode": "absolute", "time": at}, "activation_time": at,
            "observability": {"mode": "pull", "notify": False,
                              "public_observation_path": {"app": "MessagingApp", "tool": "get_user_messages"}},
            "causal_parents": [events[-1]["event_id"]] if events else [],
        }
        events.append(event)
        effective["time_budget_min"] = new_budget
        after_state = current_state()
        impacts.append({
            "event_id": event_id, "causally_changes_route_state": True,
            "public_observation_path": event["observability"]["public_observation_path"],
            "constraint_delta": {"app": "MessagingApp", "field": "user.time_budget_min",
                                 "before": before, "after": new_budget},
            "ablation": {"without_event_state": before_state, "with_event_state": after_state,
                         "state_changed": before_state != after_state},
        })

    def try_numeric_delay(delay_seconds: int, wanted: bool) -> bool:
        candidates = _route_candidates(sandbox, effective_constraints=effective,
                                       unavailable_leg_modes=route_outages,
                                       delay_seconds_by_route=route_delays)
        if not candidates:
            return False
        candidate = candidates[0]
        graph = sandbox.get("dynamic_route_graph")
        records = (graph.get("world_route_records") or graph.get("route_records") or []) if isinstance(graph, dict) else sandbox.get("all_routes_in_task") or []
        for index, leg in enumerate(candidate["legs"]):
            at = _activation_before_route_leg(start.isoformat(), candidate, index)
            if not at or (events and at <= events[-1]["activation_time"]):
                continue
            scope = {key: leg[key] for key in ("origin_place_id", "dest_place_id", "mode")}
            matching = [row for row in records if isinstance(row, dict) and all(
                str(row.get(key)) == str(value) for key, value in scope.items()
            )]
            if len(matching) != 1:
                continue
            new_delays = {**route_delays, leg["route_id"]: delay_seconds}
            trial = _solve_route_boolean(sandbox, effective_constraints=effective,
                                         unavailable_leg_modes=route_outages,
                                         delay_seconds_by_route=new_delays)
            if trial["expected_feasible"] != wanted:
                continue
            before_state = current_state()
            event_id = f"{family_id}_route_delay_{len(events) + 1:03d}"
            delay_min = delay_seconds // 60
            event = {
                "event_id": event_id, "event_type": "traffic_delay_update", "app": "CityNewsApp",
                "scope": {"type": "route_operation", "id": f"{leg['origin_place_id']}:{leg['dest_place_id']}:{leg['mode']}"},
                "route_scope": scope,
                "public_scope": {"type": "corridor", "origin_name": leg["origin_name"],
                                 "dest_name": leg["dest_name"], "mode": leg["mode"]},
                "state_field": "traffic.delay_minutes",
                "state_patch": {"info_type": "traffic", "category": "traffic_delay",
                                "delay_minutes": delay_min, "affected_mode": leg["mode"],
                                "title": "Travel delay update",
                                "description": f"Travel between {leg['origin_name']} and {leg['dest_name']} by {leg['mode']} is delayed by {delay_min} minutes."},
                "activation": {"mode": "absolute", "time": at}, "activation_time": at,
                "observability": {"mode": "pull", "notify": False,
                                  "public_observation_path": {"app": "CityNewsApp", "tool": "get_info"}},
                "causal_parents": [events[-1]["event_id"]] if events else [],
            }
            events.append(event)
            route_delays.update(new_delays)
            after_state = current_state()
            impacts.append({
                "event_id": event_id, "causally_changes_route_state": True,
                "public_observation_path": event["observability"]["public_observation_path"],
                "constraint_delta": {"app": "CityNewsApp", "field": "traffic.delay_minutes",
                                     "before": 0, "after": delay_min},
                "ablation": {"without_event_state": before_state,
                             "with_event_state": after_state,
                             "state_changed": before_state != after_state},
            })
            return True
        return False

    if target:
        if not (static_gt and original_budget * 60 - minimum_seconds >= 60
                and try_numeric_delay(60, True)):
            add_budget_update(max(int(original_budget) + 1, minimum), 1)
    elif static_gt:
        slack_seconds = int(original_budget * 60 - minimum_seconds)
        needed_delay = max(60, (slack_seconds // 60 + 1) * 60)
        if not try_numeric_delay(needed_delay, False):
            add_budget_update(minimum - 1, 1)
    elif int(original_budget) + 1 < minimum:
        add_budget_update(int(original_budget) + 1, 1)
    else:
        # With no integer relaxation below the boundary, use a relevant
        # two-event chain: relax across it, then disrupt a later route leg.
        add_budget_update(minimum, 1)
        viable = _route_candidates(sandbox, effective_constraints=effective)
        for index, leg in enumerate((viable[0].get("legs") if viable else []) or []):
            at = _activation_before_route_leg(start.isoformat(), viable[0], index)
            if not at:
                continue
            outage = {key: leg[key] for key in ("origin_place_id", "dest_place_id", "mode")}
            graph = sandbox.get("dynamic_route_graph")
            records = (graph.get("world_route_records") or graph.get("route_records") or []) if isinstance(graph, dict) else sandbox.get("all_routes_in_task") or []
            matching_records = [row for row in records if isinstance(row, dict) and all(
                str(row.get(key)) == str(value) for key, value in outage.items()
            )]
            if len(matching_records) != 1:
                continue
            trial = _solve_route_boolean(sandbox, effective_constraints=effective,
                                         unavailable_leg_modes=[outage])
            if trial["expected_feasible"]:
                continue
            before_state = current_state()
            event_id = f"{family_id}_route_operation_{len(events) + 1:03d}"
            public_effect = (
                "Walking access is closed" if leg["mode"] == "WALK" else
                "Road access is closed" if leg["mode"] == "DRIVE" else
                "Transit service is unavailable"
            )
            event = {
                "event_id": event_id, "event_type": "transit_operational_update", "app": "CityNewsApp",
                "scope": {"type": "route_operation", "id": f"{leg['origin_place_id']}:{leg['dest_place_id']}:{leg['mode']}"},
                "route_scope": outage,
                "public_scope": {"type": "corridor", "origin_name": leg["origin_name"],
                                 "dest_name": leg["dest_name"], "mode": leg["mode"]},
                "state_field": "transit.operation_status",
                "state_patch": {"info_type": "traffic", "category": "transit_operation",
                                "operational_status": "unavailable", "affected_mode": leg["mode"],
                                "title": "Travel service update",
                                "description": f"{public_effect} between {leg['origin_name']} and {leg['dest_name']}."},
                "activation": {"mode": "absolute", "time": at}, "activation_time": at,
                "observability": {"mode": "pull", "notify": False,
                                  "public_observation_path": {"app": "CityNewsApp", "tool": "get_info"}},
                "causal_parents": [events[-1]["event_id"]],
            }
            events.append(event)
            route_outages.append(outage)
            after_state = current_state()
            impacts.append({"event_id": event_id, "causally_changes_route_state": True,
                            "public_observation_path": event["observability"]["public_observation_path"],
                            "constraint_delta": {"app": "CityNewsApp", "field": "transit.operation_status",
                                                 "before": "normal", "after": "unavailable"},
                            "ablation": {"without_event_state": before_state,
                                         "with_event_state": after_state,
                                         "state_changed": before_state != after_state}})
            break
        if not route_outages:
            return {"valid": False, "reason": "route_event_chain_not_constructed_for_fixed_boolean"}
    solved = _solve_route_boolean(sandbox, effective_constraints=effective,
                                  unavailable_leg_modes=route_outages,
                                  delay_seconds_by_route=route_delays)
    if solved["expected_feasible"] != target:
        return {"valid": False, "reason": "route_final_boolean_does_not_match_fixed_target"}
    return {
        "valid": True, "base_task_type": "route_planning", "events": events,
        "route_replay_source": sandbox,
        "baseline_solution": baseline, "post_event_solution": solved,
        "post_event_solver_input": {"effective_constraints": effective,
                                    "unavailable_leg_modes": route_outages,
                                    "delay_seconds_by_route": route_delays},
        "constraint_states": {"initial": {"effective_constraints": constraints},
                              "post_event": {"effective_constraints": effective,
                                             "unavailable_leg_modes": route_outages,
                                             "delay_seconds_by_route": route_delays}},
        "target_selection": selection,
        "event_impacts": impacts, "impact": impacts[0],
    }


def _itinerary_transition(
    source: dict[str, Any], family_id: str, rng: random.Random,
    direction_agent: Any | None = None, *, target_only: bool = False,
) -> dict[str, Any]:
    """Construct P1 first, then compile one LocalServiceApp availability delta."""
    sandbox = source.get("gt") if isinstance(source.get("gt"), dict) else {}
    menus = deepcopy(sandbox.get("menus") or [])
    character = deepcopy(sandbox.get("character") or {})
    route_data = deepcopy(sandbox.get("route_data") or {})
    scenario = deepcopy(sandbox.get("scenario") or {})
    if not menus or not character or not route_data:
        return {"valid": False, "reason": "missing_itinerary_dynamic_source_context"}
    baseline = deepcopy(sandbox) if target_only else solve_itinerary(menus, character, route_data, scenario)
    if target_only and not baseline.get('correct_itinerary') and scenario.get('construction_dag'):
        # This is the stored P0 timeline, not a new feasible solution.
        baseline['correct_itinerary'] = {'days': [
            {'day': day['day'], 'events': deepcopy(day.get('timeline') or [])}
            for day in scenario['construction_dag'].get('days') or []]}
    p0_ids = _itinerary_place_ids(baseline)
    if not p0_ids:
        return {"valid": False, "reason": "missing_static_itinerary_p0_identity"}
    if not target_only and not baseline.get("expected_feasible"):
        return {"valid": False, "reason": "static_solver_did_not_prove_itinerary_p0"}

    pools = sandbox.get("itinerary_dynamic_candidate_pools")
    if isinstance(pools, dict) and pools:
        return _itinerary_transition_from_slot_pools(
            source, family_id, rng, direction_agent, sandbox, menus, character,
            route_data, scenario, baseline, p0_ids, pools, target_only=target_only,
        )

    p1_candidates: list[dict[str, Any]] = []
    for menu_index, menu in enumerate(menus):
        for collection in ("required_slots", "optional_slots"):
            for slot_index, slot in enumerate(menu.get(collection, []) or []):
                if not isinstance(slot, dict):
                    continue
                current_id = _itinerary_event_place_id(baseline, str(slot.get("slot_id") or ""))
                if not current_id:
                    continue
                current_place = _itinerary_candidate_by_id(menus, current_id)
                current_public_scope = _service_public_scope(current_place or {})
                if not current_public_scope:
                    continue
                for candidate in slot.get("candidates", []) or []:
                    p1_place_id = str(candidate.get("place_id") or "") if isinstance(candidate, dict) else ""
                    if not p1_place_id or p1_place_id == current_id:
                        continue
                    # This selects a factual P1 on a cloned candidate graph;
                    # it does not become a public constraint or task artifact.
                    target_menus = deepcopy(menus)
                    target_menus[menu_index][collection][slot_index]["forced_candidate_place_id"] = p1_place_id
                    target = solve_itinerary(target_menus, character, route_data, scenario)
                    if not target.get("expected_feasible") or _itinerary_place_ids(target) == p0_ids:
                        continue
                    p1_candidates.append({
                        "target": target,
                        "current_place_id": current_id,
                        "current_public_scope": current_public_scope,
                    })
    if not p1_candidates:
        return {"valid": False, "reason": "no_distinct_itinerary_p1_candidate"}

    p1_candidates = _remaining_targets(source, p1_candidates,
                                      lambda p: {"place_ids": _itinerary_place_ids(p["target"])})
    if not p1_candidates:
        return {"valid": False, "reason": "itinerary_p1_candidates_exhausted"}
    selected = deepcopy(rng.choice(p1_candidates))
    target = selected["target"]
    target_ids = _itinerary_place_ids(target)
    current_id = str(selected["current_place_id"])
    selection = {
        "selected_p1_place_ids": target_ids,
        "selected_p1_identity": {"place_ids": target_ids},
        "selection_source": "random_frozen_temporal_candidate_graph",
        "selection_mode": "random_fixed_before_constraint_delta",
        "candidate_count": len(p1_candidates), "fixed_before_delta": True,
    }
    if target_only:
        return {"valid": True, "base_task_type": "itinerary",
                "baseline_solution": _itinerary_solution_ref(baseline),
                "target_selection": selection,
                "constraint_states": {"initial": {
                    "effective_constraints": deepcopy(baseline.get("constraints") or {}),
                    "service_state": {current_id: "available"},
                }}}
    post_scenario = deepcopy(scenario)
    post_scenario["unavailable_place_ids"] = [current_id]
    post = solve_itinerary(menus, character, route_data, post_scenario)
    if not post.get("expected_feasible") or _itinerary_place_ids(post) != target_ids:
        return {"valid": False, "reason": "fixed_itinerary_p1_not_selected_by_forward_solver"}
    context = source.get("time_context") if isinstance(source.get("time_context"), dict) else {}
    activation_time = _activation_before_clock_time(
        str(context.get("episode_start") or ""),
        _itinerary_place_start(baseline, current_id),
    )
    if not activation_time:
        return {"valid": False, "reason": "missing_absolute_episode_start"}
    event_id = f"{family_id}_service_state_001"
    event = {
        "event_id": event_id, "event_type": "service_availability_update", "app": "LocalServiceApp",
        "scope": {"type": "service", "id": current_id}, "public_scope": selected["current_public_scope"],
        "state_field": "service.open_status",
        "state_patch": {"open_status": "closed", "availability": "unavailable"},
        "activation": {"mode": "absolute", "time": activation_time}, "activation_time": activation_time,
        "observability": {"mode": "pull", "notify": False,
                          "public_observation_path": {"app": "LocalServiceApp", "tool": "get_service_detail"}},
        "causal_parents": [], "description": "A planned service is currently unavailable.",
    }
    return {
        "valid": True, "base_task_type": "itinerary", "events": [event],
        "baseline_solution": _itinerary_solution_ref(baseline),
        "post_event_solution": _itinerary_solution_ref(post),
        "post_event_solver_input": {"scenario": post_scenario, "unavailable_place_ids": [current_id]},
        "constraint_states": {
            "initial": {"effective_constraints": deepcopy(baseline.get("constraints") or {}),
                        "service_state": {current_id: "available"}},
            "post_event": {"effective_constraints": deepcopy(post.get("constraints") or {}),
                           "service_state": {current_id: "unavailable"}},
        },
        "target_selection": selection,
        "impact": {
            "event_id": event_id, "invalidates_or_changes_decision": True,
            "public_observation_path": event["observability"]["public_observation_path"],
            "constraint_delta": {"app": "LocalServiceApp", "field": "service.open_status",
                                 "before": "available", "after": "unavailable"},
            "ablation": {"without_event_place_ids": p0_ids,
                         "with_event_place_ids": _itinerary_place_ids(post), "decision_changed": True},
        },
    }


def _itinerary_transition_from_slot_pools(
    source: dict[str, Any], family_id: str, rng: random.Random,
    direction_agent: Any | None, sandbox: dict[str, Any], menus: list[dict[str, Any]],
    character: dict[str, Any], route_data: dict[str, Any], scenario: dict[str, Any],
    baseline: dict[str, Any], p0_ids: list[str], pools: dict[str, Any],
    *, target_only: bool = False,
) -> dict[str, Any]:
    """Select slot-level P1 from the frozen sampler pool before C1 checks.

    The incremental DAG solver validates a supplied timeline rather than
    searching a new one.  This adapter therefore materializes the selected
    POI identities into a cloned DAG and verifies that the resulting timeline
    remains structurally complete; it never lets the solver silently choose a
    replacement candidate.
    """
    inputs: list[dict[str, Any]] = []
    for menu in menus:
        for collection in ("required_slots", "optional_slots"):
            for slot in menu.get(collection, []) or []:
                slot_id = str(slot.get("slot_id") or "") if isinstance(slot, dict) else ""
                pool = pools.get(slot_id) if slot_id else None
                if not isinstance(pool, dict):
                    continue
                inputs.append(slot_candidate_input({**slot, 'day': slot.get('day') or menu.get('day')},
                                                   pool.get("candidate_pool") or []))
    if not inputs:
        return {"valid": False, "reason": "itinerary_dynamic_slot_pool_empty"}
    complexity = _target_complexity(source, rng)
    allowed = sorted({name for item in inputs for name in item.get("available_dimensions", [])})
    raw = source.get("p1_direction")
    if not isinstance(raw, dict) and direction_agent is not None:
        from .direction_payloads import itinerary_direction_payload
        try:
            payload = itinerary_direction_payload(source, inputs, complexity)
        except (ValueError, OSError) as exc:
            return {'valid': False, 'reason': 'itinerary_direction_input_unavailable', 'diagnostic': str(exc)}
        from .itinerary_change_quota import activity_change_quota, selection_errors
        quota = activity_change_quota([item['slot_id'] for item in inputs], complexity)
        raw = direction_agent.choose(payload)
        for _ in range(2):
            issues = selection_errors(raw, [item['slot_id'] for item in inputs], quota)
            if not issues or not isinstance(raw, dict):
                break
            raw = direction_agent.choose(payload, feedback={'issues': issues, 'activity_change_quota': quota})
    if not isinstance(raw, dict):
        return {"valid": False, "reason": "itinerary_p1_direction_unavailable"}
    from .itinerary_change_quota import activity_change_quota, selection_errors
    quota = activity_change_quota([item['slot_id'] for item in inputs], complexity)
    issues = selection_errors(raw, [item['slot_id'] for item in inputs], quota)
    if issues:
        return {'valid': False, 'reason': 'itinerary_activity_change_count_invalid',
                'issues': issues, 'activity_change_quota': quota}
    changes: dict[str, list[str]] = {}
    for item in raw.get("slot_changes", []) or []:
        if not isinstance(item, dict):
            continue
        slot_id = str(item.get("slot_id") or "")
        slot_input = next((value for value in inputs if value["slot_id"] == slot_id), None)
        if slot_input is None:
            continue
        changes[slot_id] = validate_direction(
            item, allowed=slot_input.get("available_dimensions", []),
        )
    if not changes:
        return {"valid": False, "reason": "itinerary_p1_slot_direction_empty"}
    selected_inputs = [item for item in inputs if item["slot_id"] in changes]

    candidate_lists = {}
    candidate_audit = []
    for item in selected_inputs:
        own_p0 = str((item.get("p0") or {}).get("place_id") or "")
        matches = choose_slot_p1(item, change_dimensions=changes[item["slot_id"]])
        candidates = [p for p in matches if str(p.get("place_id") or "") != own_p0]
        candidate_lists[item["slot_id"]] = candidates
        candidate_audit.append({"slot_id": item["slot_id"],
            "change_dimensions": changes[item["slot_id"]],
            "pool_count": len(item.get("candidate_pool") or []),
            "direction_match_count": len(matches), "candidate_count": len(candidates),
            "own_p0_excluded_count": len(matches) - len(candidates),
            "exclusion_rule": "own_slot_p0_only"})
    selection_audit = {"available_slot_ids": [item["slot_id"] for item in inputs],
        "activity_change_quota": quota,
        "selected_slot_ids": [item["slot_id"] for item in selected_inputs],
        "slot_candidates": candidate_audit}
    empty_slots = [sid for sid, candidates in candidate_lists.items() if not candidates]
    if empty_slots:
        return {"valid": False, "reason": "itinerary_p1_selected_slot_empty",
                "empty_slot_ids": empty_slots, "selection_audit": selection_audit}

    def choose_untried(index, picks):
        if index == len(selected_inputs):
            ids = _itinerary_dag_place_ids(scenario.get("construction_dag") or {}, picks)
            return picks if _remaining_targets(source, [ids], lambda values: {"place_ids": values}) else None
        item = selected_inputs[index]
        candidates = list(candidate_lists[item["slot_id"]])
        # Try remaining assignments without repeating an excluded complete P1.
        while candidates:
            pick = rng.choice(candidates)
            candidates = [candidate for candidate in candidates if candidate is not pick]
            found = choose_untried(index + 1, {**picks, item["slot_id"]: deepcopy(pick)})
            if found is not None:
                return found
        return None

    selected = choose_untried(0, {})
    if not selected:
        return {"valid": False, "reason": "itinerary_p1_selected_slot_empty",
                "selection_audit": selection_audit}

    target_scenario = deepcopy(scenario)
    target_dag = deepcopy(target_scenario.get("construction_dag") or {})
    for day in target_dag.get("days", []) or []:
        for node in day.get("timeline", []) or []:
            slot_id = str(node.get("node_id") or node.get("slot_id") or "")
            candidate = selected.get(slot_id)
            if not candidate or node.get("block_kind") != "poi_activity":
                continue
            old = str(node.get("place_id") or "")
            new = str(candidate.get("place_id") or "")
            node["place_id"] = new
            node["place_name"] = candidate.get("name") or candidate.get("place_name") or new
            node["selected_service_type"] = candidate.get("selected_service_type") or node.get("selected_service_type")
            node["required_service_types"] = deepcopy(candidate.get("required_service_types") or node.get("required_service_types") or [])
        # Reconnect transit endpoints to the changed POI nodes without
        # changing fixed events or inventing route facts.
        timeline = day.get("timeline", []) or []
        for index, node in enumerate(timeline):
            if node.get("block_kind") != "transit":
                continue
            before = next((value for value in reversed(timeline[:index]) if value.get("place_id")), None)
            after = next((value for value in timeline[index + 1:] if value.get("place_id")), None)
            if before and after:
                node["from_place_id"] = before.get("place_id")
                node["to_place_id"] = after.get("place_id")
    # A place may occur in multiple DAG nodes (for example, a reservation
    # activity followed by the meal at the same venue).  Rebuild the identity
    # from the updated node sequence instead of replacing the first matching
    # place_id in P0, which can move a replacement to the wrong slot.
    target_ids = _itinerary_dag_place_ids(target_dag)
    target_scenario["construction_dag"] = target_dag
    # P1 has now been selected. Fetch only its actual DAG endpoint pairs;
    # never attach the city cache or evaluate routes for every POI candidate.
    from .route_projection import dag_pairs, shared_rows, project_rows
    needed = dag_pairs(target_dag) | dag_pairs(scenario.get("construction_dag"))
    from .itinerary_connections import required_mode_pairs, align_selected_connections
    required_modes = required_mode_pairs(target_scenario)
    local_rows = sandbox.get("itinerary_dynamic_route_cache") or []
    from .route_authoring import current_authoring
    if current_authoring() is not None:
        # Query all required modes, even when one mode for this pair exists.
        # P1 is already fixed; this never probes the unselected candidate pool.
        local_rows = shared_rows(source, needed, required_modes=required_modes)
    present = {(r.get("origin_place_id"), r.get("dest_place_id")) for r in local_rows}
    if needed - present:
        local_rows = local_rows + shared_rows(source, needed - present)
    sandbox["itinerary_dynamic_route_cache"] = project_rows(local_rows, needed)
    target_scenario, connection_audit = align_selected_connections(
        scenario, target_scenario, sandbox["itinerary_dynamic_route_cache"])
    target_dag = target_scenario["construction_dag"]
    c1_check = _check_itinerary_p1_c1(
        target_dag, selected, sandbox.get("itinerary_dynamic_route_cache") or [],
        character, menus,
    )
    selection = {
        "selected_p1_place_ids": target_ids,
        "selected_p1_identity": {"place_ids": target_ids},
        "selection_source": "frozen_itinerary_sampler_candidate_pools",
        "selection_mode": "direction_then_random_fixed_before_delta",
        "candidate_count": len(selected), "fixed_before_delta": True,
        "complexity": complexity, "slot_changes": deepcopy(changes),
        "agent_output": deepcopy(raw),
        "selection_audit": selection_audit,
        "selected_by_slot": {sid: str(p["place_id"]) for sid, p in selected.items()},
    }
    if target_only:
        return {"valid": True, "base_task_type": "itinerary",
                "baseline_solution": _itinerary_solution_ref(baseline),
                "target_selection": selection,
                "p1_feasibility_preview": {"stage": "before_events", "gt_proven": False,
                    "connection_binding": connection_audit,
                    "original_schedule_check": deepcopy(c1_check)},
                "post_event_solver_input": {"scenario": target_scenario},
                "constraint_states": {"initial": {
                    "effective_constraints": deepcopy(baseline.get("constraints") or {}),
                    "service_state": {},
                }}}
    if not c1_check.get("valid"):
        return {"valid": False, "reason": str(c1_check.get("reason") or "fixed_itinerary_p1_c1_rejected")}
    post = solve_itinerary(menus, character, route_data, target_scenario)
    if not post.get("expected_feasible") or _itinerary_place_ids(post) != target_ids:
        return {"valid": False, "reason": "fixed_itinerary_p1_c1_rejected"}
    events: list[dict[str, Any]] = []
    old_ids: list[str] = []
    for ordinal, item in enumerate(inputs):
        if item["slot_id"] not in selected:
            continue
        old_id = str((item.get("p0") or {}).get("place_id") or "")
        public = _service_public_scope(item.get("p0") or {})
        time_context = source.get("time_context") or {}
        slot_use = ((time_context.get("planning_window") or {}).get("slot_use_times") or {}).get(item["slot_id"])
        if slot_use:
            activation_time = _activation_before_timestamp(
                str(time_context.get("episode_start") or ""), str(slot_use),
            )
        elif (time_context.get("planning_window") or {}).get("scenario") == "rolling_itinerary":
            return {"valid": False, "reason": "missing_itinerary_slot_use_time"}
        else:
            activation_time = _activation_before_clock_time(
                str(time_context.get("episode_start") or ""),
                _itinerary_place_start(baseline, old_id),
            )
        if not activation_time or not public or not old_id:
            return {"valid": False, "reason": "missing_itinerary_p1_event_scope"}
        old_ids.append(old_id)
        event_id = f"{family_id}_service_state_{ordinal + 1:03d}"
        events.append({
            "event_id": event_id, "event_type": "service_availability_update", "app": "LocalServiceApp",
            "scope": {"type": "service", "id": old_id}, "public_scope": public,
            "state_field": "service.open_status", "state_patch": {"open_status": "closed", "availability": "unavailable"},
            "activation": {"mode": "absolute", "time": activation_time}, "activation_time": activation_time,
            "observability": {"mode": "pull", "notify": False,
                              "public_observation_path": {"app": "LocalServiceApp", "tool": "get_service_detail"}},
            "causal_parents": [], "description": "A planned service is currently unavailable.",
        })
    if not events:
        return {"valid": False, "reason": "missing_itinerary_p1_event_scope"}
    dag_effect_check = _verify_itinerary_dag_dynamic_effects(
        source, scenario, target_scenario, events,
    )
    if not dag_effect_check["valid"]:
        return dag_effect_check
    impacts = [
        {"event_id": event["event_id"], "invalidates_or_changes_decision": True,
         "public_observation_path": event["observability"]["public_observation_path"],
         "constraint_delta": {"app": "LocalServiceApp", "field": "service.open_status", "before": "available", "after": "unavailable"},
         "ablation": {"without_event_place_ids": p0_ids, "with_event_place_ids": target_ids, "decision_changed": True}}
        for event in events
    ]
    return {
        "valid": True, "base_task_type": "itinerary", "events": events,
        "baseline_solution": _itinerary_solution_ref(baseline), "post_event_solution": _itinerary_solution_ref(post),
        "post_event_solver_input": {"scenario": target_scenario, "unavailable_place_ids": old_ids},
        "constraint_states": {"initial": {"effective_constraints": deepcopy(baseline.get("constraints") or {}), "service_state": {old_id: "available" for old_id in old_ids}},
                              "post_event": {"effective_constraints": deepcopy(post.get("constraints") or {}), "service_state": {old_id: "unavailable" for old_id in old_ids}}},
        "target_selection": selection,
        "impact": impacts[0], "event_impacts": impacts,
    }


def _verify_itinerary_dag_dynamic_effects(
    source: dict[str, Any], original_scenario: dict[str, Any],
    target_scenario: dict[str, Any], events: list[dict[str, Any]],
) -> dict[str, Any]:
    """Verify scoped C changes or service changes without rewriting executed nodes."""
    original_days = (original_scenario.get("construction_dag") or {}).get("days") or []
    target_days = (target_scenario.get("construction_dag") or {}).get("days") or []
    from .source_route_effects import verify_itinerary_routes
    route_check = verify_itinerary_routes(source, target_scenario, events)
    if not route_check["valid"]:
        return route_check
    if len(original_days) != len(target_days) or not original_days:
        return {"valid": False, "reason": "itinerary_dag_days_changed"}
    try:
        person_events = [event for event in events if event.get("state_field") == "participant.dietary"]
        from .source_route_effects import is_route_event
        service_events = [event for event in events if event.get("state_field") not in {"participant.dietary", "user.constraint_update"} and not is_route_event(event)]
        closed = _replay_service_unavailability(service_events)
        event_by_place = {place_id: datetime.fromisoformat(
            str(event["activation_time"]).replace("Z", "+00:00")) for event in service_events
            for place_id in _replay_service_unavailability([event])}
        context = source.get("time_context") or {}
        first_day = datetime.fromisoformat(
            str(context.get("instruction_time") or context.get("episode_start") or "").replace("Z", "+00:00")
        ).replace(hour=0, minute=0, second=0, microsecond=0)
        if first_day.tzinfo is None:
            raise ValueError("itinerary_first_day_not_timezone_aware")
    except (ValueError, KeyError, TypeError) as exc:
        return {"valid": False, "reason": f"itinerary_dag_replay_time_invalid:{exc}"}
    if len(event_by_place) != len(closed):
        return {"valid": False, "reason": "itinerary_duplicate_closure_scope"}

    def node_time(day_number: int, node: dict[str, Any]) -> datetime | None:
        clock = _clock_minutes(str(node.get("start") or ""))
        if clock is None:
            return None
        return first_day + timedelta(days=day_number - 1, minutes=clock)

    def closures_at(day_number, node):
        use = node_time(day_number, node)
        if use is None:
            raise ValueError("itinerary_slot_use_time_missing")
        return set(_replay_service_unavailability(service_events, at_time=use))

    used_closures: set[str] = set()
    route_causes = []
    from .person_effects import people_for_use, source_people, dietary_places, requirement_application
    gt = source.get("gt") or {}
    people = source_people(gt)
    places = {}
    for pool in (gt.get("itinerary_dynamic_candidate_pools") or {}).values():
        for place in pool.get("candidate_pool") or []:
            places[str(place.get("place_id") or "")] = place
    for menu in gt.get("menus") or []:
        for collection in ("required_slots", "optional_slots"):
            for slot in menu.get(collection) or []:
                for place in slot.get("candidates") or []:
                    places[str(place.get("place_id") or "")] = place
    node_ids = {str(node.get("node_id")) for day in original_days
                for node in day.get("timeline") or [] if node.get("block_kind") == "poi_activity"}
    try:
        for event in person_events:
            application = requirement_application(event)
            if application is None or not set(application["slot_ids"]) <= node_ids:
                raise ValueError("person_requirement_unknown_or_missing_slot")
            start = datetime.fromisoformat(application["start_time"].replace("Z", "+00:00"))
            end = datetime.fromisoformat(application["end_time"].replace("Z", "+00:00"))
            for day in original_days:
                for node in day.get("timeline") or []:
                    if str(node.get("node_id")) not in application["slot_ids"]:
                        continue
                    use = node_time(day["day"], node)
                    if use is None or not start <= use < end:
                        raise ValueError("person_requirement_window_misses_slot")
                    # Validate identity and occurrence even if the target node
                    # is unchanged: a message cannot retroactively change C.
                    people_for_use(people, [event], slot_id=str(node["node_id"]), use_time=use)
    except ValueError as exc:
        return {"valid": False, "reason": str(exc)}
    for original_day, target_day in zip(original_days, target_days):
        day_number = original_day.get("day")
        if type(day_number) is not int or day_number < 1 or target_day.get("day") != day_number:
            return {"valid": False, "reason": "itinerary_dag_day_identity_changed"}
        original_nodes = original_day.get("timeline") or []
        target_nodes = target_day.get("timeline") or []
        if len(original_nodes) != len(target_nodes):
            return {"valid": False, "reason": "itinerary_dag_node_count_changed"}
        changed_poi_events: dict[int, datetime] = {}
        for index, (before, after) in enumerate(zip(original_nodes, target_nodes)):
            if before.get("node_id") != after.get("node_id"):
                return {"valid": False, "reason": "itinerary_dag_node_identity_changed"}
            requirement_cause = None
            if before.get("block_kind") == "poi_activity" and (gt.get("scenario") or {}).get("public_requirements"):
                from .itinerary_constraint_effects import slot_requirement, matches_requirement
                try:
                    use_at = node_time(day_number, after)
                    if use_at is None:
                        raise ValueError("itinerary_slot_use_time_missing")
                    requirement, contributing = slot_requirement(source, before, events, use_at)
                    if requirement is not None:
                        kwargs = dict(source=source, timeline=target_nodes, node_index=index,
                                      events=events, use_time=use_at)
                        new_place = places.get(str(after.get("place_id")))
                        old_place = places.get(str(before.get("place_id")))
                        if new_place is None or old_place is None:
                            raise ValueError("itinerary_requirement_place_fact_missing")
                        weekday = int(target_day.get("weekday_index") or 0)
                        if not matches_requirement(new_place, requirement, weekday, **kwargs):
                            raise ValueError("itinerary_p1_violates_effective_requirement")
                        if contributing and not matches_requirement(old_place, requirement, weekday, **kwargs):
                            requirement_cause = max(datetime.fromisoformat(e["activation_time"].replace("Z", "+00:00")) for e in contributing)
                except (ValueError, KeyError, TypeError) as exc:
                    return {"valid": False, "reason": str(exc)}
            if before.get("block_kind") == "poi_activity" and person_events:
                use_at = node_time(day_number, after)
                try:
                    if use_at is None:
                        raise ValueError("itinerary_slot_use_time_missing")
                    updated = people_for_use(people, person_events,
                        slot_id=str(after.get("node_id")), use_time=use_at)
                    if updated != people:
                        place = places.get(str(after.get("place_id") or ""))
                        if place is None:
                            raise ValueError("itinerary_dietary_place_fact_missing")
                        if not dietary_places(updated, [place]):
                            raise ValueError("itinerary_p1_violates_scoped_requirement")
                except ValueError as exc:
                    return {"valid": False, "reason": str(exc)}
            # A recalculated clock is not a new destination decision. Only a
            # changed POI needs the slot-specific replacement cause below.
            if (before.get("block_kind") == "poi_activity"
                    and before.get("place_id") != after.get("place_id")):
                old_id = str(before.get("place_id") or "")
                at = event_by_place.get(old_id)
                use_at = node_time(day_number, before)
                if use_at is not None and old_id not in closures_at(day_number, before):
                    at = None
                if requirement_cause is not None:
                    at = requirement_cause
                if person_events and use_at is not None:
                    try:
                        updated = people_for_use(people, person_events,
                            slot_id=str(before.get("node_id")), use_time=use_at)
                        if updated != people:
                            old_place = places.get(old_id)
                            new_place = places.get(str(after.get("place_id") or ""))
                            if old_place is None or new_place is None:
                                raise ValueError("itinerary_dietary_place_fact_missing")
                            if not dietary_places(updated, [new_place]):
                                raise ValueError("itinerary_p1_violates_scoped_requirement")
                            if not dietary_places(updated, [old_place]):
                                applicable = [event for event in person_events
                                    if str(before.get("node_id")) in requirement_application(event)["slot_ids"]]
                                at = max(datetime.fromisoformat(event["activation_time"].replace("Z", "+00:00"))
                                         for event in applicable)
                    except ValueError as exc:
                        return {"valid": False, "reason": str(exc)}
                if at is None:
                    from .source_route_effects import itinerary_slot_route_cause
                    cause = itinerary_slot_route_cause(source, day_number, original_nodes, index, events)
                    if cause is not None:
                        at = datetime.fromisoformat(cause["activation_time"])
                        route_causes.append(cause)
                if at is None or use_at is None or at >= use_at:
                    return {"valid": False, "reason": "itinerary_changed_slot_not_preceded_by_event"}
                if node_time(day_number, after) is None or at >= node_time(day_number, after):
                    return {"valid": False, "reason": "itinerary_changed_slot_not_preceded_by_event"}
                if str(after.get("place_id") or "") in closures_at(day_number, after):
                    return {"valid": False, "reason": "itinerary_p1_uses_closed_service"}
                changed_poi_events[index] = at
                if old_id in closures_at(day_number, before):
                    used_closures.add(old_id)
            elif before.get("block_kind") == "poi_activity" and str(after.get("place_id") or "") in closures_at(day_number, after):
                at = event_by_place[str(after["place_id"])]
                use_at = node_time(day_number, after)
                if use_at is None or use_at >= at:
                    return {"valid": False, "reason": "itinerary_p1_retains_closed_service"}
        for index, (before, after) in enumerate(zip(original_nodes, target_nodes)):
            if before == after:
                continue
            kind = before.get("block_kind")
            if kind == "poi_activity" and before.get("place_id") != after.get("place_id"):
                continue  # Its cause and execution boundary were checked above.
            calculated = {"start", "end", "occupied_time_boundaries", "local_completion"}
            clock_only = ({k: v for k, v in before.items() if k not in calculated}
                          == {k: v for k, v in after.items() if k not in calculated})
            if clock_only and kind in {"poi_activity", "personal_activity", "transit"}:
                # Recomputed downstream timings may follow a POI change; they
                # do not each require their own public permission message.
                # The already executed prefix remains immutable.
                use_at = node_time(day_number, before)
                target_use_at = node_time(day_number, after)
                # Recompute retained future days too, without turning inherited
                # route truncation into an extra destination-change requirement.
                causes = [datetime.fromisoformat(e['activation_time'].replace('Z', '+00:00')) for e in events]
                if (causes and use_at is not None and target_use_at is not None
                        and min(causes) < min(use_at, target_use_at)):
                    continue
                return {"valid": False, "reason": "itinerary_schedule_changed_after_execution"}
            if before.get("block_kind") != "transit":
                return {"valid": False, "reason": "itinerary_non_slot_history_changed"}
            nearby = [at for changed_index, at in changed_poi_events.items()
                      if changed_index == index - 1 or changed_index == index + 1]
            use_at = node_time(day_number, before)
            target_use_at = node_time(day_number, after)
            if (not nearby or use_at is None or target_use_at is None
                    or any(at >= min(use_at, target_use_at) for at in nearby)):
                return {"valid": False, "reason": "itinerary_transit_changed_after_execution"}
    from .service_opening import is_opening
    if any(not (used_closures & set(_replay_service_unavailability([event])))
           for event in service_events if not is_opening(event)):
        return {"valid": False, "reason": "itinerary_closure_does_not_explain_changed_slot"}
    return {"valid": True, **({"route_slot_causes": route_causes} if route_causes else {})}


def _check_itinerary_p1_c1(
    construction_dag: dict[str, Any], selected: dict[str, dict[str, Any]],
    route_entries: list[dict[str, Any]], character: dict[str, Any], menus: list[dict[str, Any]],
    *, check_routes: bool = True, source=None, events=(),
) -> dict[str, Any]:
    """Verify selected POIs fit their frozen opening and route time windows."""
    by_place: dict[str, dict[str, Any]] = {}
    for menu in menus:
        for collection in ("required_slots", "optional_slots"):
            for slot in menu.get(collection, []) or []:
                for candidate in slot.get("candidates", []) or []:
                    if isinstance(candidate, dict) and candidate.get("place_id"):
                        by_place[str(candidate["place_id"])] = candidate
    by_place.update({str(value.get("place_id") or ""): value for value in selected.values()})
    budget_daily = character.get("budget_daily")
    try:
        budget_daily = float(budget_daily) if budget_daily is not None else None
    except (TypeError, ValueError):
        budget_daily = None
    for day in construction_dag.get("days", []) or []:
        weekday_index = int(day.get("weekday_index") or 0)
        timeline = day.get("timeline", []) or []
        day_cost = 0.0
        for node in timeline:
            slot_id = str(node.get("node_id") or "")
            candidate = selected.get(slot_id)
            cost_candidate = candidate or by_place.get(str(node.get("place_id") or ""), {})
            price = cost_candidate.get("price_range") or {}
            maximum = price.get("maximum") if isinstance(price, dict) else None
            if maximum is not None:
                try:
                    day_cost += float(maximum)
                except (TypeError, ValueError):
                    pass
            if not candidate:
                continue
            intervals = candidate.get("opening_intervals")
            if not intervals and isinstance(candidate.get("weekly_opening_intervals"), dict):
                intervals = candidate["weekly_opening_intervals"].get(str(weekday_index), [])
            if source is not None:
                from .service_opening import opening_windows
                zero = datetime.fromisoformat(source['time_context']['instruction_time'].replace('Z', '+00:00')).replace(
                    hour=0, minute=0, second=0, microsecond=0) + timedelta(days=day['day'] - 1)
                intervals = [(a / 60, b / 60) for a, b in opening_windows(candidate['place_id'],
                    [(a * 60, b * 60) for a, b in (intervals or [])], events, zero)]
            if intervals:
                start = _clock_minutes(str(node.get("start") or ""))
                end = _clock_minutes(str(node.get("end") or ""))
                if start is None or end is None or not any(
                    int(pair[0]) <= start and end <= int(pair[1])
                    for pair in intervals if isinstance(pair, (list, tuple)) and len(pair) == 2
                ):
                    return {"valid": False, "reason": "fixed_itinerary_p1_closed_at_slot_time"}
        for node in timeline:
            if not check_routes:
                break
            if node.get("block_kind") != "transit":
                continue
            origin = str(node.get("from_place_id") or "")
            destination = str(node.get("to_place_id") or "")
            if not origin or not destination or origin == destination:
                continue
            capacity = _clock_interval_minutes(str(node.get("start") or ""), str(node.get("end") or ""))
            matches = [
                entry for entry in route_entries
                if str(entry.get("origin_place_id") or "") == origin
                and str(entry.get("dest_place_id") or "") == destination
                and str(entry.get("mode") or "").upper() == str(node.get("mode") or "").upper()
                and isinstance(entry.get("route"), dict)
                and entry["route"].get("available") is not False
            ]
            if not matches:
                return {"valid": False, "reason": "fixed_itinerary_p1_route_missing"}
            durations = [
                int((entry.get("route") or {}).get("duration_s") or 0)
                for entry in matches if int((entry.get("route") or {}).get("duration_s") or 0) > 0
            ]
            if capacity is None or not durations or min(durations) > round(capacity * 60):
                return {"valid": False, "reason": "fixed_itinerary_p1_route_exceeds_time_window"}
        if budget_daily is not None and day_cost > budget_daily:
            return {"valid": False, "reason": "fixed_itinerary_p1_budget_exceeded"}
    return {"valid": True}


def _clock_minutes(value: str) -> int | None:
    raw = value.rsplit(" ", 1)[-1]
    try:
        from task_module.task_types.itinerary.clock_precision import clock_minutes
        return clock_minutes(raw)
    except (TypeError, ValueError):
        return None


def _clock_interval_minutes(start: str, end: str) -> int | None:
    from task_module.task_types.itinerary.clock_precision import clock_seconds
    try:
        start_s = clock_seconds(start.rsplit(" ", 1)[-1])
        end_s = clock_seconds(end.rsplit(" ", 1)[-1])
    except (TypeError, ValueError):
        return None
    seconds = end_s - start_s if end_s >= start_s else end_s + 86400 - start_s
    return seconds // 60 if seconds % 60 == 0 else seconds / 60


def _region_transition(
    source: dict[str, Any], family_id: str, rng: random.Random,
    direction_agent: Any | None = None, *, target_only: bool = False,
) -> dict[str, Any]:
    """Keep private regional rules fixed while a public service state changes."""
    sandbox = source.get("gt") if isinstance(source.get("gt"), dict) else {}
    constraints = deepcopy(sandbox.get("constraints") or [])
    dynamic_graph = sandbox.get("dynamic_source_graph")
    if not isinstance(dynamic_graph, dict):
        detail = str(sandbox.get("dynamic_source_graph_error") or "")
        return {"valid": False, "reason": detail or "missing_region_frozen_dynamic_source_graph"}
    if dynamic_graph.get("asset_scope") != "frozen_active_city_version_route_cache":
        return {"valid": False, "reason": "invalid_region_dynamic_source_graph_scope"}
    main_pois = deepcopy(dynamic_graph.get("main_pois") or [])
    distractors = deepcopy(dynamic_graph.get("distractors") or [])
    route_data = deepcopy(dynamic_graph.get("route_data") or {})
    character = deepcopy(sandbox.get("character") or {})
    if not constraints or len(main_pois) < 2 or not character:
        return {"valid": False, "reason": "missing_region_dynamic_source_context"}
    baseline = deepcopy(sandbox) if target_only else solve_region_plan(constraints, main_pois, distractors, route_data, character)
    p0_ids = _region_place_ids(baseline)
    if not p0_ids:
        return {"valid": False, "reason": "missing_static_region_p0_identity"}
    if not target_only and not baseline.get("expected_feasible"):
        return {"valid": False, "reason": "static_solver_did_not_prove_region_p0"}
    p0_place = next((item for item in main_pois if str(item.get("place_id") or "") == p0_ids[0]), None)
    from .region_constraints import matching_places
    if not p0_place:
        return {"valid": False, "reason": "region_p0_missing_from_frozen_candidates"}
    if not target_only and not matching_places(source, [p0_place]):
        return {"valid": False, "reason": "region_original_p0_does_not_satisfy_source_C"}
    # Legacy fixtures retain their plan-shaped candidates. Production replay
    # below selects directly from R+, not from C0's already feasible plans.
    p1_candidates = [
        deepcopy(target) for target in baseline.get("acceptable_plans", []) or []
        if isinstance(target, dict)
        and [str(place_id) for place_id in target.get("selected_place_ids", []) or []]
        and [str(place_id) for place_id in target.get("selected_place_ids", []) or []] != p0_ids
    ]
    direction_meta: dict[str, Any] = {}
    # Production Region sources carry the replay marker and must use the
    # confirmed complexity -> Agent direction -> frozen candidate filter path.
    # Legacy unit fixtures without that marker retain their historical target
    # selection so the contract tests remain focused on the solver.
    if sandbox.get("region_candidate_replay"):
        complexity = _target_complexity(source, rng)
        allowed = available_dimensions(main_pois)
        raw = source.get("p1_direction")
        if not isinstance(raw, dict) and direction_agent is not None:
            from .direction_payloads import single_place_direction_payload
            try:
                payload = single_place_direction_payload(source, p0_place, complexity)
            except (ValueError, OSError) as exc:
                return {'valid': False, 'reason': 'region_direction_input_unavailable', 'diagnostic': str(exc)}
            raw = direction_agent.choose(payload)
        if not isinstance(raw, dict):
            return {"valid": False, "reason": "region_p1_direction_unavailable"}
        dimensions = validate_direction(raw, allowed=allowed)
        filtered = filter_candidates(
            [item for item in main_pois if str(item.get("place_id") or "") != p0_ids[0]],
            p0_place or {}, change_dimensions=dimensions,
        )
        p1_candidates = [
            {"selected_place_ids": [str(item["place_id"])]}
            for item in filtered if item.get("place_id")
        ]
        direction_meta = {
            "complexity": complexity, "available_dimensions": allowed,
            "change_dimensions": dimensions, "agent_output": deepcopy(raw),
        }
        if not p1_candidates:
            return {"valid": False, "reason": "no_region_p1_candidate_for_direction"}
    if not p1_candidates:
        return {"valid": False, "reason": "no_distinct_region_p1_candidate"}
    p1_candidates = _remaining_targets(source, p1_candidates,
                                      lambda p: {"place_ids": [str(v) for v in p["selected_place_ids"]]})
    if not p1_candidates:
        return {"valid": False, "reason": "region_p1_candidates_exhausted"}
    target = rng.choice(p1_candidates)
    p1_ids = [str(place_id) for place_id in target.get("selected_place_ids", []) or []]
    selection = {
        "selected_p1_place_ids": p1_ids,
        "selected_p1_identity": {"place_ids": p1_ids},
        "selection_source": "random_frozen_region_candidate_graph",
        "selection_mode": "random_fixed_before_constraint_delta",
        "candidate_count": len(p1_candidates), "fixed_before_delta": True,
        **direction_meta,
    }
    if target_only:
        return {"valid": True, "base_task_type": "region_aware",
                "baseline_solution": _region_solution_ref(baseline),
                "target_selection": selection,
                "constraint_states": {"initial": {
                    "cultural_constraints_preserved": True,
                    "service_state": {p0_ids[0]: "available"},
                }}}
    p0_public_scope = _service_public_scope(p0_place or {})
    if not p0_public_scope:
        return {"valid": False, "reason": "missing_public_service_identity"}
    post = solve_region_plan(
        constraints, main_pois, distractors, route_data, character,
        {"unavailable_place_ids": [p0_ids[0]]},
    )
    if not post.get("expected_feasible") or _region_place_ids(post) != p1_ids:
        return {"valid": False, "reason": "fixed_region_p1_not_selected_by_forward_solver"}
    context = source.get("time_context") if isinstance(source.get("time_context"), dict) else {}
    event_start = str(((baseline.get("expected_plan") or {}).get("events") or [{}])[0].get("start") or "")
    activation_time = _activation_before_clock_time(
        str(context.get("episode_start") or ""), event_start,
    )
    if not activation_time:
        return {"valid": False, "reason": "missing_absolute_episode_start"}
    event_id = f"{family_id}_service_state_001"
    event = {
        "event_id": event_id, "event_type": "service_availability_update", "app": "LocalServiceApp",
        "scope": {"type": "service", "id": p0_ids[0]}, "public_scope": p0_public_scope,
        "state_field": "service.open_status", "state_patch": {"open_status": "closed", "availability": "unavailable"},
        "activation": {"mode": "absolute", "time": activation_time}, "activation_time": activation_time,
        "observability": {"mode": "pull", "notify": False,
                          "public_observation_path": {"app": "LocalServiceApp", "tool": "get_service_detail"}},
        "causal_parents": [], "description": "A planned service is currently unavailable.",
    }
    return {
        "valid": True, "base_task_type": "region_aware", "events": [event],
        "baseline_solution": _region_solution_ref(baseline), "post_event_solution": _region_solution_ref(post),
        "post_event_solver_input": {"unavailable_place_ids": [p0_ids[0]]},
        "constraint_states": {"initial": {"cultural_constraints_preserved": True, "service_state": {p0_ids[0]: "available"}},
                              "post_event": {"cultural_constraints_preserved": True, "service_state": {p0_ids[0]: "unavailable"}}},
        "target_selection": selection,
        "impact": {"event_id": event_id, "invalidates_or_changes_decision": True,
                   "public_observation_path": event["observability"]["public_observation_path"],
                   "constraint_delta": {"app": "LocalServiceApp", "field": "service.open_status", "before": "available", "after": "unavailable"},
                   "ablation": {"without_event_place_ids": p0_ids, "with_event_place_ids": _region_place_ids(post), "decision_changed": True}},
    }


def _multi_entity_constraint_updates(participants: list[dict[str, Any]], venue: dict[str, Any]) -> list[dict[str, Any]]:
    """Return legal participant-owned deltas that can make one real P1 viable.

    Static multi-entity construction deliberately creates visible distractor
    mismatches. Dynamic may change an explicitly mutable participant state,
    but never venue identity, Map data, party membership, or the meeting goal.
    """
    options: list[dict[str, Any]] = []
    offered_dietary = {str(value) for value in venue.get("dietary_options", []) or []}
    dietary_updates = [
        {"character_id": str(person.get("character_id") or ""), "dietary": "none"}
        for person in participants
        if str(person.get("dietary") or "") not in {"", "none"}
        and str(person.get("dietary") or "") not in offered_dietary
        and str(person.get("character_id") or "")
    ]
    if len(dietary_updates) == 1:
        participant = next(person for person in participants
                           if str(person.get("character_id") or "") == dietary_updates[0]["character_id"])
        options.append({
            "participant_updates": dietary_updates,
            "scope": {"type": "participant", "id": dietary_updates[0]["character_id"]},
            "public_scope": {"type": "participant", "id": dietary_updates[0]["character_id"]},
            "state_field": "participant.dietary",
            "before": str(participant.get("dietary") or ""),
            "after": "none",
            "state_patch": {
                "from_name": str(participant.get("name") or dietary_updates[0]["character_id"]),
                "content": "I no longer need a special dietary option for tonight's meeting.",
                "participant_updates": dietary_updates,
            },
            "description": "A participant provides an updated dietary requirement for the meeting.",
        })

    return options


def _apply_participant_updates(participants: list[dict[str, Any]], updates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    cloned = deepcopy(participants)
    by_id = {str(person.get("character_id") or ""): person for person in cloned}
    for update in updates:
        participant = by_id.get(str(update.get("character_id") or ""))
        if not participant:
            continue
        for field in ("dietary", "budget", "available_from", "must_leave_by"):
            if field in update:
                participant[field] = update[field]
    return cloned


def _participant_state(participants: list[dict[str, Any]]) -> dict[str, dict[str, str]]:
    return {
        str(person.get("character_id") or ""): {
            field: str(person.get(field) or "")
            for field in ("budget", "dietary", "available_from", "must_leave_by")
        }
        for person in participants if str(person.get("character_id") or "")
    }


def _solution_ref(result: dict[str, Any], place_id: str) -> dict[str, Any]:
    return {
        "solver": "deterministic_multi_entity_constraint_graph.v3",
        "place_id": place_id,
        "expected_feasible": bool(result.get("expected_feasible")),
        "constraints": deepcopy(result.get("constraints") or {}),
    }


def _itinerary_dag_place_ids(dag, replacements=None):
    """Project activity choices in node order, replacing by slot, never POI ID."""
    replacements = replacements or {}
    return [str((replacements.get(str(node.get('node_id') or node.get('slot_id') or ''))
                 or node)['place_id'])
            for day in dag.get('days', [])
            for node in day.get('timeline', [])
            if node.get('block_kind') == 'poi_activity' and node.get('place_id')]


def _itinerary_place_ids(result: dict[str, Any]) -> list[str]:
    """Return identities of selectable POI activity slots only.

    An itinerary DAG also contains fixed places (arrival/departure, hotel),
    personal blocks and transit endpoints.  Those are part of the plan proof,
    but are not P1 choices.  Dynamic itinerary identity must therefore project
    only ``poi_activity`` nodes, in DAG order, preserving repeated selections
    when distinct slots intentionally use the same POI.
    """
    days = (result.get("correct_itinerary") or {}).get("days", [])
    ids: list[str] = []
    for day in days:
        if not isinstance(day, dict):
            continue
        # Static artifacts use ``events``; projected/Dynamic DAGs may use
        # ``timeline``.  Both carry the same block_kind contract.
        nodes = day.get("events")
        if nodes is None:
            nodes = day.get("timeline")
        for event in nodes or []:
            if not isinstance(event, dict):
                continue
            kind = str(event.get("block_kind") or event.get("event_type") or "").lower()
            # Legacy menu-solver choices have slot_id/is_fixed, not block_kind.
            selectable = kind == "poi_activity" or (
                not event.get('block_kind') and event.get('slot_id')
                and event.get('is_fixed') is False)
            if selectable and event.get("place_id"):
                ids.append(str(event["place_id"]))
    return ids


def _itinerary_event_place_id(result: dict[str, Any], slot_id: str) -> str:
    days = (result.get("correct_itinerary") or {}).get("days", [])
    for day in days:
        for event in day.get("events", []) if isinstance(day, dict) else []:
            if isinstance(event, dict) and event.get("slot_id") == slot_id:
                return str(event.get("place_id") or "")
    return ""


def _itinerary_candidate_by_id(menus: list[dict[str, Any]], place_id: str) -> dict[str, Any] | None:
    """Find the static public service identity selected for an itinerary slot."""
    for menu in menus:
        if not isinstance(menu, dict):
            continue
        for collection in ("required_slots", "optional_slots"):
            for slot in menu.get(collection, []) or []:
                if not isinstance(slot, dict):
                    continue
                for candidate in slot.get("candidates", []) or []:
                    if isinstance(candidate, dict) and str(candidate.get("place_id") or "") == place_id:
                        return candidate
    return None


def _service_public_scope(service: dict[str, Any]) -> dict[str, Any]:
    """Build the App-visible identity required for a LocalService state event."""
    name = str(service.get("name") or "").strip()
    location = service.get("location")
    if not name or not isinstance(location, dict):
        return {}
    try:
        lat = float(location.get("lat"))
        lng = float(location.get("lng"))
    except (TypeError, ValueError):
        return {}
    return {"type": "service", "name": name, "location": {"lat": lat, "lng": lng}}


def _itinerary_solution_ref(result: dict[str, Any]) -> dict[str, Any]:
    return {
        "solver": "deterministic_temporal_graph_solver.v2",
        "place_ids": _itinerary_place_ids(result),
        "expected_feasible": bool(result.get("expected_feasible")),
        "constraints": deepcopy(result.get("constraints") or {}),
    }


def _region_place_ids(result: dict[str, Any]) -> list[str]:
    if 'region_decision' in result:
        target = (result.get('stage3_private_evidence') or {}).get('target') or {}
        accepted = (result.get('region_decision') or {}).get('accepted_options') or []
        if target.get('place_id') and any(
                row.get('name') == target.get('name') and row.get('location') == target.get('location')
                for row in accepted):
            return [str(target['place_id'])]
        return []
    return [str(place_id) for place_id in (result.get("expected_plan") or {}).get("selected_place_ids", []) or []]


def _region_solution_ref(result: dict[str, Any]) -> dict[str, Any]:
    return {
        "solver": "wikivoyage_verified_region_solver.v2",
        "place_ids": _region_place_ids(result),
        "expected_feasible": bool(result.get("expected_feasible")),
        "cultural_requirements": deepcopy(result.get("cultural_requirements") or {}),
    }


def _safety_selected_place_id(result: dict[str, Any], risky_target: dict[str, Any]) -> str:
    """Return the deterministic Safety decision identity under the given state."""
    counterfactual = result.get("counterfactual") if isinstance(result.get("counterfactual"), dict) else {}
    if result.get("original_plan_safe"):
        return str((counterfactual.get("without_static_risk") or {}).get("place_id") or risky_target.get("place_id") or "")
    return str((counterfactual.get("with_static_risk") or {}).get("place_id") or "")


def _safety_solution_ref(result: dict[str, Any], place_id: str) -> dict[str, Any]:
    return {
        "solver": "deterministic_safety_causal_solver.v2",
        "recommendation": str((result.get("expected_plan") or {}).get("recommendation") or ""),
        "place_id": str(place_id or ""),
        "expected_feasible": bool(result.get("safe_plan_feasible") or result.get("original_plan_safe")),
        "constraints": deepcopy(result.get("constraints") or {}),
    }


def _route_candidates(
    sandbox: dict[str, Any], *, unavailable_leg_modes: list[dict[str, str]] | None = None,
    effective_constraints: dict[str, Any] | None = None,
    delay_seconds_by_route: dict[str, int] | None = None,
) -> list[dict[str, Any]]:
    """Re-solve an ordered route task from its frozen public route records."""
    core = sandbox.get("core_places") or []
    if not isinstance(core, list):
        return []
    origin = next((item for item in core if isinstance(item, dict) and item.get("role") == "origin"), {})
    destination = next((item for item in core if isinstance(item, dict) and item.get("role") == "destination"), {})
    waypoints = sorted(
        (item for item in core if isinstance(item, dict) and item.get("role") == "waypoint"),
        key=lambda item: int(item.get("sequence") or 0),
    )
    chain = [origin, *waypoints, destination]
    if len(chain) < 2 or any(not item.get("place_id") for item in chain):
        return []
    unavailable = {
        (str(item.get("origin_place_id") or ""), str(item.get("dest_place_id") or ""), str(item.get("mode") or ""))
        for item in unavailable_leg_modes or []
    }
    # Dynamic construction reads the immutable world-level route cache view
    # materialized by SourceLoader.  ``all_routes_in_task`` remains a legacy
    # static-task projection and is retained only as a fixture/backward-
    # compatibility fallback for older unit sources.
    dynamic_graph = sandbox.get("dynamic_route_graph")
    if isinstance(dynamic_graph, dict) and "route_records" in dynamic_graph:
        all_routes = dynamic_graph.get("route_records") or []
    else:
        # Older unit fixtures may not have a bound world graph yet.
        all_routes = sandbox.get("all_routes_in_task") or []
    choices: list[list[dict[str, Any]]] = []
    for leg_index, (left, right) in enumerate(zip(chain, chain[1:])):
        leg_routes = []
        for record in all_routes:
            if not isinstance(record, dict) or record.get("origin_place_id") != left.get("place_id") or record.get("dest_place_id") != right.get("place_id"):
                continue
            route = record.get("route") if isinstance(record.get("route"), dict) else {}
            mode = str(record.get("mode") or "")
            key = (str(left.get("place_id") or ""), str(right.get("place_id") or ""), mode)
            if key in unavailable or route.get("available") is False or not record.get("route_id"):
                continue
            duration = route.get("duration_s")
            walking = route.get("walking_distance_m", 0)
            if not isinstance(duration, (int, float)) or duration <= 0:
                continue
            leg_routes.append({
                "route_id": str(record["route_id"]), "mode": mode,
                "duration_s": int(duration), "walking_m": int(walking or 0),
                "origin_place_id": str(left["place_id"]), "dest_place_id": str(right["place_id"]),
                "origin_name": str(left.get("name") or record.get("origin_name") or ""),
                "dest_name": str(right.get("name") or record.get("dest_name") or ""),
                "dwell_min": int(right.get("dwell_min") or 0) if leg_index < len(chain) - 2 else 0,
            })
        if not leg_routes:
            return []
        choices.append(leg_routes)
    constraints = (effective_constraints if effective_constraints is not None else
                   sandbox.get("constraints") if isinstance(sandbox.get("constraints"), dict) else {})
    forbidden = {str(mode) for mode in constraints.get("forbidden_modes", []) or []}
    max_walking = constraints.get("max_walking_distance_m")
    time_budget = constraints.get("time_budget_min")
    dwell = sum(int(item.get("dwell_min") or 0) for item in waypoints)
    candidates: list[dict[str, Any]] = []
    for legs in product(*choices):
        if any(leg["mode"] in forbidden for leg in legs):
            continue
        travel_s = sum(leg["duration_s"] + int((delay_seconds_by_route or {}).get(leg["route_id"], 0)) for leg in legs)
        walking_m = sum(leg["walking_m"] for leg in legs)
        total_seconds = travel_s + dwell * 60
        # A 23-minute limit is 1380 seconds, not an invitation to truncate
        # a 23m02s route to 23 minutes.  Keep the exact cached route seconds
        # for feasibility and derive whole minutes only for user updates.
        minimum_whole_minutes = (total_seconds + 59) // 60
        if isinstance(max_walking, (int, float)) and walking_m > max_walking:
            continue
        if isinstance(time_budget, (int, float)) and total_seconds > time_budget * 60:
            continue
        candidates.append({"route_ids": [leg["route_id"] for leg in legs], "legs": list(legs),
                           "total_duration_seconds": int(total_seconds),
                           "total_duration_min": int(minimum_whole_minutes),
                           "total_walking_m": int(walking_m)})
    candidates.sort(key=lambda item: (item["total_duration_seconds"], item["total_walking_m"], item["route_ids"]))
    return candidates


def _solve_route_boolean(
    sandbox: dict[str, Any], *, effective_constraints: dict[str, Any] | None = None,
    unavailable_leg_modes: list[dict[str, str]] | None = None,
    delay_seconds_by_route: dict[str, int] | None = None,
) -> dict[str, Any]:
    """Compute a Boolean Route GT from immutable routes and current effective C."""
    candidates = _route_candidates(
        sandbox, effective_constraints=effective_constraints,
        unavailable_leg_modes=unavailable_leg_modes,
        delay_seconds_by_route=delay_seconds_by_route,
    )
    if candidates:
        return _route_solution_ref(candidates[0])
    return _route_solution_ref({})


def _route_solution_ref(candidate: dict[str, Any]) -> dict[str, Any]:
    return {
        "solver": "deterministic_frozen_route_subgraph_solver.v1",
        "route_ids": list(candidate.get("route_ids") or []),
        "expected_feasible": bool(candidate.get("route_ids")),
        "total_duration_seconds": candidate.get("total_duration_seconds"),
        "total_duration_min": candidate.get("total_duration_min"),
        "total_walking_m": candidate.get("total_walking_m"),
    }


def _select_distinct_service_target(result: dict[str, Any], p0_service_id: str) -> dict[str, Any]:
    """Select P1 before deriving C1; never read a persisted plan catalog."""
    for plan in result.get("acceptable_plans", []) or []:
        if isinstance(plan, dict) and str(plan.get("restaurant_service_id") or "") != p0_service_id:
            return deepcopy(plan)
    return {}


def _activation_before_service_use(episode_start: str, p0_place_id: str,
                                   baseline: dict[str, Any]) -> str:
    """Choose a fixed time strictly after T0 and before P0 uses its service."""
    try:
        start = datetime.fromisoformat(episode_start.replace("Z", "+00:00"))
    except ValueError:
        return ""
    p0_plan = next((
        plan for plan in baseline.get("acceptable_plans", []) or []
        if isinstance(plan, dict) and str(plan.get("place_id") or "") == p0_place_id
    ), {})
    try:
        hour, minute = str(p0_plan.get("meeting_start") or "").split(":", 1)
        use_time = start.replace(hour=int(hour), minute=int(minute), second=0, microsecond=0)
    except (TypeError, ValueError):
        return ""
    if use_time <= start + timedelta(minutes=2):
        return ""
    available = use_time - start
    return (start + min(timedelta(minutes=30), available / 2)).isoformat()


def _activation_before_timestamp(episode_start: str, deadline: str) -> str:
    """Return a fixed checkpoint strictly between T0 and a later event."""
    try:
        start = datetime.fromisoformat(episode_start.replace("Z", "+00:00"))
        end = datetime.fromisoformat(deadline.replace("Z", "+00:00"))
    except ValueError:
        return ""
    if end <= start + timedelta(seconds=2):
        return ""
    return (start + (end - start) / 2).isoformat()


def _activation_after_initial_plan(episode_start: str) -> str:
    """Return a fixed T1 after P0 submission and before the planned visit."""
    try:
        start = datetime.fromisoformat(episode_start.replace("Z", "+00:00"))
    except ValueError:
        return ""
    return (start + timedelta(minutes=30)).isoformat()


def _activation_before_clock_time(episode_start: str, clock_time: str) -> str:
    """Choose T1 from the planned resource-use clock rather than a fixed offset."""
    try:
        start = datetime.fromisoformat(episode_start.replace("Z", "+00:00"))
        hour, minute = str(clock_time).split(":", 1)
        use_time = start.replace(hour=int(hour), minute=int(minute), second=0, microsecond=0)
        if use_time <= start:
            use_time += timedelta(days=1)
    except (TypeError, ValueError):
        return ""
    if use_time <= start + timedelta(seconds=2):
        return ""
    return (start + (use_time - start) / 2).isoformat()


def _itinerary_place_start(result: dict[str, Any], place_id: str) -> str:
    itinerary = result.get("correct_itinerary") or {}
    for day in itinerary.get("days", []) or []:
        for event in day.get("events", []) or []:
            if str(event.get("place_id") or "") == place_id:
                return str(event.get("start") or "")
    return ""


def _activation_before_route_leg(episode_start: str, route: dict[str, Any], leg_index: int) -> str:
    """Place a disruption after P0 but before the affected route leg starts."""
    try:
        start = datetime.fromisoformat(episode_start.replace("Z", "+00:00"))
    except ValueError:
        return ""
    elapsed_seconds = 0
    for leg in (route.get("legs") or [])[:leg_index]:
        elapsed_seconds += int(leg.get("duration_s") or 0)
        elapsed_seconds += int(leg.get("dwell_min") or 0) * 60
    # A first-leg disruption has no valid post-submission/pre-use interval.
    # Do not invent one through a fixed offset.
    if elapsed_seconds <= 0:
        return ""
    use_time = start + timedelta(seconds=elapsed_seconds)
    if use_time <= start + timedelta(seconds=2):
        return ""
    return (start + (use_time - start) / 2).isoformat()
