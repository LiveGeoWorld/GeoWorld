"""Replay Safety C1 on baseline facts, E0 and the newly authored chain once."""
from copy import deepcopy

from shared.event_time import event_active_at
from .constraint_effects import apply_constraint_event
from .safety_c1_conditions import SafetySemantics, internal_requirements
from .safety_choice_replay import recovery_record
from .safety_initial_effects import apply_initial_effects
from .source_route_effects import effective_rows
from .service_opening import open_at as effective_open_at


def replay(source, events, *, at_time):
    from .transition_builder import _replay_service_unavailability
    from .person_effects import apply_person_event, dietary_places
    from .source_route_effects import is_route_event
    active = [e for e in events if event_active_at(e, at_time)]
    gt = deepcopy(source['gt'])
    for e in active:
        if e.get('state_field') == 'user.constraint_update':
            gt = apply_constraint_event(gt, e)
    d = gt['safety_choice']
    requirement = d['dynamic_public_requirements']
    people = [deepcopy(d['character'])]
    cleared, notices = [], []
    for e in active:
        field = e.get('state_field')
        if e.get('source_risk_ref') or (e.get('scope') or {}).get('type') == 'safety_source_risk':
            index, _ = recovery_record(d, e)
            cleared.append(f'safety_choice#/events/{index}')
        elif field == 'participant.dietary':
            people = apply_person_event(people, e)
        elif is_route_event(e) or field == 'user.constraint_update':
            continue
        elif field == 'service.open_status' or 'effects' in e:
            notices.append(e)
        else:
            raise ValueError('native_safety_effect_not_in_replay_contract:' + str(field))
    rows, route_overlay = effective_rows(source, active, at_time)
    places = [next(p for p in d['world']['places'] if p['place_id'] == pid)
              for pid in d['activity_place_ids']]
    # This source still owns original E0 scope indices. New route state is a
    # separate input, not a replacement for the E0 reference cache.
    overlay = apply_initial_effects(source, places, rows, at_time, cleared_risk_refs=cleared)
    unavailable = set(_replay_service_unavailability(notices))
    dietary_ok = {p['place_id'] for p in dietary_places(people, places)} if any(
        e.get('state_field') == 'participant.dietary' for e in active) else {p['place_id'] for p in places}
    for state in overlay['pool_after']:
        state['unavailable'] |= state['place_id'] in unavailable or state['place_id'] not in dietary_ok
        state['open_at_task_time'] = effective_open_at(state, active, at_time, state['open_at_task_time'])
    sem = SafetySemantics(source, {'initial_safety_effects': overlay})
    proof = sem.check(internal_requirements(requirement), places, {}, d['dynamic_c1_target_place_id'])
    for row in proof['candidate_results']:
        for check in row['checks']:
            if check['key'] == 'available_after_E0':
                check['key'] = 'available_after_events'
    return {'accepted_place_ids': proof['accepted_place_ids'],
        'ordinary_place_ids': [r['place_id'] for r in proof['candidate_results']
                               if not any(c['satisfied'] is False and c['key'] != 'available_after_events' for c in r['checks'])],
        'cleared_source_risk_refs': sorted(set(cleared)),
        'remaining_risk_effects': {e['source_risk_ref']: e.get('effects', {}) for e in overlay['events'] if e['active']},
        'unavailable_place_ids': [p['place_id'] for p in overlay['pool_after'] if p['unavailable']],
        'character': people[0], 'failures': {r['place_id']: r['failures'] for r in proof['candidate_results']},
        'ordinary_failures': {}, 'effective_constraints': deepcopy(requirement['public_place_constraints']),
        'effective_requirement': deepcopy(requirement), 'candidate_proof': proof,
        'effective_route_cache': {'cache': overlay['effective_route_records']},
        'route_effect_overlay': route_overlay, 'effective_safety_state': overlay}
