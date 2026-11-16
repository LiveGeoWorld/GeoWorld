"""Conservative Dynamic history checks for proved multi-person place decisions."""

from copy import deepcopy

from .date_validation import _window, _overlaps
from .route_occupancy import event_for_occupancy
from .identity_dependencies import identity_scope
from .decision_window import history_end
from task_module.task_types.safety_planning.occupancy import geometry


def initial_dependencies(source, baseline, context):
    from .multi_entity_protection import verified_resource_uses
    gt = source.get("gt") or {}
    if source.get("task_type") in {"region_aware", "safety_planning"}:
        from .place_decision_protection import verified_resource_uses as place_uses
        uses = place_uses(source, baseline, inherited_p0=True)
    elif source.get("task_type") == "itinerary":
        from .itinerary_protection import verified_resource_uses as itinerary_uses
        uses = itinerary_uses(source, gt.get("scenario") or {}, verify_feasibility=False)
    else:
        uses = verified_resource_uses(source, place_id=baseline["place_id"],
                                      participants=gt["participants"], scenario=gt.get("scenario") or {}, verify_feasibility=False)
    rows = []
    for use in uses:
        shape = use.get("geometry")
        if use["dependency_kind"] == "place":
            location = use["location"]
            shape = {"type": "Point", "coordinates": [location["lng"], location["lat"]]}
        rows.append({"ref": f"initial_p0:{use['use_ref']}", "dependency_kind": use["dependency_kind"],
                     "world_binding": source["world_binding"], "decision_phase": "initial_p0",
                     "geometry": deepcopy(shape),
                     "task_time": context.get("request_time") or context.get("episode_start")})
        if use.get('source_compatibility_diagnostic'):
            rows[-1]['source_compatibility_diagnostic'] = deepcopy(use['source_compatibility_diagnostic'])
    return rows


def event_record(source, event):
    binding = source.get("world_binding")
    if event.get("world_binding") and event["world_binding"] != binding:
        return None
    row = {**deepcopy(event), "ref": event.get("event_id"), "world_binding": binding,
           "active_window": event.get("active_window") or {
               "start": event.get("activation_time"),
               "end": event.get("end_time") or event.get("expires_at") or event.get("deactivation_time")}}
    _window(row, event=True)
    scope = row.get("scope") or {}
    identity = identity_scope(row)
    if identity is not None:
        row["identity_scope"] = identity
        return row
    if event.get("geometry") and event.get("world_binding") == binding:
        geometry(event["geometry"])
        return row
    if scope.get("type") == "route_operation":
        return event_for_occupancy(source, event)
    if scope.get("type") == "district":
        from .spatial_evidence import district_footprint
        try:
            row.update(district_footprint(source, scope.get("id")))
        except ValueError as exc:
            raise ValueError(f"dynamic_history_event_scope_unresolved:{exc}") from exc
        return row
    if scope.get("type") == "service":
        gt = source.get("gt") or {}
        native_places = ((gt.get('safety_choice') or {}).get('world') or {}).get('places', [])
        places = [*(gt.get("candidate_places") or gt.get("candidate_restaurants") or []),
                  *native_places,
                  *(gt.get("core_places") or []), *(gt.get("alternatives") or []),
                  *(gt.get("dynamic_source_graph") or {}).get("main_pois", []),
                  *(gt.get("dynamic_source_graph") or {}).get("distractors", [])]
        if isinstance(gt.get("risky_target"), dict):
            places.append(gt["risky_target"])
        if isinstance(gt.get('dynamic_initial_place'), dict):
            places.append(gt['dynamic_initial_place'])
        for pool in (gt.get("itinerary_dynamic_candidate_pools") or {}).values():
            places.extend(pool.get("candidate_pool") or [])
        for menu in gt.get("menus") or []:
            for collection in ("required_slots", "optional_slots"):
                for slot in menu.get(collection) or []:
                    places.extend(slot.get("candidates") or [])
        place = next((p for p in places if p.get("place_id") == scope.get("id")), None)
        if place is None:
            raise ValueError("dynamic_history_service_source_unresolved")
        location = place.get("location") or {}
        row["geometry"] = {"type": "Point", "coordinates": [location.get("lng"), location.get("lat")]}
        geometry(row["geometry"])
        return row
    raise ValueError("dynamic_history_event_scope_unresolved")


def intersects(left, right):
    a, b = left.get("identity_scope"), right.get("identity_scope")
    if a or b:
        return bool(a and b and a == b)
    return geometry(left.get("geometry")).intersects(geometry(right.get("geometry")))


def planning_history_events(source, events, context, uses):
    """Time-screen before resolving geometry; future stories are not input."""
    start = _window({"task_time": context.get("request_time") or context.get("episode_start")})[0]
    end = history_end(source, context, uses)
    result = []
    for event in events:
        if event.get("world_binding") and event["world_binding"] != source.get("world_binding"):
            continue
        when = {**event, "active_window": event.get("active_window") or {
            "start": event.get("activation_time"),
            "end": event.get("end_time") or event.get("expires_at") or event.get("deactivation_time")}}
        at, until, _ = _window(when, event=True)
        if at >= end or (until is not None and until <= start):
            continue
        record = event_record(source, event)
        if record is not None:
            result.append(record)
    return result


def _target_preview_scenario(source, target):
    """Use computed C1 for P1 previews without applying it to initial C0."""
    scenario = deepcopy((source.get("gt") or {}).get("scenario") or {})
    target_c = target.get("target_constraint_construction")
    if target_c is not None and "dynamic_public_requirements" in scenario:
        scenario["dynamic_public_requirements"] = deepcopy(
            target_c["changes"][0]["target_requirement"])
    return scenario


def preflight(source, target, context, ledger):
    from .multi_entity_protection import verified_resource_uses
    gt = source["gt"]
    initial = initial_dependencies(source, target["baseline_solution"], context)
    if source.get("task_type") in {"region_aware", "safety_planning"}:
        from .place_decision_protection import verified_resource_uses as place_uses
        later = place_uses(source, target["target_selection"]["selected_p1_identity"], preview=True)
    elif source.get("task_type") == "itinerary":
        from .itinerary_protection import verified_resource_uses as itinerary_uses
        later = itinerary_uses(source, target["post_event_solver_input"]["scenario"], verify_feasibility=False)
    else:
        later = verified_resource_uses(
            source, place_id=target["target_selection"]["selected_p1_identity"]["place_id"],
            participants=gt["participants"], scenario=_target_preview_scenario(source, target), verify_feasibility=False)
    for row in later:
        if row["dependency_kind"] == "place":
            row["geometry"] = {"type": "Point", "coordinates": [row["location"]["lng"], row["location"]["lat"]]}
    from .person_effects import source_people
    for person in source_people(gt):
        scope = {"type": "participant", "id": person["character_id"]}
        initial.append({"identity_scope": scope, "task_time": context.get("request_time") or context.get("episode_start")})
        for use in list(later):
            if use.get("dependency_kind") == "place":
                clock = "task_time" if use.get("task_time") else "active_window"
                later.append({"identity_scope": scope, clock: deepcopy(use[clock])})
    old_events = planning_history_events(source, ledger.events, context, later)
    for uses, status in ((initial, "next_time"), (later, "next_p1")):
        for use in uses:
            for old in old_events:
                if _overlaps(_window(use), _window(old, event=True)) and intersects(use, old):
                    return {"status": status, "reason": "prior_event_affects_initial_p0" if status == "next_time"
                            else "prior_event_affects_selected_p1"}
    return {"status": "accepted", "source_compatibility_diagnostics": [
        deepcopy(use['source_compatibility_diagnostic']) for use in [*initial, *later]
        if use.get('source_compatibility_diagnostic')]}


def local_coloring(source, target, context, ledger):
    from .multi_entity_protection import verified_resource_uses
    from shapely.ops import unary_union
    gt = source["gt"]
    if source.get("task_type") in {"region_aware", "safety_planning"}:
        from .place_decision_protection import verified_resource_uses as place_uses
        uses = place_uses(source, target["target_selection"]["selected_p1_identity"], preview=True)
    elif source.get("task_type") == "itinerary":
        from .itinerary_protection import verified_resource_uses as itinerary_uses
        uses = itinerary_uses(source, target["post_event_solver_input"]["scenario"], verify_feasibility=False)
    else:
        uses = verified_resource_uses(
            source, place_id=target["target_selection"]["selected_p1_identity"]["place_id"],
            participants=gt["participants"], scenario=_target_preview_scenario(source, target), verify_feasibility=False)
    shapes = [geometry(row["geometry"]) for row in uses if row.get("geometry")]
    for use in uses:
        if use.get("dependency_kind") == "place":
            shapes.append(geometry({"type": "Point", "coordinates": [use["location"]["lng"], use["location"]["lat"]]}))
    for place in gt.get("candidate_places") or gt.get("candidate_restaurants") or []:
        location = place.get("location") or {}
        shapes.append(geometry({"type": "Point", "coordinates": [location.get("lng"), location.get("lat")]}))
    for row in initial_dependencies(source, target["baseline_solution"], context):
        shapes.append(geometry(row["geometry"]))
    envelope = unary_union(shapes).envelope
    start = _window({"task_time": context.get("request_time") or context.get("episode_start")})[0]
    end = history_end(source, context, uses)
    events = planning_history_events(source, ledger.events, context, uses)
    result = []
    for row in [*ledger.protections, *events]:
        if row.get("world_binding") != source["world_binding"] or row.get("identity_scope"):
            continue
        at, until, point = _window(row, event=bool(row.get("event_id")))
        active = start <= at <= end if point else at < end and (until is None or start < until)
        if active and envelope.intersects(geometry(row["geometry"])):
            result.append(deepcopy(row))
    return result


def check_and_stage(source, transition, ledger, staged, context):
    """Check full history, permitting protection/protection overlap only."""
    rows = deepcopy(transition.get("compiled_gt_protection"))
    if not isinstance(rows, list) or not rows:
        raise ValueError("dynamic_multi_compiled_protection_missing")
    binding = source["world_binding"]
    owner = rows[0]["owner_task_id"]
    rows.extend({**row, "owner_task_id": owner}
                for row in initial_dependencies(source, transition["baseline_solution"], context))
    from .person_effects import source_people
    people = (transition.get("post_event_solver_input") or {}).get("participants", source_people(source.get("gt") or {}))
    place_uses = [row for row in rows if row["dependency_kind"] == "place" and row.get("decision_phase") == "final_p1"]
    request = context.get("request_time") or context.get("episode_start")
    for person in people:
        for index, (phase, clock) in enumerate([("initial_p0", {"task_time": request}),
                *[("final_p1", {key: deepcopy(use[key])}) for use in place_uses
                  for key in ["task_time" if use.get("task_time") else "active_window"]]]):
            rows.append({"ref": f"{phase}:participant:{person['character_id']}:{index}",
                         "owner_task_id": owner, "world_binding": binding,
                         "decision_phase": phase, "dependency_kind": "identity",
                         "identity_scope": {"type": "participant", "id": person["character_id"]}, **clock})
    old_events = [row for event in ledger.events if (row := event_record(source, event)) is not None]
    own_events = [event_record(source, event) for event in transition["events"]]
    for use in rows:
        for old in old_events:
            if _overlaps(_window(use), _window(old, event=True)) and intersects(use, old):
                return ("dynamic_prior_event_affects_new_task" if use.get("decision_phase") == "initial_p0"
                        else "dynamic_prior_event_affects_selected_p1")
    window_end = history_end(source, context, rows)
    for old in [*old_events, *ledger.protections]:
        if old.get("world_binding") != binding:
            continue
        is_event = bool(old.get("event_id"))
        old_time = _window(old, event=is_event)
        start = _window({"task_time": request})[0]
        in_generation_window = (start <= old_time[0] <= window_end if old_time[2] else
                                old_time[0] < window_end and (old_time[1] is None or start < old_time[1]))
        for new in own_events:
            if new is None:
                raise ValueError("dynamic_new_event_world_mismatch")
            if old_time[2]:
                temporal = _overlaps(old_time, _window(new, event=True))
            else:
                new_time = _window(new, event=True)
                temporal = ((old_time[1] is None or new_time[0] < old_time[1])
                            and (new_time[1] is None or old_time[0] < new_time[1]))
            if (in_generation_window or temporal) and intersects(old, new):
                from .event_feedback import conflict_feedback
                transition["_history_conflict"] = {
                    **conflict_feedback(new, old, transition["events"], transition.get("_author_coloring", [])),
                    "dependency_ref": old.get("ref"), "owner_task_id": old.get("owner_task_id")}
                return "dynamic_history_protection_conflict"
    staged.protections.extend(rows)
    # Persist frozen event footprints for later tasks without asking them to
    # resolve another task's POI from their own smaller candidate graph.
    for event, record in zip(transition["events"], own_events):
        event["world_binding"] = binding
        if record.get("geometry"):
            event["geometry"] = deepcopy(record["geometry"])
        if record.get("source_refs"):
            event["source_refs"] = deepcopy(record["source_refs"])
    return ""
