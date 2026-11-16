"""Region conditions for the shared fixed-group search; no event authoring."""
from copy import deepcopy
import math

from .safety_c1_conditions import SafetySemantics, NUMERIC, canonical, export_requirements as export_common
from .multi_entity_c1_search import family
from .region_place_types import is_category, matches_type, category


def initial_requirements(source):
    saved = source['gt']['stage3_private_evidence']
    return {'activity_intent': deepcopy(saved['activity_intent']),
            'additional_constraints': [canonical(c) for c in saved['ordinary_constraints']
                                       if c.get('enabled', True)]}


def export_requirements(req):
    common = export_common(req)
    return {'activity_intent': common['activity_intent'],
            'ordinary_constraints': common['public_place_constraints']}


class RegionSemantics(SafetySemantics):
    """Reuse numeric bundles, not Safety's activity/E0/open-at-time conditions."""
    def __init__(self, source, fixed):
        self.context = source['_p1_city_context']
        self.character = source['gt'].get('character') or source['gt']['stage3_private_evidence']['character']
        self.original_intent = deepcopy(source['gt']['stage3_private_evidence']['activity_intent'])
        self.change_regional_requirement = fixed['target_selection']['change_regional_requirement']
        clock = source.get('time_context') or {}
        from task_module.task_types.region_aware.generator import _region_weekday_index, _stage3_route_index
        self.weekday = _region_weekday_index(clock) if clock.get('instruction_time') else None
        ids = {p['place_id'] for p in fixed['target_selection']['final_pool']}
        rows = [r for p in fixed.get('route_preparation', {}).get('candidates', []) for r in p.get('records', [])]
        rows += (source['gt'].get('dynamic_source_graph') or {}).get('route_records', [])
        self.route_index = _stage3_route_index({'cache': rows})
        self.records = {(r['dest_place_id'], r['mode']): r for r in rows if r.get('dest_place_id') in ids}

    def retrieval_base(self, c0, dimensions, selected_values):
        base = deepcopy(c0)
        if self.change_regional_requirement:
            # The approved first path withdraws the old concrete requirement.
            # Do not invent another natural-language capability or change its source.
            base['activity_intent']['source_backed_place_requirements'] = []
        retained, old_numeric = [], {}
        for c in base['additional_constraints']:
            kind = c['value']['type']
            if (kind == 'primary_type' and {'service_category', 'service_subtype'} & set(dimensions)
                    or kind == 'service_category' and 'service_category' in dimensions
                    or kind == 'district_name' and 'coarse_region' in dimensions
                    or kind == 'rating_band' and 'rating_band' in dimensions):
                continue
            if kind in NUMERIC:
                old_numeric.setdefault(family(c), []).append(c)
            else:
                retained.append(c)
        for dim, value in selected_values.items():
            kind = {'service_category': 'service_category', 'service_subtype': 'primary_type',
                    'coarse_region': 'district_name', 'rating_band': 'rating_band'}[dim]
            if dim == 'service_subtype' and is_category(value):
                kind = 'service_category'
            if dim == 'coarse_region':
                value = self.context['district_names'][value]
            native = {'type': kind, 'operator': 'equals', 'value': value}
            if not any(c['value'].get('type') == kind and c['value'].get('value') == value for c in retained):
                retained.append(canonical(native))
        base['additional_constraints'] = retained
        return base, old_numeric

    def scalar(self, place, obj, attr):
        if obj.startswith('route:'):
            from task_module.task_types.region_aware.generator import _stage3_route_for
            mode = obj.split(':', 1)[1]
            row = _stage3_route_for(self.route_index, self.character, place, mode)
            if not row:
                return None, None
            route = row['route']
            key = ('duration_s' if attr == 'route_duration_range' else
                   'distance_m' if mode == 'WALK' else 'walking_distance_m')
            raw = route.get(key)
            if type(raw) not in (int, float) or not math.isfinite(raw) or raw < 0:
                return None, None
            return (max(1, math.ceil(raw / 60)) if attr == 'route_duration_range' else int(raw)), None
        if attr in {'opens_by', 'closes_at_or_after'} and self.weekday is None:
            return None, None
        return super().scalar(place, obj, attr)

    def predicate(self, place, c):
        if c['relation'] == 'native' and c['value'].get('duration_basis') == 'exact_seconds':
            from task_module.task_types.region_aware.generator import _region_constraint_matches_place
            native = c['value']
            return _region_constraint_matches_place(
                place, native, character=self.character, route_index=self.route_index,
                district_names=self.context['district_names'], weekday_index=self.weekday or 0,
            ), None
        if c['relation'] != 'native' or c['value']['type'] in NUMERIC | {'rating_band'}:
            return super().predicate(place, c)
        native = c['value']
        kind = native['type']
        if kind == 'primary_type':
            return matches_type(place, native['value'])
        if kind == 'service_category':
            value = category(place)
            return (value == native['value'], value) if value else (None, None)
        from task_module.task_types.region_aware.generator import _region_constraint_matches_place, _stage3_map_details, _stage3_price_fact
        missing = (kind == 'primary_type' and not place.get('primary_type')
            or kind == 'district_name' and not place.get('district_id')
            or kind == 'service_feature' and _stage3_map_details(place).get(native['value']) is None)
        if missing:
            return None, None
        if kind == 'price_target_amount':
            low, high, currency = _stage3_price_fact(place)
            if low is None or high is None or not currency:
                return None, None
        if kind not in {'primary_type', 'district_name', 'service_feature', 'price_target_amount'}:
            raise ValueError('unsupported_region_C1_condition:' + kind)
        return _region_constraint_matches_place(place, native, character=self.character, route_index=self.route_index,
            district_names=self.context['district_names'], weekday_index=self.weekday or 0), None

    def regional_support(self, place, req):
        conditions = req['activity_intent']['source_backed_place_requirements']
        if not conditions:
            return True
        if conditions != self.original_intent['source_backed_place_requirements']:
            raise ValueError('region_replacement_capability_has_no_registered_predicate')
        if self.context.get('regional_retrieval_error'):
            return None
        return place['place_id'] in self.context['regional_place_ids']

    def check(self, req, places, routes, target_id, *, accepted_ids=None):
        rows = []
        for p in places:
            tests = [{'key': 'regional_derived_requirement',
                'condition': deepcopy(req['activity_intent']['source_backed_place_requirements']),
                'satisfied': self.regional_support(p, req)}]
            for i, c in enumerate(req['additional_constraints']):
                match, actual = self.predicate(p, c)
                tests.append({'key': f'condition_{i}', 'condition': deepcopy(c), 'actual': actual, 'satisfied': match})
            missing = [t for t in tests if t['satisfied'] is None]
            for t in missing:
                t.update(satisfied=False, reason='missing_required_evidence')
            failed = [t for t in tests if t['satisfied'] is False]
            rows.append({'place_id': p['place_id'], 'name': p['name'], 'checks': tests,
                         'status': 'excluded' if failed else 'feasible', 'failures': failed, 'missing_evidence': missing})
        accepted = [r['place_id'] for r in rows if r['status'] == 'feasible']
        return {'scope': 'complete_region_retrieval_pool', 'candidate_results': rows,
                'candidate_place_ids': [p['place_id'] for p in places], 'accepted_place_ids': accepted,
                'unresolved_place_ids': [], 'valid': set(accepted) == set(accepted_ids or [target_id])}
