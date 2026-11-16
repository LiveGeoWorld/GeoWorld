"""Verify an Agent-authored Dynamic chain against one already fixed P1."""

from __future__ import annotations

from copy import deepcopy
from typing import Any

from task_module.task_types.itinerary.solver import solve_itinerary
from task_module.task_types.multi_entity.solver import solve_coordination
from task_module.task_types.region_aware.solver import solve_region_plan
from task_module.task_types.safety_planning.solver import solve_safety_plan

from .event_author_agent import DynamicEventAuthorAgent, materialize_authored_chain
from .source_route_effects import is_route_event, project_source, frozen_routes
from .transition_builder import (
    _finalize_fixed_target_transition, _itinerary_solution_ref,
    _region_solution_ref, _replay_route_events, _replay_service_unavailability,
    _safety_selected_place_id, _safety_solution_ref, _solution_ref, _solve_route_boolean,
    _verify_itinerary_dag_dynamic_effects, _verify_multi_entity_dynamic_effects,
)


def _replayed_effect_snapshots(task_type: str, gt: dict[str, Any], events: list[dict[str, Any]], *, _active=False) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    """Capture each event's actual owned-state delta, not an asserted impact."""
    if not _active and any(event.get("end_time") for event in events):
        from shared.event_time import event_active_at
        snapshots = []
        for index, event in enumerate(events):
            at = event["activation_time"]
            active = [deepcopy(row) for row in events[:index + 1] if event_active_at(row, at)]
            snapshots.append(_replayed_effect_snapshots(task_type, gt, active, _active=True)[-1])
        return snapshots
    if task_type == "route_planning":
        snapshots = []
        previous = _replay_route_events(gt, [])
        for index in range(len(events)):
            current = _replay_route_events(gt, events[:index + 1])
            snapshots.append((previous, current))
            previous = current
        return snapshots
    from .person_effects import source_people, apply_person_event
    people = source_people(gt)
    from .constraint_effects import constraint_catalog, apply_constraint_event
    effective_gt = deepcopy(gt)
    state: dict[str, Any] = {
        "unavailable_place_ids": list((gt.get("scenario") or {}).get("unavailable_place_ids") or []),
        "participant_dietary": {str(person.get("character_id")): person.get("dietary")
                                 for person in people},
        "risk_status": "active",
        "user_constraints": constraint_catalog(gt),
    }
    if task_type == "safety_planning":
        state["risk_evidence"] = deepcopy(gt.get("risk_evidence") or [])
        state["risk_status"] = "active" if state["risk_evidence"] else "clear"
    snapshots = []
    route_prefix = []
    for event in events:
        previous = deepcopy(state)
        field = event.get("state_field")
        patch = event.get("state_patch") or {}
        scope = event.get("scope") or {}
        if is_route_event(event):
            route_prefix.append(event)
            state["route_state"] = _replay_route_events(gt, route_prefix)
        elif field == "user.constraint_update":
            effective_gt = apply_constraint_event(effective_gt, event)
            state["user_constraints"] = constraint_catalog(effective_gt)
        elif "effects" in event:
            from .spatial_replay import spatial_unavailable
            for place_id in spatial_unavailable(event):
                if place_id not in state["unavailable_place_ids"]:
                    state["unavailable_place_ids"].append(place_id)
        elif field == "service.open_status":
            from .service_opening import is_opening, validate_opening
            if is_opening(event):
                validate_opening(event)
                state.setdefault('temporary_openings', []).append({
                    'place_id': scope['id'], 'start': event['activation_time'], 'end': event['end_time']})
                snapshots.append((previous, deepcopy(state)))
                continue
            place_id = str(scope.get("id") or "")
            if not place_id or patch.get("open_status") != "closed" or patch.get("availability") != "unavailable":
                raise ValueError("invalid_service_effect")
            if place_id not in state["unavailable_place_ids"]:
                state["unavailable_place_ids"].append(place_id)
        elif field == "participant.dietary":
            from .person_effects import requirement_application
            application = requirement_application(event)
            if application is not None:
                state.setdefault("scoped_person_requirements", []).append({
                    "scope": deepcopy(event["scope"]), "application": application,
                    "updates": deepcopy(event["state_patch"]["participant_updates"])})
                snapshots.append((previous, deepcopy(state)))
                continue
            people = apply_person_event(people, event)
            state["participant_dietary"] = {
                str(person["character_id"]): person.get("dietary") for person in people
                if person.get("character_id")}
        elif task_type == "safety_planning" and field in {"weather.alert_status", "city_news.risk_status"}:
            from .safety_risk_replay import remaining_risks
            state["risk_evidence"] = remaining_risks(
                {**gt, "risk_evidence": state["risk_evidence"]}, [event])
            state["risk_status"] = "active" if state["risk_evidence"] else "clear"
        else:
            raise ValueError(f"unsupported_dynamic_effect_for_source:{field}")
        snapshots.append((previous, deepcopy(state)))
    return snapshots


def author_and_verify_transition(
    source: dict[str, Any], fixed_target: dict[str, Any], *, family_id: str,
    agent: DynamicEventAuthorAgent, relevant_prior_events: list[dict[str, Any]] | None = None,
    relevant_prior_protections: list[dict[str, Any]] | None = None,
    construction_feedback: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Call the event Agent once, then replay its chain; never fall back to templates."""
    if not fixed_target.get("valid"):
        return fixed_target
    if source.get('task_type') == 'region_aware' and fixed_target.get('stage') == 'region_target_c1_constructed':
        from .region_event_input import prepare_event_source
        fixed_target = deepcopy(fixed_target)
        fixed_target['ready_for_event_generation'] = True
        baseline = fixed_target['baseline_solution']
        baseline.setdefault('place_ids', [baseline['place_id']])
        source = prepare_event_source(source, fixed_target)
    if 'dynamic_pipeline_contract' in source:
        from .generation_contract import target_contract
        checked_target = target_contract(source, fixed_target)
        if not checked_target.get('valid'):
            return checked_target
    if (source.get('task_type') == 'safety_planning'
            and fixed_target.get('target_constraint_construction') and 'safety_choice' in source.get('gt', {})):
        from .safety_author_input import prepare_event_source
        source = prepare_event_source(source, fixed_target)
    from .constraint_effects import constraint_catalog
    from .author_facts import author_facts
    target_c = None
    if source.get('task_type') in {'multi_entity', 'safety_planning'} and fixed_target.get('target_constraint_construction'):
        target_c = deepcopy(fixed_target['target_constraint_construction'])
    if source.get('task_type') == 'region_aware' and fixed_target.get('target_constraint_construction'):
        target_c = deepcopy(fixed_target['target_constraint_construction'])
    elif source.get('task_type') == 'region_aware':
        from .region_author_input import target_conditions
        try:
            target_c = target_conditions(source, fixed_target)
        except (ValueError, StopIteration) as exc:
            return {'valid': False, 'reason': str(exc), 'failure_stage': 'target_constraint_construction'}
    if source.get('task_type') == 'itinerary':
        from .target_constraints import itinerary_target_constraints
        try:
            target_c = itinerary_target_constraints(source, fixed_target)
        except ValueError as exc:
            return {'valid': False, 'reason': str(exc), 'failure_stage': 'target_constraint_construction'}
    initial_facts, area_evidence = author_facts(source, fixed_target)
    payload = {
        "editable_constraints": constraint_catalog(source.get("gt") or {}),
        "request_identity": source.get("task_id"),
        "original_request": source.get("user_prompt", ""),
        "static_source_type": source.get("task_type", ""),
        "initial_constraints_and_facts": initial_facts,
        "initial_app_state": deepcopy(source.get("static_app_state") or {}),
        "time_context": deepcopy(source.get("time_context") or {}),
        "p0": deepcopy(fixed_target.get("baseline_solution") or {}),
        "fixed_p1": deepcopy(fixed_target.get("target_selection", {}).get("selected_p1_identity") or {}),
        "_private_coloring_records": deepcopy(relevant_prior_protections or []),
        "construction_feedback": deepcopy(construction_feedback or []),
        "frozen_area_evidence": area_evidence,
    }
    from .writer_constraints import event_contract
    selected_c = event_contract(source)
    if target_c is not None:
        payload['target_constraint_changes'] = deepcopy(target_c['changes'])
        payload['_private_target_constraint_audit'] = deepcopy(target_c['audit'])
        if source.get('task_type') == 'multi_entity':
            payload['fixed_target_group'] = {
                'p1': deepcopy(fixed_target['target_selection']['selected_p1_identity']),
                'distractor_place_ids': deepcopy(fixed_target['target_selection']['fixed_distractor_place_ids'])}
    if selected_c is not None:
        payload['initial_key_constraints'] = selected_c
    if fixed_target.get('p1_feasibility_preview'):
        payload['p1_feasibility_preview'] = deepcopy(fixed_target['p1_feasibility_preview'])
    if 'safety_choice' in (source.get('gt') or {}):
        from .safety_choice_replay import risk_catalog
        payload['initial_safety_risks'] = risk_catalog(source['gt']['safety_choice'])
    if source.get("task_type") != "route_planning":
        try:
            payload["frozen_route_records"] = frozen_routes(source)
        except ValueError as exc:
            payload["frozen_route_evidence_error"] = str(exc)
    if source.get("task_type") == "multi_entity":
        from .multi_entity_protection import verified_resource_uses, public_declaration_requirements
        gt = source.get("gt") or {}
        preview_scenario = deepcopy(gt.get('scenario') or {})
        if target_c is not None and 'dynamic_public_requirements' in preview_scenario:
            preview_scenario['dynamic_public_requirements'] = deepcopy(target_c['changes'][0]['target_requirement'])
        uses = verified_resource_uses(
            source, place_id=payload["fixed_p1"]["place_id"],
            participants=gt.get("participants") or [], scenario=preview_scenario, verify_feasibility=False)
        payload["protection_requirements"] = public_declaration_requirements(uses)
        initial_uses = verified_resource_uses(
            source, place_id=payload["p0"]["place_id"],
            participants=gt.get("participants") or [], scenario=gt.get("scenario") or {}, verify_feasibility=False)
        payload["_private_map_facts"] = {
            "core_places": deepcopy([*(gt.get("candidate_places") or gt.get("candidate_restaurants") or []),
                                      *([gt['dynamic_initial_place']] if gt.get('dynamic_initial_place') else [])]),
            "all_routes_in_task": [{"route_id": row["source_ref"], "route": {"polyline_points": [
                {"lng": pair[0], "lat": pair[1]} for pair in row["geometry"]["coordinates"]]}}
                for row in [*initial_uses, *uses] if row["dependency_kind"] == "route"],
        }
    if source.get("task_type") == "itinerary":
        from .itinerary_author_input import project_itinerary_input
        payload = project_itinerary_input(source, fixed_target, payload)
        from .itinerary_protection import verified_resource_uses as itinerary_uses
        from .multi_entity_protection import public_declaration_requirements
        uses = itinerary_uses(source, fixed_target["post_event_solver_input"]["scenario"], verify_feasibility=False)
        payload["protection_requirements"] = public_declaration_requirements(uses)
        payload["_private_map_facts"] = {
            "core_places": [{"location": row["location"]} for row in uses if row["dependency_kind"] == "place"],
            "all_routes_in_task": [{"route_id": row["source_ref"], "route": {"polyline_points": [
                {"lng": pair[0], "lat": pair[1]} for pair in row["geometry"]["coordinates"]]}}
                for row in uses if row["dependency_kind"] == "route"]}
    if source.get("task_type") in {"region_aware", "safety_planning"}:
        from .place_decision_protection import verified_resource_uses as place_uses
        from .multi_entity_protection import public_declaration_requirements
        uses = place_uses(source, payload["fixed_p1"], preview=True)
        initial_uses = place_uses(source, payload["p0"], inherited_p0=True)
        payload["protection_requirements"] = public_declaration_requirements(uses)
        payload["_private_map_facts"] = {
            "core_places": [{"location": row["location"]} for row in [*initial_uses, *uses]
                            if row["dependency_kind"] == "place"],
            "all_routes_in_task": [{"route_id": row["source_ref"], "route": {"polyline_points": [
                {"lng": pair[0], "lat": pair[1]} for pair in row["geometry"]["coordinates"]]}}
                for row in [*initial_uses, *uses] if row["dependency_kind"] == "route"]}
    if source.get('task_type') == 'region_aware':
        if source['gt'].get('dynamic_region_c1'):
            from .region_event_input import project_input
            payload = project_input(source, fixed_target, payload)
        else:
            from .region_author_input import project_region_input
            payload = project_region_input(source, payload)
    if source.get('task_type') == 'multi_entity' and target_c is not None:
        from .multi_entity_author_input import project_multi_entity_input
        payload = project_multi_entity_input(source, fixed_target, payload)
    if source.get('task_type') == 'safety_planning' and target_c is not None:
        from .safety_author_input import project_safety_input
        payload = project_safety_input(source, fixed_target, payload)
    authored = agent.propose(payload)
    if authored is None:
        return {"valid": False, "reason": "dynamic_event_agent_invalid_json"}
    try:
        events = materialize_authored_chain(authored, family_id=family_id, require_route_segments=True)
    except ValueError as exc:
        return {"valid": False, "reason": str(exc), "_attempt_output": deepcopy(authored),
                "failure_stage": "event_materialization", "issues": deepcopy(getattr(exc, "issues", []))}
    checked = verify_authored_chain(source, fixed_target, events)
    if target_c is not None:
        checked['_target_constraint_construction'] = deepcopy(target_c)
    protection_source = project_source(source, checked.get("events") or [], checked.get("effect_use_time"))
    if checked.get("valid") and source.get("task_type") == "multi_entity":
        from .protection_declaration import verify_after_replay
        replayed = checked["post_event_solver_input"]
        # Rebuild from verified C1 instead of trusting the pre-authoring preview.
        uses = None
        try:
            uses = verified_resource_uses(
                protection_source, place_id=checked["post_event_solution"]["place_id"],
                participants=replayed["participants"], scenario=replayed["scenario"])
            checked = verify_after_replay(
                checked, authored.get("gt_protection"), verified_uses=uses,
                world_binding=source.get("world_binding"), owner_task_id=family_id)
        except ValueError as exc:
            from .event_feedback import protection_failure
            checked = protection_failure(exc, uses, authored.get("gt_protection"))
    if not checked.get("valid"):
        # Replay failures often return only a reason. Preserve the attempted
        # chain privately without mistaking it for a verified transition.
        checked = {**checked, "_attempt_events": deepcopy(events)}
    if checked.get("valid") and source.get("task_type") == "itinerary":
        from .protection_declaration import verify_after_replay
        uses = None
        try:
            from datetime import datetime
            cutoff = min(datetime.fromisoformat(e['activation_time'].replace('Z', '+00:00')) for e in events)
            uses = itinerary_uses(protection_source, checked["post_event_solver_input"]["scenario"], inherited_before=cutoff)
            from .itinerary_schedule import rebind_protection
            declaration = rebind_protection(authored.get('gt_protection'),
                preview_uses=itinerary_uses(source, fixed_target['post_event_solver_input']['scenario'], verify_feasibility=False),
                final_uses=uses, world_binding=source.get('world_binding'), owner_task_id=family_id)
            checked = verify_after_replay(checked, declaration, verified_uses=uses,
                world_binding=source.get("world_binding"), owner_task_id=family_id)
        except ValueError as exc:
            from .event_feedback import protection_failure
            return {**protection_failure(exc, uses, authored.get("gt_protection")),
                    "_attempt_events": deepcopy(events)}
    if checked.get("valid") and source.get("task_type") in {"region_aware", "safety_planning"}:
        from .protection_declaration import verify_after_replay
        uses = None
        try:
            protection_source = deepcopy(protection_source)
            effective_c = checked["post_event_solver_input"].get("effective_constraints")
            if effective_c is not None:
                if "safety_choice" in protection_source["gt"]:
                    protection_source["gt"]["safety_choice"]["public_place_constraints"] = deepcopy(effective_c)
                elif source.get("task_type") == "region_aware":
                    protection_source["gt"]["region_ordinary_constraints"] = deepcopy(effective_c)
            uses = place_uses(protection_source, checked["post_event_solution"])
            checked = verify_after_replay(checked, authored.get("gt_protection"), verified_uses=uses,
                world_binding=source.get("world_binding"), owner_task_id=family_id)
        except ValueError as exc:
            from .event_feedback import protection_failure
            return {**protection_failure(exc, uses, authored.get("gt_protection")),
                    "_attempt_events": deepcopy(events)}
    from .identity_dependencies import spatial_records
    checked["_author_coloring"] = deepcopy(spatial_records(relevant_prior_protections or []))
    if checked.get('valid') and source.get('task_type')=='region_aware' and source['gt'].get('dynamic_region_c1'):
        checked.setdefault('pipeline_contract',{})['event_replay_verified']=True
    return checked


def verify_authored_chain(
    source: dict[str, Any], fixed_target: dict[str, Any], events: list[dict[str, Any]],
) -> dict[str, Any]:
    """Use Dynamic-owned replay to establish C1 and the unchanged fixed target."""
    task_type = str(source.get("task_type") or "")
    gt = source.get("gt") or {}
    result = deepcopy(fixed_target)
    result["events"] = deepcopy(events)
    selected = (result.get("target_selection") or {}).get("selected_p1_identity") or {}
    # Service replay already uses canonical POI IDs. Resolve the same source
    # binding as history before replay, returning a repairable field diagnostic
    # instead of treating an unknown service alias as an unaffected venue.
    from .multi_entity_history import event_record
    for index, event in enumerate(events):
        if (event.get('scope') or {}).get('type') != 'service':
            continue
        try:
            event_record(source, event)
        except ValueError as exc:
            return {'valid': False, 'reason': str(exc), 'failure_stage': 'event_scope_binding',
                'issues': [{'level': 'event', 'event_index': index,
                    'event_ref': event.get('event_id'), 'field_path': f'events.{index}.scope.id',
                    'code': str(exc), 'actual': event['scope'].get('id'),
                    'expected': 'Use the frozen POI place_id, not service_id.',
                    'not_run': ['fixed_p1_verification', 'history_commit']}]}
    try:
        from .spatial_replay import bind_spatial_effects
        events = bind_spatial_effects(source, events)
        result["events"] = deepcopy(events)
        from .planning_boundary import validate_planning_boundary
        validate_planning_boundary(source, events)
        from .event_contracts import event_domain
        for event in events:
            event_domain(event)
            if event.get("state_field") == "user.constraint_update":
                if not source.get("task_id") or event["scope"]["id"] != source["task_id"]:
                    raise ValueError("constraint_update_request_identity_mismatch")
        context = source.get("time_context") or {}
        execution_time = (context.get("planning_window") or {}).get("activity_anchor_time") or context.get("instruction_time")
        effective_events = events
        if task_type != "itinerary" and any(event.get("end_time") for event in events):
            if not execution_time:
                raise ValueError("dynamic_effect_execution_time_missing")
            from shared.event_time import event_active_at
            effective_events = [event for event in events if event_active_at(event, execution_time)]
        original_source = source
        route_events = [event for event in events if is_route_event(event)]
        if task_type != "route_planning" and route_events:
            source = project_source(source, events, execution_time if task_type != "itinerary" else None)
            gt = source["gt"]
            result["cross_source_route_replay"] = {"source": deepcopy(original_source),
                "effective_gt": deepcopy(gt)}
            effective_events = [e for e in effective_events if not is_route_event(e)]
        if task_type == "route_planning":
            overlay = _replay_route_events(gt, effective_events)
            result["effect_use_time"] = execution_time
            solved = _solve_route_boolean(gt, **overlay)
            result["route_replay_source"] = gt
            result["post_event_solution"] = solved
            result["post_event_solver_input"] = overlay
            post_state = deepcopy(overlay)
        elif task_type == "multi_entity":
            result["multi_entity_replay_source"] = deepcopy(gt)
            result["effect_use_time"] = execution_time
            p0_id = str((result.get("baseline_solution") or {}).get("place_id") or "")
            p1_id = str(selected.get("place_id") or "")
            replay = _verify_multi_entity_dynamic_effects(
                deepcopy(gt.get("participants") or []),
                deepcopy(gt.get("candidate_places") or gt.get("candidate_restaurants") or []),
                deepcopy(gt.get("route_data") or {}), deepcopy(gt.get("scenario") or {}),
                effective_events, p0_place_id=p0_id, p1_place_id=p1_id,
            )
            if not replay["valid"]:
                for issue in replay.get("issues") or []:
                    issue.setdefault("effective_inputs", {})["route_data"] = deepcopy(gt.get("route_data") or {})
                return replay
            people, scenario = replay["participants"], replay["scenario"]
            venues = gt.get("candidate_places") or gt.get("candidate_restaurants") or []
            solved = solve_coordination(people, venues, gt.get("route_data") or {}, scenario,
                                        target_place_id=p1_id)
            result["post_event_solution"] = _solution_ref(solved, p1_id)
            result["post_event_solver_input"] = {
                "participants": people, "scenario": scenario,
                "participant_updates": [update for event in effective_events
                                        for update in (event.get("state_patch") or {}).get("participant_updates", [])],
                "unavailable_place_ids": list(scenario.get("unavailable_place_ids") or []),
            }
            post_state = {"effective_constraints": deepcopy(solved.get("constraints") or {}),
                          "participants": deepcopy(people),
                          "service_state": {place_id: "unavailable" for place_id in scenario["unavailable_place_ids"]}}
        elif task_type == 'region_aware' and gt.get('dynamic_region_c1'):
            from .region_event_replay import replay
            solved = replay(original_source, events, execution_time)
            if not solved['requirement_matches_C1']:
                from .event_feedback import solver_failure
                return solver_failure('region_event_requirements_differ_from_computed_C1',
                    expected=gt['dynamic_region_c1']['target_requirement'],
                    actual=solved['effective_region_requirement'], effective_inputs=solved)
            if solved['accepted_place_ids'] != selected['place_ids']:
                from .event_feedback import solver_failure
                target = next(row for row in solved['candidate_proof']['candidate_results']
                              if row['place_id'] == selected['place_ids'][0])
                availability = target['checks'][-1]
                reason = availability.get('reason')
                if reason in {'closed_at_activity_time', 'frozen_opening_hours_missing', 'unavailable_due_to_event'}:
                    message = ('The fixed place is unavailable at the activity time after replay.'
                               if reason != 'frozen_opening_hours_missing' else
                               'The fixed place has no verified opening at the activity time after replay.')
                    return {'valid': False, 'reason': reason, 'failure_stage': 'fixed_p1_verification',
                            'issues': [{'message': message, 'place_id': target['place_id'],
                                        'place_name': target['name'],
                                        'activity_time': availability['actual']['activity_time'],
                                        'frozen_opening_minutes': availability['actual']['frozen_opening_minutes']}],
                            'region_condition_proof': solved['candidate_proof']}
                return solver_failure('region_effective_conditions_not_unique_fixed_p1',
                    expected=selected,actual=solved,effective_inputs=solved)
            result['effect_use_time'] = execution_time
            result['region_c1_replay_source'] = deepcopy(original_source)
            result['post_event_solution'] = {'solver':'dynamic_region_c1.v1','place_ids':selected['place_ids'],
                                             'expected_feasible':True}
            result['post_event_solver_input'] = solved
            result['region_condition_proof'] = deepcopy(solved['candidate_proof'])
            post_state = deepcopy(solved)
        elif task_type == "region_aware":
            from .constraint_effects import apply_constraint_event
            result["region_constraint_replay_source"] = deepcopy(gt)
            for event in effective_events:
                if event.get("state_field") == "user.constraint_update":
                    gt = apply_constraint_event(gt, event)
            source = {**source, "gt": gt}
            from .person_effects import apply_person_event, source_people, dietary_places
            from datetime import datetime
            people = source_people(gt)
            context = source.get("time_context") or {}
            anchor = (context.get("planning_window") or {}).get("activity_anchor_time")
            if any(event.get("end_time") for event in events) and not anchor:
                raise ValueError("region_effect_use_time_unresolved")
            from shared.event_time import event_active_at
            effective_events = [event for event in events
                                if not is_route_event(event)
                                and (not event.get("end_time") or event_active_at(event, anchor))]
            result["effect_use_time"] = anchor
            person_events = [event for event in effective_events if event.get("state_field") == "participant.dietary"]
            for event in person_events:
                context = source.get("time_context") or {}
                anchor = (context.get("planning_window") or {}).get("activity_anchor_time")
                if not anchor:
                    raise ValueError("region_person_effect_use_time_unresolved")
                at = datetime.fromisoformat(str(event.get("activation_time") or "").replace("Z", "+00:00"))
                use = datetime.fromisoformat(str(anchor).replace("Z", "+00:00"))
                if at.tzinfo is None or use.tzinfo is None or at >= use:
                    raise ValueError("region_person_effect_not_before_use")
                people = apply_person_event(people, event)
            unavailable = _replay_service_unavailability([
                event for event in effective_events if event.get("state_field") not in {"participant.dietary", "user.constraint_update"}])
            graph = gt.get("dynamic_source_graph") or {}
            from .region_constraints import matching_places
            from .region_author_input import requirement, regional_partition
            effective_requirement = requirement(gt)
            regional_main, regional_other = regional_partition(gt)
            main = matching_places(source, regional_main)
            distractors = matching_places(source, regional_other)
            if person_events:
                main = dietary_places(people, main)
                distractors = dietary_places(people, distractors)
            actor_id = str((gt.get("character") or {}).get("character_id") or "")
            character = next((person for person in people if str(person.get("character_id")) == actor_id),
                             gt.get("character") or {})
            from task_module.task_types.region_aware.solver import _reachable_from_actor
            from .region_distance_preference import rank_places
            eligible_main = [p for p in main if p['place_id'] not in unavailable
                and _reachable_from_actor(p, graph.get('route_data') or {}, character)]
            main, preference_audit = rank_places(source, eligible_main)
            solved = solve_region_plan(
                ([] if (effective_requirement or {}).get('regional_applicability') is not None
                 else gt.get("constraints") or []), main, distractors, graph.get("route_data") or {},
                character, {"unavailable_place_ids": unavailable},
            )
            if effective_requirement is not None:
                from task_module.task_types.region_aware.solver import _reachable_from_actor
                accepted = sorted({p['place_id'] for p in main if p['place_id'] not in unavailable
                    and _reachable_from_actor(p, graph.get('route_data') or {}, character)})
                if accepted != (selected.get('place_ids') or [selected.get('place_id')]):
                    from .event_feedback import solver_failure
                    return solver_failure('region_effective_conditions_not_unique_fixed_p1',
                        expected=selected, actual={'accepted_place_ids': accepted},
                        effective_inputs={'effective_requirement': effective_requirement,
                                          'distance_preference': preference_audit})
                result['region_condition_proof'] = {'accepted_place_ids': accepted,
                    'effective_requirement': deepcopy(effective_requirement)}
                if preference_audit is not None:
                    result['region_condition_proof']['distance_preference'] = preference_audit
            result["post_event_solution"] = _region_solution_ref(solved)
            result["region_person_replay_source"] = deepcopy(gt.get("character") or {})
            result["post_event_solver_input"] = {"unavailable_place_ids": unavailable,
                                                  "character": deepcopy(character),
                                                  "effective_constraints": deepcopy(gt.get("region_ordinary_constraints") or [])}
            if effective_requirement is not None:
                result['post_event_solver_input']['effective_region_requirement'] = deepcopy(effective_requirement)
            post_state = {"effective_region_requirement": deepcopy(effective_requirement),
                          "character": deepcopy(character),
                          "service_state": {place_id: "unavailable" for place_id in unavailable}}
        elif task_type == "itinerary":
            unavailable = _replay_service_unavailability([
                event for event in events if event.get("state_field") not in {"participant.dietary", "user.constraint_update"} and not is_route_event(event)])
            scenario = deepcopy(gt.get("scenario") or {})
            fixed_scenario = (fixed_target.get("post_event_solver_input") or {}).get("scenario") or {}
            if scenario.get("construction_dag"):
                if not fixed_scenario.get("construction_dag"):
                    return {"valid": False, "reason": "itinerary_fixed_p1_dag_missing"}
                from .itinerary_schedule import recalculate_itinerary
                fixed_scenario, schedule_audit = recalculate_itinerary(source, scenario, fixed_scenario, events)
                result['itinerary_schedule_audit'] = schedule_audit
                pools = gt.get('itinerary_dynamic_candidate_pools') or {}
                if pools:
                    from .transition_builder import _check_itinerary_p1_c1
                    selected_pois = {}
                    for day in fixed_scenario['construction_dag'].get('days') or []:
                        for node in day.get('timeline') or []:
                            for poi in (pools.get(node.get('node_id')) or {}).get('candidate_pool') or []:
                                if poi.get('place_id') == node.get('place_id'):
                                    selected_pois[node['node_id']] = poi
                                    break
                    from .writer_constraints import itinerary_selected_character
                    check = _check_itinerary_p1_c1(fixed_scenario['construction_dag'], selected_pois,
                        [], itinerary_selected_character(gt), gt.get('menus') or [], check_routes=False,
                        source=source, events=events)
                    if not check['valid']:
                        return {**check, 'itinerary_schedule_audit': schedule_audit}
                check = _verify_itinerary_dag_dynamic_effects(source, scenario, fixed_scenario, events)
                if not check["valid"]:
                    return {**check, 'itinerary_schedule_audit': schedule_audit}
                result["route_slot_causes"] = deepcopy(check.get("route_slot_causes") or [])
                scenario = deepcopy(fixed_scenario)
                result["itinerary_replay_source"] = deepcopy(source)
            else:
                scenario["unavailable_place_ids"] = unavailable
            solved = solve_itinerary(gt.get("menus") or [], gt.get("character") or {},
                                     gt.get("route_data") or {}, scenario)
            result["post_event_solution"] = _itinerary_solution_ref(solved)
            result["post_event_solver_input"] = {"scenario": scenario,
                                                  "unavailable_place_ids": unavailable}
            post_state = {"effective_constraints": deepcopy(solved.get("constraints") or {}),
                          "service_state": {place_id: "unavailable" for place_id in unavailable}}
        elif task_type == 'safety_planning' and 'safety_choice' in gt:
            from .safety_choice_replay import replay
            solved = replay(original_source, events, at_time=execution_time)
            expected_c1 = original_source['gt']['safety_choice'].get('dynamic_c1_target_requirements')
            if expected_c1 is not None and solved.get('effective_requirement') != expected_c1:
                from .event_feedback import solver_failure
                return solver_failure('safety_event_requirements_differ_from_computed_C1',
                    expected=expected_c1, actual=solved.get('effective_requirement'), effective_inputs=solved)
            if solved['accepted_place_ids'] != [selected.get('place_id')]:
                from .event_feedback import solver_failure
                return solver_failure('safety_choice_authored_chain_did_not_select_fixed_p1',
                    expected=selected, actual=solved, effective_inputs=solved)
            result['effect_use_time'] = execution_time
            result['native_safety_replay_source'] = deepcopy(original_source)
            result['post_event_solution'] = {'solver': 'dynamic_native_safety_choice.v1',
                'place_id': selected['place_id'], 'expected_feasible': True,
                'constraints': deepcopy(solved['effective_constraints'])}
            result['post_event_solver_input'] = deepcopy(solved)
            post_state = deepcopy(solved)
        elif task_type == "safety_planning":
            from .safety_risk_replay import effective_safety_state
            result["safety_replay_source"] = deepcopy(gt)
            result["effect_use_time"] = execution_time
            evidence, unavailable = effective_safety_state(gt, effective_events)
            risk_clear = not evidence
            for event in effective_events:
                field = event.get("state_field")
                patch = event.get("state_patch") or {}
                if "effects" in event:
                    pass  # Exact scoped effects were replayed above.
                elif field == "weather.alert_status" and patch.get("condition") == "clear":
                    pass  # Scope-bound removal was performed above.
                elif field == "city_news.risk_status" and patch.get("risk_status") == "clear":
                    pass
                elif field == "service.open_status":
                    pass
                else:
                    return {"valid": False, "reason": "unsupported_safety_dynamic_effect"}
            if not events:
                return {"valid": False, "reason": "safety_dynamic_event_chain_empty"}
            risky_target = gt.get("risky_target") or {}
            alternatives = [place for place in gt.get("alternatives") or []
                            if str(place.get("place_id") or "") not in unavailable]
            solved = solve_safety_plan(
                gt.get("character") or {}, risky_target,
                evidence,
                alternatives, gt.get("distractors") or [],
                gt.get("route_data") or {}, {} if risk_clear else gt.get("safety_risk_case") or {},
            )
            p1_id = str(selected.get("place_id") or "")
            if _safety_selected_place_id(solved, risky_target) != p1_id:
                from .event_feedback import solver_failure
                return solver_failure("safety_authored_chain_did_not_select_fixed_p1",
                    expected=selected, actual=solved, effective_inputs={
                        "risk_evidence": evidence, "unavailable_place_ids": unavailable,
                        "route_data": gt.get("route_data") or {}})
            result["post_event_solution"] = _safety_solution_ref(solved, p1_id)
            result["post_event_solver_input"] = {
                "risk_evidence": deepcopy(evidence),
                "risk_status": "clear" if risk_clear else "active",
                "unavailable_place_ids": unavailable,
            }
            post_state = {"risk_status": "clear" if risk_clear else "active",
                          "risk_evidence": deepcopy(evidence),
                          "service_state": {place_id: "unavailable" for place_id in unavailable},
                          "effective_constraints": deepcopy(solved.get("constraints") or {})}
        else:
            return {"valid": False, "reason": "unsupported_dynamic_source_type"}
    except (KeyError, TypeError, ValueError) as exc:
        issues = deepcopy(getattr(exc, "issues", []))
        for issue in issues:
            ref = issue.get('event_ref')
            index = next((i for i, item in enumerate(events) if ref and item.get('event_id') == ref), None)
            if index is not None:
                issue['event_index'] = index
                if issue.get('field_path', '').startswith('state_patch.'):
                    issue['field_path'] = f'events[{index}].' + issue['field_path']
        return {"valid": False, "reason": f"dynamic_event_replay_invalid:{exc}",
                "issues": issues}

    if result.get("post_event_solution", {}).get("expected_feasible") is False and task_type != "route_planning":
        from .event_feedback import solver_failure
        return solver_failure("authored_chain_did_not_produce_feasible_p1", expected=selected,
            actual=solved, effective_inputs={**result.get("post_event_solver_input", {}),
                "route_data": (gt.get("dynamic_source_graph") or {}).get("route_data", gt.get("route_data", {}))})
    result.setdefault("constraint_states", {})["post_event"] = post_state
    if task_type != "route_planning" and route_events:
        if task_type == "itinerary":
            from .source_route_effects import verify_itinerary_routes
            post_state["route_uses"] = verify_itinerary_routes(
                original_source, scenario, events).get("route_uses", [])
        else:
            post_state["route_state"] = deepcopy(source.get("_route_effect_overlay") or {})
            post_state["effective_route_data"] = deepcopy(
                (gt.get("dynamic_source_graph") or {}).get("route_data", gt.get("route_data", {})))
    try:
        snapshot_gt = deepcopy(original_source.get("gt") or {})
        if task_type != "route_planning" and route_events:
            snapshot_gt["all_routes_in_task"] = frozen_routes(original_source)
        if task_type == 'safety_planning' and 'safety_choice' in gt:
            from .safety_choice_replay import replay
            states = [replay(original_source, events[:i], at_time=execution_time)
                      for i in range(len(events) + 1)]
            snapshots = list(zip(states, states[1:]))
        else:
            snapshots = _replayed_effect_snapshots(task_type, snapshot_gt, events)
    except (KeyError, TypeError, ValueError) as exc:
        return {"valid": False, "reason": f"dynamic_effect_delta_invalid:{exc}"}
    impacts = []
    for event, (before, after) in zip(events, snapshots):
        if before == after:
            reason = f"dynamic_event_has_no_replayed_effect:{event['event_id']}"
            return {"valid": False, "reason": reason, "issues": [{"level": "event",
                "code": reason, "event_ref": event["event_id"], "event_index": events.index(event),
                "field_path": "state_patch", "actual": {"before": before, "after": after},
                "expected": "An explicit change to effective state", "not_run": ["history_commit"]}]}
        field = str(event.get("state_field") or "")
        impacts.append({
            "event_id": event["event_id"],
            "public_observation_path": event["observability"]["public_observation_path"],
            "constraint_delta": {"app": event["app"], "field": field,
                                 "before": before, "after": after},
            "ablation": {"state_changed": True},
            **({"causally_changes_route_state": True} if task_type == "route_planning"
               else {"invalidates_or_changes_decision": True}),
        })
    result["event_impacts"] = impacts
    result["impact"] = impacts[0]
    return _finalize_fixed_target_transition(result)
