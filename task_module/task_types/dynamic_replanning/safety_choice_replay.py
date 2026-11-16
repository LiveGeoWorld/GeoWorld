"""Replay native Safety facts without rewriting the static decision or proof."""
from copy import deepcopy
import math

from shared.event_time import event_active_at
from task_module.task_types.safety_planning.event_contract import apply_event
from task_module.task_types.safety_planning.opening_hours import open_at
from .service_opening import open_at as effective_open_at
from task_module.task_types.region_aware.generator import (
    _region_constraint_matches_place, _region_district_names, _region_weekday_index,
    _stage3_route_index, _stage3_route_for,
)


def risk_catalog(decision):
    return [dict(source_risk_ref=f'safety_choice#/events/{i}', app=row['event']['app'],
        scope={'type': 'safety_source_risk', 'id': f'safety_choice#/events/{i}'},
        public_scope=deepcopy(row['public_event']['scope']),
        public_event=deepcopy(row['public_event'])) for i, row in enumerate(decision['events'])]


def recovery_record(decision, event):
    ref = event.get('source_risk_ref')
    found = [(i, row) for i, row in enumerate(decision['events'])
             if ref == f'safety_choice#/events/{i}']
    if len(found) != 1:
        raise ValueError('native_safety_recovery_source_ref_unresolved')
    i, row = found[0]
    owner = row['event']['app']
    if owner not in {'WeatherApp', 'CityNewsApp'}:
        raise ValueError('native_safety_recovery_owner_unsupported')
    field, key = ('weather.alert_status', 'condition') if owner == 'WeatherApp' else ('city_news.risk_status', 'risk_status')
    if (event.get('app') != owner or event.get('state_field') != field
            or (event.get('state_patch') or {}).get(key) != 'clear'
            or event.get('scope') != {'type': 'safety_source_risk', 'id': ref}
            or event.get('public_scope') != row['public_event']['scope']
            or 'effects' in event):
        raise ValueError('native_safety_recovery_owner_or_scope_mismatch')
    return i, row


def bind_recoveries(source, events):
    """Resolve geometry from the original source, never author-supplied bounds."""
    from task_module.task_types.safety_planning.event_bundle import circle_anchor
    from task_module.task_types.safety_planning.occupancy import geometry
    from shapely.geometry import mapping
    result = deepcopy(events)
    decision = source['gt']['safety_choice']
    for index, event in enumerate(result):
        if not event.get('source_risk_ref') and (event.get('scope') or {}).get('type') != 'safety_source_risk':
            continue
        try:
            _, record = recovery_record(decision, event)
        except ValueError as exc:
            from .event_author_agent import ProposalValidationError
            raise ProposalValidationError(str(exc), index, 'source_risk_ref',
                actual=event.get('source_risk_ref'), expected=risk_catalog(decision)) from exc
        scope = record['event'].get('scope') or {}
        if scope.get('kind') == 'poi_circle':
            ref = scope['center_ref']
            prefix = 'world#/places/'
            if not ref.startswith(prefix) or not ref[len(prefix):].isdigit():
                raise ValueError('native_safety_recovery_place_ref_invalid')
            place_index = int(ref[len(prefix):])
            if place_index >= len(decision['world']['places']):
                raise ValueError('native_safety_recovery_place_ref_invalid')
            place = decision['world']['places'][place_index]
            ctx = {'place_evidence': [{'source_refs': [ref], 'location': place['location']}]}
            shape = circle_anchor(scope, ref, ctx, {ref: {'public_scope': record['public_event']['scope']}})['geometry']
        elif scope.get('kind') == 'route_segment':
            ref = scope['source_ref']
            parts = ref.split('/')
            if len(parts) != 6 or parts[:2] != ['route_cache#', 'cache'] or parts[3:5] != ['route', 'steps']:
                raise ValueError('native_safety_recovery_route_ref_invalid')
            if not parts[2].isdigit() or not parts[5].isdigit():
                raise ValueError('native_safety_recovery_route_ref_invalid')
            cache = decision['route_cache']['cache']
            if int(parts[2]) >= len(cache):
                raise ValueError('native_safety_recovery_route_ref_invalid')
            row = cache[int(parts[2])]
            if int(parts[5]) >= len(row['route']['steps']):
                raise ValueError('native_safety_recovery_route_ref_invalid')
            step = row['route']['steps'][int(parts[5])]
            from shared.maps_client import decode_polyline
            from task_module.task_types.safety_planning.map_scene import coordinates
            encoded = (step.get('polyline') or {}).get('encodedPolyline')
            if not encoded:
                raise ValueError('native_safety_recovery_segment_geometry_missing')
            shape = {'type': 'LineString', 'coordinates': coordinates(decode_polyline(encoded))}
        else:
            raise ValueError('native_safety_recovery_geometry_unresolved')
        event.update(geometry=mapping(geometry(shape)), world_binding=source['world_binding'],
                     source_refs=[ref])
    return result


def resource_uses(source, identity, *, frozen_rows=None, preview=False):
    from .source_route_effects import frozen_routes
    from .route_occupancy import _route_geometry
    from .decision_window import decision_end
    from task_module.task_types.region_aware.generator import _character_route_endpoint
    d = source['gt']['safety_choice']
    pid = identity.get('place_id')
    p = next((p for p in d['world']['places'] if p['place_id'] == pid), None)
    if p is None or (pid not in d['activity_place_ids'] and pid != d.get('target_place_id')):
        raise ValueError('native_safety_protection_poi_unresolved')
    common = {'world_binding': source['world_binding'], 'task_time': decision_end(source['time_context']),
              'decision_phase': 'final_p1'}
    uses = [{**common, 'use_ref': f'place:{pid}', 'source_ref': f'poi:{pid}',
             'dependency_kind': 'place', 'location': deepcopy(p['location'])}]
    modes = {c['transportation_mode'] for c in d['public_place_constraints'] if c.get('enabled', True)
             if c['type'] in {'route_duration_range', 'walking_distance_range'}}
    if not modes:
        return uses
    rows = frozen_rows if frozen_rows is not None else source.get('_effective_route_rows')
    if rows is None:
        rows = frozen_routes(source)
    origin = _character_route_endpoint(d['character'])['place_id']
    if preview:
        from .place_decision_protection import preview_route_uses
        return uses + preview_route_uses(rows, origin, pid, common)
    for mode in sorted(modes):
        found = [r for r in rows if r.get('origin_place_id') == origin and r.get('dest_place_id') == pid
                 and r.get('mode') == mode]
        if len(found) != 1 or not found[0].get('route_id'):
            raise ValueError('native_safety_protection_route_unresolved')
        row = found[0]
        if (row.get('route') or {}).get('available') is False:
            raise ValueError('native_safety_protection_route_unavailable')
        uses.append({**common, 'use_ref': f"access:{row['route_id']}", 'source_ref': f"route:{row['route_id']}",
                     'dependency_kind': 'route', 'geometry': _route_geometry(row)})
    return uses


def replay(source, events, *, at_time):
    if 'dynamic_public_requirements' in source['gt']['safety_choice']:
        from .safety_event_replay import replay as replay_c1
        return replay_c1(source, events, at_time=at_time)
    from .source_route_effects import project_source, is_route_event
    from .person_effects import apply_person_event, dietary_places
    from .transition_builder import _replay_service_unavailability
    active = [e for e in events if event_active_at(e, at_time)]
    gt = project_source(source, active, at_time)['gt']
    from .constraint_effects import apply_constraint_event
    for event in active:
        if event.get('state_field') == 'user.constraint_update':
            gt = apply_constraint_event(gt, event)
    d = gt['safety_choice']
    cleared = set()
    people = [deepcopy(d['character'])]
    services = []
    for e in active:
        field = e.get('state_field')
        if e.get('source_risk_ref') or (e.get('scope') or {}).get('type') == 'safety_source_risk':
            i, _ = recovery_record(d, e)
            cleared.add(i)
        elif is_route_event(e) or field == 'user.constraint_update':
            continue
        elif field == 'participant.dietary':
            people = apply_person_event(people, e)
        elif field == 'service.open_status' or 'effects' in e:
            services.append(e)
        else:
            raise ValueError(f'native_safety_effect_not_in_replay_contract:{field}')
    unavailable = _replay_service_unavailability(services)
    world = d['world']
    by_id = {p['place_id']: p for p in world['places']}
    routes = _stage3_route_index(d['route_cache'])
    ctx = dict(character=people[0], route_index=routes, district_names=_region_district_names(world),
               weekday_index=_region_weekday_index(d['time_context']))
    places = [by_id[pid] for pid in d['activity_place_ids']]
    if any(e.get('state_field') == 'participant.dietary' for e in active):
        places = dietary_places(people, places)
    ordinary, ordinary_failures = [], {}
    for p in places:
        failed = next((c for c in d['public_place_constraints']
                       if c.get('enabled', True) and not _region_constraint_matches_place(p, c, **ctx)), None)
        if failed is not None:
            ordinary_failures[p['place_id']] = {'constraint_ids': [failed.get('constraint_id', failed['type'])],
                'remaining_predicates_not_evaluated': True}
        elif 'task_time' in d and (opening := effective_open_at(p, active, at_time, open_at(p, at_time))) is not True:
            ordinary_failures[p['place_id']] = {'reason': 'not_open_at_use_time',
                'use_time': str(at_time), 'open_at': opening}
        else:
            ordinary.append(p)
    profile_facts = deepcopy(d.get('profiles_by_place_id') or {})
    extra = [p for p in ordinary if p['place_id'] not in profile_facts]
    for p in extra:
        # Same frozen-field projection used by Safety's event context builder.
        facts = {k: deepcopy(p[k]) for k in ('primary_type', 'primary_service_type', 'service_types') if k in p}
        details = (p.get('map_projection') or {}).get('google_place_details') or {}
        facts.update({k: details[k] for k in ('outdoor_seating', 'dine_in', 'takeout', 'delivery') if k in details})
        name = ctx['district_names'].get(p.get('district_id'))
        if name:
            facts['district_name'] = name
        profile_facts[p['place_id']] = facts
    profiles = [{'candidate_ref': pid, 'facts': facts} for pid, facts in profile_facts.items()]
    effect_rows = {}
    from task_module.task_types.safety_planning.task_time import applies
    for i, record in enumerate(d['events']):
        # Time eligibility precedes spatial evidence lookup. An expired risk
        # cannot demand a historical proof or block a current candidate.
        if i not in cleared and applies(record['event']['active_window'], at_time):
            members = set(record.get('scope_place_ids') or [])
            unresolved = ordinary if 'scope_place_ids' not in record else extra
            if unresolved:
                members.update(_additional_members(source, d, i, unresolved, routes, people[0]))
            effect_rows[f'safety_choice#/events/{i}'] = apply_event(record['event'], profiles,
                scope_members=members, activity_window=at_time)
    accepted, failures = [], {}
    for p in ordinary:
        pid = p['place_id']
        reasons = ['service_unavailable'] if pid in unavailable else []
        delay = {}
        for ref, effects in effect_rows.items():
            effect = effects[pid]
            if effect['unknown_effects']:
                raise ValueError(f'native_safety_unknown_exposure:{ref}:{pid}')
            if effect['unavailable']:
                reasons.append(ref)
            for mode, minutes in effect['delay_minutes'].items():
                delay[mode] = delay.get(mode, 0) + minutes
        for c in d['public_place_constraints']:
            if not c.get('enabled', True):
                continue
            if c['type'] == 'route_duration_range':
                mode = c['transportation_mode']
                row = _stage3_route_for(routes, people[0], p, mode)
                minutes = max(1, math.ceil(row['route']['duration_s'] / 60)) + delay.get(mode, 0)
                if not c['minimum'] <= minutes <= c['maximum']:
                    reasons.append(c['constraint_id'])
        failures[pid] = reasons
        if not reasons:
            accepted.append(pid)
    return {'accepted_place_ids': accepted, 'ordinary_place_ids': [p['place_id'] for p in ordinary],
        'cleared_source_risk_refs': [f'safety_choice#/events/{i}' for i in sorted(cleared)],
        'remaining_risk_effects': effect_rows, 'unavailable_place_ids': unavailable,
        'character': people[0], 'failures': failures, 'ordinary_failures': ordinary_failures,
        'effective_constraints': deepcopy(d['public_place_constraints']),
        'effective_route_cache': deepcopy(d['route_cache'])}


def _additional_members(source, decision, index, places, routes, character):
    """Recompute exposure for newly eligible places; absence is not disjointness."""
    from task_module.task_types.safety_planning.occupancy import geometry
    from .route_occupancy import _route_geometry
    row = risk_catalog(decision)[index]
    weather = row['app'] == 'WeatherApp'
    probe = {**row, 'state_field': 'weather.alert_status' if weather else 'city_news.risk_status',
             'state_patch': {'condition' if weather else 'risk_status': 'clear'}}
    # Only resolve the existing risk's shape; no recovery is applied or emitted.
    shape = geometry(bind_recoveries(source, [probe])[0]['geometry'])
    scope = decision['events'][index]['event']['scope']
    members = set()
    for place in places:
        if scope['kind'] == 'poi_circle':
            loc = place['location']
            target = geometry({'type': 'Point', 'coordinates': [loc['lng'], loc['lat']]})
        else:
            route_index = int(scope['source_ref'].split('/')[2])
            mode = decision['route_cache']['cache'][route_index]['mode']
            route = _stage3_route_for(routes, character, place, mode)
            if route is None:
                raise ValueError(f'native_safety_new_candidate_route_evidence_missing:{place["place_id"]}:{mode}')
            target = geometry(_route_geometry(route))
        if shape.intersects(target):
            members.add(place['place_id'])
    return members
