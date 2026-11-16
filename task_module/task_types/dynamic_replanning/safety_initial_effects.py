"""Apply active original Safety events to the full pool before target sampling."""
from copy import deepcopy
import math


def apply_initial_effects(source, pool, route_records, at_time, *, cleared_risk_refs=()):
    from task_module.task_types.safety_planning.opening_hours import open_at
    from task_module.task_types.safety_planning.task_time import applies
    from task_module.task_types.safety_planning.event_contract import apply_event
    from task_module.task_types.region_aware.generator import _stage3_route_index
    from .safety_choice_replay import _additional_members
    d = source['gt']['safety_choice']
    routes = _stage3_route_index({'cache': route_records})
    profiles = []
    for p in pool:
        facts = deepcopy((d.get('profiles_by_place_id') or {}).get(p['place_id']) or {})
        facts.update({k: deepcopy(p[k]) for k in ('primary_type', 'primary_service_type', 'service_types') if k in p})
        details = (p.get('map_projection') or {}).get('google_place_details') or {}
        facts.update({k: details[k] for k in ('outdoor_seating', 'dine_in', 'takeout', 'delivery') if k in details})
        if p.get('district_name'):
            facts['district_name'] = p['district_name']
        profiles.append({'candidate_ref': p['place_id'], 'facts': facts})
    states = {p['place_id']: {'unavailable': False, 'delay_minutes': {}, 'event_refs': []} for p in pool}
    events = []
    for index, record in enumerate(d['events']):
        event = record['event']
        ref = f'safety_choice#/events/{index}'
        if ref in cleared_risk_refs or not applies(event['active_window'], at_time):
            events.append({'source_risk_ref': ref, 'active': False})
            continue
        # Recompute membership for every current candidate, not the old saved list.
        members = _additional_members(source, d, index, pool, routes, d['character'])
        effects = apply_event(event, profiles, scope_members=members, activity_window=at_time)
        events.append({'source_risk_ref': ref, 'active': True, 'scope_place_ids': sorted(members),
                       'effects': deepcopy(effects)})
        for pid, effect in effects.items():
            if effect['unknown_effects']:
                raise ValueError(f'safety_initial_effect_unknown:{ref}:{pid}')
            states[pid]['unavailable'] |= effect['unavailable']
            for mode, delay in effect['delay_minutes'].items():
                states[pid]['delay_minutes'][mode] = states[pid]['delay_minutes'].get(mode, 0) + delay
            if effect['matched_effects']:
                states[pid]['event_refs'].append(ref)
    by_dest = {}
    effective_routes = []
    for row in route_records:
        pid = row['dest_place_id']
        if pid not in states:
            continue
        delay = states[pid]['delay_minutes'].get(row['mode'], 0)
        updated = deepcopy(row)
        raw = row['route']['duration_s']
        updated['route']['duration_s'] = raw + delay * 60
        effective_routes.append(updated)
        by_dest.setdefault(pid, []).append({'mode': row['mode'], 'baseline_duration_s': raw,
            'delay_minutes': delay, 'effective_duration_s': updated['route']['duration_s'],
            'effective_duration_min': math.ceil(raw / 60) + delay})
    after = [{**deepcopy(p), **states[p['place_id']], 'open_at_task_time': open_at(p, at_time),
              'routes': by_dest.get(p['place_id'], [])} for p in pool]
    return {'status': 'ready', 'at_time': at_time, 'events': events, 'pool_before': deepcopy(pool),
            'pool_after': after, 'effective_route_records': effective_routes,
            'selectable_place_ids': [p['place_id'] for p in after
                if not p['unavailable'] and p['open_at_task_time'] is True],
            'unknown_place_ids': [p['place_id'] for p in after
                if not p['unavailable'] and p['open_at_task_time'] is None]}
