"""Safety-only C1 predicates; native source semantics with bounded numeric unions."""
from copy import deepcopy
import math

from .numeric_ranges import contains, range_options
from .multi_entity_c1_search import family, signature
from .p1_direction import normalize_candidate
from task_module.task_types.region_aware.generator import (
    _region_constraint_matches_place, _region_opening_intervals, _region_weekday_index,
    _stage3_map_details, _stage3_price_fact,
)
from task_module.task_types.safety_planning.opening_hours import open_at

NUMERIC = {'route_duration_range', 'walking_distance_range', 'price_maximum', 'rating',
           'opens_by', 'closes_at_or_after'}
META = {'actual_value', 'source_minimum', 'source_maximum'}


def native_condition(raw):
    return {k: deepcopy(v) for k, v in raw.items() if k not in META}


def canonical(raw):
    c = native_condition(raw)
    kind = c['type']
    obj = 'route:' + c['transportation_mode'] if kind in {'route_duration_range', 'walking_distance_range'} else 'place'
    attr = kind + ':' + c['value'] if kind == 'service_feature' else kind
    return {'object': obj, 'attribute': attr, 'relation': 'native', 'value': c}


def initial_requirements(source, fixed):
    d = source['gt']['safety_choice']
    result = {'activity_intent': deepcopy(d['activity_intent']),
        'use_time': fixed['initial_safety_effects']['at_time'],
        'additional_constraints': [canonical(c) for c in d['public_place_constraints'] if c.get('enabled', True)]}
    origin = (d.get('task_context') or {}).get('starting_place')
    if origin:
        result['starting_place'] = deepcopy(origin)
    return result


def export_requirements(req):
    conditions = []
    for c in req['additional_constraints']:
        if c['relation'] == 'native':
            conditions.append(deepcopy(c['value']))
        else:
            kind = c['attribute']
            value = c['value']
            out = {'type': kind, 'operator': 'in_ranges',
                'ranges': deepcopy(value['ranges'] if isinstance(value, dict) else value)}
            if c['object'].startswith('route:'):
                out['transportation_mode'] = c['object'].split(':', 1)[1]
                out['origin_relation'] = 'starting_place_to_target'
                out['unit'] = 'minute' if kind == 'route_duration_range' else 'meter'
            elif kind == 'price_maximum':
                out['unit'] = value['currency']
            elif kind in {'opens_by', 'closes_at_or_after'}:
                out['unit'] = 'minute_of_day'
            conditions.append(out)
    return {'activity_intent': deepcopy(req['activity_intent']), 'public_place_constraints': conditions,
            **{k: deepcopy(req[k]) for k in ('use_time', 'starting_place') if k in req}}


def internal_requirements(value):
    result = {k: deepcopy(v) for k, v in value.items() if k != 'public_place_constraints'}
    conditions = []
    for raw in value['public_place_constraints']:
        if not raw.get('enabled', True):
            continue
        if raw.get('operator') == 'in_ranges':
            kind = raw['type']
            ranges = deepcopy(raw['ranges'])
            conditions.append({'object': 'route:' + raw['transportation_mode']
                if kind in {'route_duration_range', 'walking_distance_range'} else 'place',
                'attribute': kind, 'relation': 'in_ranges', 'value':
                {'currency': raw['unit'], 'ranges': ranges} if kind == 'price_maximum' else ranges})
        else:
            conditions.append(canonical(raw))
    result['additional_constraints'] = conditions
    return result


def validate_requirements(value, original):
    """Whole Safety C replacement, retaining the fixed use time and origin."""
    if not isinstance(value, dict) or set(value) != set(original):
        return False
    editable = {'activity_intent', 'public_place_constraints'}
    if any(value[k] != original[k] for k in original if k not in editable):
        return False
    activity = value.get('activity_intent')
    old = original['activity_intent']
    if (not isinstance(activity, dict) or set(activity) != set(old)
            or not isinstance(activity.get('service_type'), str) or not activity['service_type'].strip()
            or any(activity[k] != old[k] for k in old if k != 'service_type')):
        return False
    if not isinstance(value.get('public_place_constraints'), list):
        return False
    known = NUMERIC | {'primary_type', 'district_name', 'service_feature', 'price_target_amount', 'rating_band'}
    common = {'type', 'operator', 'constraint_id', 'enabled', 'value', 'minimum', 'maximum',
              'unit', 'transportation_mode', 'origin_relation', 'ranges', 'weekday_index'}
    try:
        from .numeric_ranges import normalize_ranges
        for c in value['public_place_constraints']:
            if not isinstance(c, dict) or set(c) - common or c.get('type') not in known:
                return False
            if 'enabled' in c and type(c['enabled']) is not bool:
                return False
            kind = c['type']
            if 'weekday_index' in c and (kind not in {'opens_by','closes_at_or_after'}
                    or type(c['weekday_index']) is not int or not 0 <= c['weekday_index'] <= 6):
                return False
            if kind in {'route_duration_range', 'walking_distance_range'}:
                if c.get('transportation_mode') not in {'WALK', 'DRIVE', 'TRANSIT', 'BICYCLE'}:
                    return False
                if c.get('origin_relation', 'starting_place_to_target') != 'starting_place_to_target':
                    return False
                if c.get('unit') != ('minute' if kind == 'route_duration_range' else 'meter'):
                    return False
            if c.get('operator') == 'in_ranges':
                if kind not in NUMERIC or not 1 <= len(c['ranges']) <= 3:
                    return False
                normalize_ranges(c['ranges'])
            elif kind in {'route_duration_range', 'walking_distance_range'}:
                normalize_ranges([{'minimum': c['minimum'], 'maximum': c['maximum']}])
                if c['minimum'] is None or c['maximum'] is None:
                    return False
            elif kind in {'rating', 'price_maximum', 'price_target_amount', 'opens_by', 'closes_at_or_after'}:
                if type(c.get('value')) not in (int, float, str) or not math.isfinite(float(c['value'])) or float(c['value']) < 0:
                    return False
            elif not isinstance(c.get('value'), str) or not c['value'].strip():
                return False
            if kind.startswith('price_') and (not isinstance(c.get('unit'), str) or not c['unit']):
                return False
            if kind == 'rating_band' and c['value'] not in {'below_3_5', '3_5_to_3_9', '4_0_to_4_4', '4_5_plus'}:
                return False
        internal_requirements(value)
    except (KeyError, TypeError, ValueError, OverflowError):
        return False
    return True


class SafetySemantics:
    search_valid_base = True
    def __init__(self, source, fixed):
        self.source = source
        self.d = source['gt']['safety_choice']
        self.overlay = fixed['initial_safety_effects']
        self.time = self.overlay['at_time']
        self.weekday = _region_weekday_index({'instruction_time': self.time})
        self.states = {p['place_id']: p for p in self.overlay['pool_after']}
        self.records = {(r['dest_place_id'], r['mode']): r for r in self.overlay['effective_route_records']}
        context = source['_p1_city_context']
        # Exact same frozen capability match as retrieval, evaluated per requested activity.
        self.context = context
        self.support = {}

    def supports(self, place, category):
        key = (place['place_id'], category)
        if key not in self.support:
            from task_module.task_types.safety_planning.activity_matching import match_activity
            try:
                match_activity(places=[place], services=self.context.get('services', []),
                               target_id=place['place_id'], selected_service_type=category)
                self.support[key] = True
            except ValueError:
                self.support[key] = False
        return self.support[key]

    def retrieval_base(self, c0, dimensions, selected_values):
        base = deepcopy(c0)
        old_numeric, retained = {}, []
        for c in base['additional_constraints']:
            native = c['value']
            kind = native['type']
            if (kind == 'primary_type' and 'service_subtype' in dimensions
                    or kind == 'district_name' and 'coarse_region' in dimensions
                    or kind == 'rating_band' and 'rating_band' in dimensions):
                continue
            if kind in NUMERIC:
                old_numeric.setdefault(family(c), []).append(c)
            else:
                retained.append(c)
        if 'service_category' in selected_values:
            base['activity_intent']['service_type'] = selected_values['service_category']
        for dim, value in selected_values.items():
            if dim == 'service_category':
                continue
            if dim == 'coarse_region':
                value = self.context['district_names'][value]
            native = {'type': {'service_subtype': 'primary_type', 'coarse_region': 'district_name',
                               'rating_band': 'rating_band'}[dim], 'operator': 'equals', 'value': value}
            if not any(c['value'].get('type') == native['type'] and c['value'].get('value') == value for c in retained):
                retained.append(canonical(native))
        base['additional_constraints'] = retained
        return base, old_numeric

    def scalar(self, place, obj, attr):
        if obj.startswith('route:'):
            mode = obj.split(':', 1)[1]
            row = self.records.get((place['place_id'], mode))
            if not row or (row.get('route') or {}).get('available') is False:
                return None, None
            if attr == 'route_duration_range':
                facts = next((r for r in self.states[place['place_id']]['routes'] if r['mode'] == mode), None)
                if facts is None:
                    return None, None
                if 'effective_duration_min' in facts:
                    return facts['effective_duration_min'], None
                # Archived intermediate outputs have seconds only. Integer-minute
                # delays commute with Safety's ceil conversion; do not apply E0 here.
                if facts.get('delay_minutes', 0) % 1:
                    return None, None
                return math.ceil(facts['effective_duration_s'] / 60), None
            raw = row['route'].get('distance_m' if mode == 'WALK' else 'walking_distance_m')
            return (int(raw), None) if raw is not None else (None, None)
        if attr == 'rating':
            raw = place.get('rating', (place.get('map_projection') or {}).get('rating'))
            return (raw, None) if type(raw) in (int, float) and math.isfinite(raw) else (None, None)
        if attr == 'price_maximum':
            low, high, currency = _stage3_price_fact(place)
            return (float(high), currency) if high is not None else (None, currency)
        if attr in {'opens_by', 'closes_at_or_after'}:
            intervals = _region_opening_intervals(place, self.weekday)
            if not intervals:
                return None, None
            return (min(a for a, b in intervals) if attr == 'opens_by' else max(b for a, b in intervals)), None
        return None, None

    def predicate(self, place, c):
        if c['relation'] == 'in_ranges':
            value, currency = self.scalar(place, c['object'], c['attribute'])
            if value is None:
                if c['attribute'] == 'price_maximum':
                    return False, {'reason': 'missing_price_fact'}
                return None, None
            ranges = c['value']
            if isinstance(ranges, dict):
                if currency != ranges['currency']:
                    return False, {'value': value, 'currency': currency}
                ranges = ranges['ranges']
            return contains(ranges, value), value
        native = c['value']
        kind = native['type']
        if kind in {'route_duration_range', 'walking_distance_range', 'price_maximum', 'rating', 'opens_by', 'closes_at_or_after'}:
            value, currency = self.scalar(place, c['object'], kind)
            if value is None:
                if kind == 'price_maximum':
                    return False, {'reason': 'missing_price_fact'}
                return None, None
            if kind in {'route_duration_range', 'walking_distance_range'}:
                return native['minimum'] <= value <= native['maximum'], value
            if kind == 'price_maximum' and currency != native.get('unit'):
                return False, {'value': value, 'currency': currency}
            return (value >= float(native['value']) if kind == 'closes_at_or_after' else value <= float(native['value'])), value
        if kind == 'rating_band':
            value = normalize_candidate(place)['rating_band']
            return (value == native['value'], value) if value else (None, None)
        if kind == 'primary_type' and not place.get('primary_type'):
            return None, None
        if kind == 'district_name' and not place.get('district_id'):
            return None, None
        if kind == 'service_feature' and _stage3_map_details(place).get(native['value']) is None:
            return None, None
        if kind == 'price_target_amount':
            low, high, currency = _stage3_price_fact(place)
            if low is None or high is None or not currency:
                return False, {'reason': 'missing_price_fact'}
        known = {'primary_type', 'district_name', 'service_feature', 'price_target_amount'}
        if kind not in known:
            raise ValueError('unsupported_safety_c1_condition:' + kind)
        value = _region_constraint_matches_place(place, native, character=self.d['character'], route_index={},
            district_names=self.context['district_names'], weekday_index=self.weekday)
        return value, None

    def check(self, req, places, routes, target_id, *, accepted_ids=None):
        rows = []
        for p in places:
            tests = [
                {'key': 'activity_capability', 'satisfied': self.supports(p, req['activity_intent']['service_type'])},
                {'key': 'available_after_E0', 'satisfied': not self.states[p['place_id']]['unavailable']},
                {'key': 'open_at_task_time', 'satisfied': self.states[p['place_id']]['open_at_task_time']
                 if 'open_at_task_time' in self.states[p['place_id']] else open_at(p, self.time)},
            ]
            for i, condition in enumerate(req['additional_constraints']):
                matched, actual = self.predicate(p, condition)
                tests.append({'key': f'condition_{i}', 'condition': deepcopy(condition), 'actual': actual, 'satisfied': matched})
            missing = [t for t in tests if t['satisfied'] is None]
            # A used condition needs affirmative evidence. Preserve the evidence
            # gap separately; this does not assert a real-world closed state.
            for test in missing:
                test['satisfied'] = False
                test['reason'] = 'missing_required_evidence'
            failed = [t for t in tests if t['satisfied'] is False]
            rows.append({'place_id': p['place_id'], 'name': p['name'], 'checks': tests,
                'status': 'excluded' if failed else 'feasible',
                'failures': failed, 'missing_evidence': missing})
        accepted = [r['place_id'] for r in rows if r['status'] == 'feasible']
        unresolved = [r['place_id'] for r in rows if r['status'] == 'unresolved']
        desired = set(accepted_ids if accepted_ids is not None else [target_id])
        return {'scope': 'dynamic_candidate_pool_comparison', 'candidate_results': rows,
            'candidate_place_ids': [p['place_id'] for p in places], 'accepted_place_ids': accepted,
            'unresolved_place_ids': unresolved, 'valid': set(accepted) == desired and not unresolved}

    def numeric_domain(self, base, old_numeric, places, routes, desired):
        options = {signature(v): deepcopy(v) for v in old_numeric.values()}
        attributes = [('place', 'rating'), ('place', 'price_maximum'), ('place', 'opens_by'), ('place', 'closes_at_or_after')]
        modes = sorted({mode for pid, mode in self.records})
        attributes += [(f'route:{m}', attr) for m in modes for attr in ('route_duration_range', 'walking_distance_range')]
        for obj, attr in attributes:
            values = {p['place_id']: self.scalar(p, obj, attr) for p in places}
            if any(values[pid][0] is None for pid in desired):
                continue
            currency = None
            if attr == 'price_maximum':
                currencies = {values[pid][1] for pid in desired}
                if len(currencies) != 1 or not next(iter(currencies)):
                    continue
                currency = next(iter(currencies))
            observed = [v for v, cur in values.values() if v is not None and (not currency or cur == currency)]
            for ranges in range_options([values[pid][0] for pid in desired], observed):
                value = {'currency': currency, 'ranges': ranges} if currency else ranges
                bundle = [{'object': obj, 'attribute': attr, 'relation': 'in_ranges', 'value': value}]
                options[signature(bundle)] = bundle
        return [options[k] for k in sorted(options)]
