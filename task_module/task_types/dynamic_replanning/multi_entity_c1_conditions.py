"""One dynamic Multi-Entity condition semantics for search and event replay.

Static protocols are unchanged. Numeric unions constrain the same route option
jointly with existing mode/time requirements; they are not independent masks.
"""
from copy import deepcopy
from task_module.task_types.multi_entity.type_facts import matches_place_type
from itertools import product
import math

from task_module.task_types.multi_entity.choice_verification import verify_candidate_choice
from task_module.task_types.multi_entity.constraint_protocol import validate_constraints
from .p1_direction import normalize_candidate
from .numeric_ranges import normalize_ranges, contains

PLACE_ATTRIBUTES = {'rating_band', 'coarse_region', 'district_name', 'primary_type', 'service_category'}
PLACE_NUMERIC = {'rating', 'price_maximum'}


def price_fact(place):
    from shared.public_place_facts import public_place_facts
    price = (place.get('price_range') or (place.get('map_projection') or {}).get('price_range')
             or public_place_facts(place).get('price_range') or {})
    maximum = price.get('maximum')
    if type(maximum) in (int, float) and math.isfinite(maximum) and price.get('currency'):
        return maximum, price['currency']
    return None, None


def place_value(place, attribute):
    if attribute in {'district_name', 'primary_type'}:
        return place.get(attribute)
    if attribute == 'rating':
        value = place.get('rating', (place.get('map_projection') or {}).get('rating'))
        return value if type(value) in (int, float) and math.isfinite(value) else None
    if attribute == 'price_maximum':
        return price_fact(place)[0]
    return normalize_candidate(place).get(attribute)


def is_extended(c):
    return (c.get('object') == 'place' and c.get('attribute') in PLACE_ATTRIBUTES | PLACE_NUMERIC
            or c.get('relation') == 'in_ranges')


def condition_ranges(c):
    value = c['value']
    return normalize_ranges(value['ranges'] if isinstance(value, dict) else value)


def validate_requirements(value, original=None):
    if not isinstance(value, dict) or set(value) - {'participants', 'activity', 'additional_constraints'}:
        raise ValueError('invalid_dynamic_multi_requirements')
    people, activity = value.get('participants'), value.get('activity')
    if not isinstance(people, list) or not people or not isinstance(activity, dict):
        raise ValueError('multi_requirements_people_activity_missing')
    if 'legacy_selected_conditions' in activity and type(activity['legacy_selected_conditions']) is not bool:
        raise ValueError('invalid_multi_source_contract_marker')
    if original is not None:
        if activity.get('legacy_selected_conditions') != original['activity'].get('legacy_selected_conditions'):
            raise ValueError('multi_requirements_changed_source_contract')
        if [(p.get('name'), p.get('departure_area')) for p in people] != [
                (p.get('name'), p.get('departure_area')) for p in original['participants']]:
            raise ValueError('multi_requirements_changed_participant_identity')
    names = {'all_participants'} | {p['name'] for p in people}
    if len({p['name'] for p in people}) != len(people):
        raise ValueError('duplicate_multi_participant_name')
    from task_module.task_types.multi_entity.solver import _clock_minutes
    for p in people:
        for field in ('available_from', 'must_leave_by'):
            text = p.get(field)
            if not isinstance(text, str) or len(text) != 5 or text[2] != ':' or not text.replace(':', '').isdigit():
                raise ValueError('invalid_participant_clock')
            h, m = map(int, text.split(':'))
            if h > 23 or m > 59:
                raise ValueError('invalid_participant_clock')
        if _clock_minutes(p['available_from']) >= _clock_minutes(p['must_leave_by']):
            raise ValueError('inverted_participant_time_window')
    if type(activity.get('duration_min')) is not int or not 0 < activity['duration_min'] < 1440:
        raise ValueError('invalid_multi_activity_duration')
    if activity.get('arrival_mode') != 'independent':
        raise ValueError('unsupported_multi_arrival_mode')
    conditions = value.get('additional_constraints', [])
    if not isinstance(conditions, list):
        raise ValueError('invalid_additional_constraints')
    ordinary = []
    for c in conditions:
        if not isinstance(c, dict) or set(c) != {'object', 'attribute', 'relation', 'value'}:
            raise ValueError('invalid_multi_condition_fields')
        obj, attr, relation = c['object'], c['attribute'], c['relation']
        if obj == 'place' and attr in PLACE_ATTRIBUTES:
            if relation != 'eq' or not isinstance(c['value'], str) or not c['value']:
                raise ValueError('invalid_place_equality')
        elif relation == 'in_ranges':
            if not (obj in names and attr == 'commute_min' or obj == 'activity' and attr == 'start_time'
                    or obj == 'place' and attr in PLACE_NUMERIC):
                raise ValueError('unsupported_range_attribute')
            if attr == 'price_maximum' and (not isinstance(c['value'], dict)
                    or set(c['value']) != {'currency', 'ranges'} or not isinstance(c['value']['currency'], str)
                    or not c['value']['currency']):
                raise ValueError('price_range_requires_currency')
            condition_ranges(c)
        else:
            ordinary.append(c)
    validate_constraints(ordinary, people)
    if activity.get('required_place_type') is None and not activity.get('legacy_selected_conditions') and not any(
            c['object'] == 'place' and c['attribute'] == 'service_category' for c in conditions):
        raise ValueError('multi_type_or_category_required')
    if activity.get('required_place_type') is not None and not isinstance(activity['required_place_type'], str):
        raise ValueError('invalid_required_place_type')
    return True


def route_key(person, place):
    return f"{person['departure_area']}→{place['place_id']}"


def route_options_for(routes, person, place):
    return routes.get(route_key(person, place), routes.get(f"{person['departure_area']}→{place['name']}", {}))


def _start_branches(conditions):
    rows = [c for c in conditions if c['object'] == 'activity' and c['relation'] == 'in_ranges']
    for combination in product(*(condition_ranges(c) for c in rows)):
        branch = []
        for r in combination:
            for side, relation in (('minimum', 'ge'), ('maximum', 'le')):
                value = r[side]
                if value is None:
                    continue
                if side == 'minimum':
                    bound = math.ceil(value) if r['minimum_inclusive'] else math.floor(value) + 1
                else:
                    bound = math.floor(value) if r['maximum_inclusive'] else math.ceil(value) - 1
                if not 0 <= bound < 1440:
                    break
                branch.append({'object': 'activity', 'attribute': 'start_time', 'relation': relation,
                               'value': f'{bound // 60:02d}:{bound % 60:02d}'})
            else:
                continue
            break
        else:
            yield branch


def joint_check(requirements, places, routes, target_id, *, accepted_ids=None, unavailable_ids=()):
    validate_requirements(requirements)
    conditions = requirements.get('additional_constraints', [])
    ordinary = [deepcopy(c) for c in conditions if not is_extended(c)]
    place_conditions = [c for c in conditions if c['object'] == 'place' and is_extended(c)]
    numeric = [c for c in conditions if c['attribute'] == 'commute_min' and c['relation'] == 'in_ranges']
    results = []
    for place in places:
        failures, missing = [], []
        if requirements['activity'].get('legacy_selected_conditions'):
            from .multi_entity_legacy_input import attribute_check
            legacy = attribute_check(requirements, place)
            if legacy['status'] != 'feasible':
                results.append({'place_id':place['place_id'],'name':place['name'],**legacy})
                continue
        if place['place_id'] in unavailable_ids:
            failures.append({'constraint': 'service_unavailable'})
        kind = requirements['activity'].get('required_place_type')
        if kind and not matches_place_type(place, kind):
            failures.append({'constraint': 'required_place_type', 'expected': kind,
                             'actual': place.get('primary_type')})
        for c in place_conditions:
            actual = place_value(place, c['attribute'])
            if actual is None or actual == '':
                missing.append({'field': c['attribute'], 'constraint': c})
            else:
                matched = actual == c['value'] if c['relation'] == 'eq' else contains(condition_ranges(c), actual)
                if c['attribute'] == 'price_maximum':
                    matched &= price_fact(place)[1] == c['value']['currency']
                if not matched:
                    failures.append({'constraint': c, 'actual': actual})
        row = {'place_id': place['place_id'], 'name': place['name'], 'failures': failures,
               'missing_evidence': missing, 'travel_evidence': []}
        if failures or missing:
            row['status'] = 'excluded' if failures else 'unresolved'
            results.append(row)
            continue
        local_routes = {}
        for person in requirements['participants']:
            values = route_options_for(routes, person, place)
            applicable = [c for c in numeric if c['object'] in {'all_participants', person['name']}]
            usable = {mode: v for mode, v in values.items() if type(v) in (int, float) and math.isfinite(v) and v >= 0}
            filtered = {mode: v for mode, v in usable.items() if all(contains(condition_ranges(c), v) for c in applicable)}
            if usable and not filtered:
                row['failures'].append({'constraint': 'commute_range_union', 'participant': person['name'],
                                        'actual_route_minutes': usable})
            local_routes[f"{person['departure_area']}→{place['name']}"] = filtered
        if row['failures']:
            row['status'] = 'excluded'
            results.append(row)
            continue
        base = deepcopy(requirements)
        base['additional_constraints'] = ordinary
        if base['activity'].get('required_place_type') is None:
            base['activity']['required_place_type'] = place.get('primary_type')
        alternatives = []
        for branch in _start_branches(conditions):
            base['additional_constraints'] = ordinary + branch
            checked = verify_candidate_choice(base, [place], local_routes, place['place_id'])['candidate_results'][0]
            alternatives.append(checked)
            if checked['status'] == 'feasible' and requirements['activity'].get('legacy_selected_conditions'):
                fact = place.get('_legacy_writer_venue_fact') or {}
                if fact.get('open_until'):
                    from task_module.task_types.multi_entity.solver import _clock_minutes
                    if _clock_minutes(checked['meeting_end']) > _clock_minutes(fact['open_until']):
                        checked.update(status='excluded')
                        checked['failures'].append({'constraint':'joint_time_and_open_window',
                                                   'open_until':fact['open_until']})
            if checked['status'] == 'feasible':
                break
        if not alternatives:
            row.update(status='excluded', failures=[{'constraint': 'empty_start_time_union'}])
        else:
            row = next((r for r in alternatives if r['status'] == 'feasible'),
                       next((r for r in alternatives if r['status'] == 'unresolved'), alternatives[0]))
        results.append(row)
    # Dynamic C1 requires affirmative evidence for each adopted condition.
    # Keep the full pool and the unknown facts, but do not certify a candidate
    # whose required evidence is absent. Static verification stays unchanged.
    for row in results:
        if row['status'] == 'unresolved' and row.get('missing_evidence'):
            row['status'] = 'excluded'
            row.setdefault('failures', []).extend(
                {'constraint': 'required_evidence', 'reason': 'missing_required_fact',
                 'evidence': deepcopy(gap)} for gap in row['missing_evidence'])
    accepted = [r['place_id'] for r in results if r['status'] == 'feasible']
    unresolved = [r['place_id'] for r in results if r['status'] == 'unresolved']
    desired = set(accepted_ids if accepted_ids is not None else [target_id])
    return {'scope': 'dynamic_candidate_pool_comparison', 'candidate_results': results,
            'candidate_place_ids': [p['place_id'] for p in places], 'accepted_place_ids': accepted,
            'unresolved_place_ids': unresolved, 'valid': set(accepted) == desired and not unresolved,
            'public_constraints': deepcopy(requirements)}
