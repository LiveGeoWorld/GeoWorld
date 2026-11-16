"""Script-grounded spatial notices, retaining their actual public owner."""

from copy import deepcopy
from datetime import datetime

from .spatial_effects import project_spatial_effects, resolve_circle
from .spatial_evidence import district_footprint


def _place_ids(value):
    if isinstance(value, dict):
        found = {value["place_id"]} if value.get("place_id") else set()
        for child in value.values():
            found.update(_place_ids(child))
        return found
    if isinstance(value, list):
        return set().union(*(_place_ids(child) for child in value)) if value else set()
    return set()


def bind_spatial_effects(source, events):
    bound = deepcopy(events)
    if 'safety_choice' in (source.get('gt') or {}):
        from .safety_choice_replay import bind_recoveries
        bound = bind_recoveries(source, bound)
    evidence = source.get("dynamic_spatial_evidence") or {}
    binding = source.get("world_binding")
    for event in bound:
        # Private grounding may only come from this script, never model output.
        event.pop("_spatial_effect_context", None)
        if "effects" not in event:
            continue
        if (event.get("scope") or {}).get("type") == "route_operation":
            _bind_route(source, event)
            continue
        if not binding or evidence.get("world_binding") != binding:
            raise ValueError("dynamic_spatial_world_binding_unresolved")
        if event.get("app") not in {"WeatherApp", "CityNewsApp"}:
            raise ValueError("dynamic_spatial_notice_owner_invalid")
        places = evidence.get("places") or []
        scope = event.get("scope") or {}
        if scope.get("type") == "district":
            footprint = {**district_footprint(source, scope.get("id")),
                         "exposure_basis": "place", "world_binding": binding}
        elif scope.get("type") == "poi_circle":
            definition = event.get("spatial_scope") or {}
            context = {"world_binding": binding, "place_evidence": [
                {"source_refs": [row["source_ref"]], "location": row["location"]} for row in places]}
            anchors = {row["source_ref"]: {"public_scope": {"name": row.get("name"),
                       "location": deepcopy(row.get("location"))}} for row in places}
            footprint = resolve_circle(definition, world_binding=binding, context=context, anchors=anchors)
            event["public_scope"] = deepcopy(footprint["public_scope"])
        else:
            raise ValueError("dynamic_spatial_effect_scope_unresolved")
        profiles = []
        relevant_ids = _place_ids(source.get("gt") or {})
        if 'safety_choice' in (source.get('gt') or {}):
            relevant_ids = set(source['gt']['safety_choice']['activity_place_ids'])
        for row in places:
            if row.get("place_id") not in relevant_ids:
                continue
            location = row.get("location") or {}
            profiles.append({"candidate_ref": row["place_id"], "dependency_kind": "place",
                "world_binding": binding, "source_refs": [row["source_ref"]],
                "facts": deepcopy(row.get("facts") or {}),
                "geometry": {"type": "Point", "coordinates": [location.get("lng"), location.get("lat")]}})
        if relevant_ids - {row["candidate_ref"] for row in profiles}:
            raise ValueError("dynamic_spatial_candidate_fact_missing")
        event["_spatial_effect_context"] = {"world_binding": binding, "footprint": footprint,
                                             "profiles": profiles, "end_time": event.get("end_time")}
        event.update(geometry=deepcopy(footprint["geometry"]), world_binding=binding,
                     source_refs=deepcopy(footprint["source_refs"]))
        spatial_unavailable(event)  # Validate before any solver sees the proposal.
    return bound


def _bind_route(source, event):
    from shapely.geometry import mapping
    from task_module.task_types.safety_planning.occupancy import scope_geometry
    from .route_occupancy import route_rows, _route_geometry
    binding = source.get("world_binding")
    from .source_route_effects import frozen_routes
    rows = {str(r.get("route_id")): r for r in frozen_routes(source)}
    definition = event.get("spatial_scope") or {}
    modern = 'step_indices' in definition
    if modern:
        from .route_segment_contract import validate_new_route_event
        validate_new_route_event(event)
    route_id = (event.get('scope') or {}).get('id') if modern else definition.get('route_id')
    indices = definition['step_indices'] if modern else [definition.get('step_index')]
    row = rows.get(route_id)
    if (not binding or definition.get("kind") != "route_segment" or row is None
            or any(type(index) is not int or index < 0 for index in indices)):
        raise ValueError("dynamic_route_segment_source_unresolved")
    steps = (row.get("route") or {}).get("steps") or []
    if any(index >= len(steps) for index in indices):
        raise ValueError("dynamic_route_segment_index_invalid")
    identity = {key: row[key] for key in ('origin_place_id', 'dest_place_id', 'mode')}
    if modern and event.get('route_scope') != identity:
        raise ValueError('dynamic_route_segment_route_identity_mismatch')
    from shapely.ops import unary_union
    from task_module.task_types.safety_planning.occupancy import geometry
    refs, shapes = [], []
    for index in indices:
        ref = f"route:{route_id}/steps/{index}"
        try:
            step = steps[index]
            shape = (geometry(step['geometry']) if step.get('geometry') else
                scope_geometry({'source_refs': [ref]}, {'route_evidence': [
                    {'source_ref': f'route:{route_id}', 'steps': [{'source_ref': ref, 'facts': step}]}]}))
            if shape.geom_type not in {'LineString', 'MultiLineString'} or shape.is_empty:
                raise ValueError('non-line step geometry')
        except ValueError as exc:
            raise ValueError(f'dynamic_route_segment_geometry_missing:{route_id}/steps/{index}') from exc
        refs.append(ref)
        shapes.append(shape)
    footprint = {"geometry": mapping(unary_union(shapes)), "source_refs": refs,
                 "exposure_basis": "route", "world_binding": binding}
    profiles = [{"candidate_ref": key, "dependency_kind": "route", "world_binding": binding,
        "source_refs": [f"route:{key}"], "facts": deepcopy(record), "geometry": _route_geometry(record)}
        for key, record in rows.items() if (record.get("route") or {}).get("available") is True]
    event["_spatial_effect_context"] = {"world_binding": binding, "footprint": footprint,
        "profiles": profiles, "end_time": event.get("end_time")}
    event.update(geometry=deepcopy(footprint["geometry"]), world_binding=binding, source_refs=refs)
    event["route_scope"] = identity
    spatial_impacts(event)


def spatial_impacts(event, at_time=None):
    if isinstance(at_time, datetime):
        at_time = at_time.isoformat()
    context = event.get("_spatial_effect_context")
    if not isinstance(context, dict):
        raise ValueError("dynamic_spatial_effect_grounding_missing")
    timed_event = {**event, "end_time": event.get("end_time") or context.get("end_time")}
    result = project_spatial_effects(timed_event, context["footprint"], context["profiles"],
        world_binding=context["world_binding"], use_time=at_time or event["activation_time"])
    if any(row["unknown_effects"] for row in result["impacts"].values()):
        raise ValueError("dynamic_spatial_effect_condition_fact_unresolved")
    return result["impacts"]


def spatial_unavailable(event, at_time=None):
    context = event.get("_spatial_effect_context")
    if not isinstance(context, dict):
        raise ValueError("dynamic_spatial_effect_grounding_missing")
    impacts = spatial_impacts(event, at_time)
    if context["footprint"]["exposure_basis"] != "place" or any(row["delay_minutes"] for row in impacts.values()):
        raise ValueError("dynamic_place_effect_cannot_apply_route_delay")
    return [ref for ref, impact in impacts.items() if impact["unavailable"]]
