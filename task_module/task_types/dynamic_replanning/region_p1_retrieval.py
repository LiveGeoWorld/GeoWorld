"""Region direction -> complete retrieval pool -> fixed group; no C1/events."""
from copy import deepcopy

from .p1_retrieval import select_city_p1, select_with_direction_repair
from .p1_direction_agent import region_direction_errors
from .region_place_types import matches_type, dimension_matches, is_category, category


ROUTE_TYPES = {'route_duration_range', 'walking_distance_range', 'walking_distance_preference'}


def check_attributes(place, constraints, dimensions, context):
    """Keep actual unchanged C0 attributes; leave route bounds to C1/events."""
    from task_module.task_types.region_aware.generator import _region_constraint_matches_place
    failures = []
    for condition in constraints:
        if not condition.get('enabled', True) or condition['type'] in ROUTE_TYPES:
            continue
        kind = condition['type']
        if kind == 'primary_type' and {'service_category', 'service_subtype'} & set(dimensions):
            continue
        if kind == 'service_category' and 'service_category' in dimensions:
            continue
        if kind == 'district_name' and 'coarse_region' in dimensions:
            continue
        if kind not in {'primary_type', 'service_category', 'district_name', 'service_feature', 'price_maximum',
                        'price_target_amount', 'opens_by', 'closes_at_or_after'}:
            return {'status': 'unresolved', 'reason': 'unmapped_region_retrieval_condition',
                    'constraint': deepcopy(condition)}
        match = (category(place) == condition['value'] if kind == 'service_category' else
                 matches_type(place, condition['value'])[0] if kind == 'primary_type' else
                 _region_constraint_matches_place(place, condition, **context))
        if not match:
            failures.append(deepcopy(condition))
    return {'status': 'excluded' if failures else 'feasible', 'unsatisfied_conditions': failures,
            'scope': 'actual_retained_C0_attributes_not_route_bounds_or_C1'}


def prepare_routes(pool, *, character, constraints, cache, resolver, required_count):
    """Use cached supported modes first, fill only enough for the fixed group."""
    from task_module.task_types.region_aware.generator import _character_route_endpoint
    modes = {c['transportation_mode'] for c in constraints
             if c.get('enabled', True) and c['type'] in ROUTE_TYPES}
    if not modes:
        return {'status': 'ready', 'required_modes': [], 'required_candidate_count': required_count,
                'selectable_place_ids': [p['place_id'] for p in pool], 'candidates': [],
                'supplementation_attempts': [], 'scope': 'no_adopted_route_condition'}
    if cache is None:
        return {'status': 'evidence_unresolved', 'reason': 'region_required_route_cache_missing'}
    origin = _character_route_endpoint(character)
    rows, missing, supplements = {}, {}, []

    def usable(row, mode):
        route = (row or {}).get('route') or {}
        if not row or route.get('available') is False:
            return False
        fields = set()
        for c in constraints:
            if c.get('enabled', True) and c['type'] in ROUTE_TYPES and c['transportation_mode'] == mode:
                fields.add('duration_s' if c['type'] == 'route_duration_range' else
                           'distance_m' if mode == 'WALK' else 'walking_distance_m')
        return all(type(route.get(f)) in (int, float) and route[f] >= 0 for f in fields)

    for place in pool:
        pid = place['place_id']
        rows[pid], missing[pid] = [], []
        for mode in sorted(modes):
            row = cache.get(origin, place, mode)
            if usable(row, mode):
                rows[pid].append(deepcopy(row))
            else:
                missing[pid].append(mode)
    errors = []
    for place in pool:
        if sum(not v for v in missing.values()) >= required_count:
            break
        pid = place['place_id']
        for mode in list(missing[pid]):
            if resolver is None:
                continue
            try:
                row = resolver(origin, place, mode)
                supplements.append({'place_id': pid, 'mode': mode,
                                    'route_id': (row or {}).get('route_id')})
                if usable(row, mode):
                    rows[pid].append(deepcopy(row))
                    missing[pid].remove(mode)
                else:
                    errors.append({'place_id': pid, 'mode': mode, 'reason': 'no_usable_route_evidence'})
            except Exception as exc:
                errors.append({'place_id': pid, 'mode': mode, 'reason': str(exc)})
    selectable = [p['place_id'] for p in pool if not missing[p['place_id']]]
    return {'status': 'ready' if len(selectable) >= required_count else 'evidence_unresolved',
            'reason': None if len(selectable) >= required_count else 'region_required_routes_not_ready',
            'required_modes': sorted(modes), 'required_candidate_count': required_count,
            'selectable_place_ids': selectable, 'supplementation_attempts': supplements, 'errors': errors,
            'candidates': [{'place_id': p['place_id'], 'records': rows[p['place_id']],
                            'missing_modes': missing[p['place_id']]} for p in pool],
            'scope': 'route_evidence_coverage_not_current_bound_feasibility'}


def retrieve_group(source, rng, direction_agent=None, *, route_resolver=None):
    from .transition_builder import _target_complexity
    from .direction_payloads import single_place_direction_payload
    from .construction_retry import identity_key
    from .region_constraints import read_ordinary_constraints
    from .frozen_assets import region_actor, route_cache_at
    from .route_authoring import current_authoring
    from task_module.task_types.region_aware.generator import _region_weekday_index

    gt, ctx = source['gt'], source['_p1_city_context']
    saved = gt.get('stage3_private_evidence') or {}
    p0_id = (saved.get('target') or {}).get('place_id')
    places = sorted(deepcopy(ctx['places']), key=lambda p: str(p['place_id']))
    p0 = next((p for p in places if p['place_id'] == p0_id), None)
    if p0 is None:
        return {'valid': False, 'reason': 'region_p0_missing_from_frozen_city'}
    if 'ordinary_constraints' not in saved:
        return {'valid': False, 'reason': 'saved_region_C0_conditions_missing'}
    constraints = read_ordinary_constraints(saved)
    character = region_actor(gt.get('character') or saved.get('character') or {})
    weekday = (_region_weekday_index(source.get('time_context') or {})
               if any(c['type'] in {'opens_by', 'closes_at_or_after'} for c in constraints) else 0)
    attribute_context = {'character': character, 'route_index': {},
                         'district_names': ctx['district_names'], 'weekday_index': weekday}
    complexity = _target_complexity(source, rng)
    payload = single_place_direction_payload(source, p0, complexity)
    initial = source.get('p1_direction')
    if not isinstance(initial, dict) and direction_agent is not None:
        initial = direction_agent.choose(payload)
    excluded = (source.get('_construction_retry') or {}).get('excluded', set())
    excluded_ids = [p['place_id'] for p in places
        if any(identity_key(identity) in excluded for identity in
               ({'place_id': p['place_id']}, {'place_ids': [p['place_id']]}))]
    authoring = current_authoring()
    cache = None
    if any(c.get('enabled', True) and c['type'] in ROUTE_TYPES for c in constraints):
        if ctx.get('route_cache_path'):
            cache = (authoring.cache_at(ctx['route_cache_path']) if authoring else
                     route_cache_at(ctx['route_cache_path']))
    if route_resolver is None and authoring is not None:
        route_resolver = lambda a, b, mode: authoring.lookup(cache, a, b, mode)
    prepared = {}

    def select(direction):
        errors = region_direction_errors(direction)
        if errors:
            return {'valid': False, 'reason': 'invalid_region_direction', 'issues': errors}
        changed = direction['change_regional_requirement']
        scope = 'frozen_city_world' if changed else 'original_complete_R_positive_pool'
        if not changed and ctx.get('regional_retrieval_error'):
            return {'valid': False, 'reason': 'retained_c_evidence_unresolved',
                    'retrieval_scope': scope, 'diagnostic': ctx['regional_retrieval_error']}
        r_ids = set(ctx['regional_place_ids'])
        universe = places if changed else [p for p in places if p['place_id'] in r_ids]
        k = direction['k']
        category_scope = bool({'service_category', 'service_subtype'} & set(direction['change_dimensions'])) or any(
            c.get('enabled', True) and (c['type'] == 'service_category' or
                c['type'] == 'primary_type' and is_category(c.get('value')))
            for c in constraints)

        def prepare(pool):
            key = (tuple(p['place_id'] for p in pool), k)
            if key not in prepared:
                prepared[key] = prepare_routes(pool, character=character, constraints=constraints,
                    cache=cache, resolver=route_resolver, required_count=k + 1)
            return deepcopy(prepared[key])

        result = select_city_p1(places=universe, p0=p0,
            change_dimensions=direction['change_dimensions'], rng=rng,
            check_retained=lambda p, dims: check_attributes(p, constraints, dims, attribute_context),
            excluded_ids=excluded_ids, minimum_candidates=k + 1, prepare_pool=prepare,
            allow_empty_direction=True, dimension_match=dimension_matches, include_p0_in_pool=category_scope)
        return {**result, 'retrieval_scope': scope, 'scope_place_ids': [p['place_id'] for p in universe]}

    result = select_with_direction_repair(initial_direction=initial, agent=direction_agent,
                                          payload=payload, select=None, select_direction=select)
    if not result.get('valid'):
        return result
    p1 = result['selected_place']['place_id']
    effective = result['direction_output']
    distractors = rng.sample(sorted(p['place_id'] for p in result['selectable_pool'] if p['place_id'] != p1),
                             effective['k'])
    return {'valid': True, 'base_task_type': 'region_aware', 'stage': 'fixed_region_target_group',
        'ready_for_c1': True, 'ready_for_event_generation': False,
        'baseline_solution': {'solver': 'inherited_static_gt', 'place_id': p0_id,
                              'expected_feasible': True, 'constraints': deepcopy(constraints)},
        'route_preparation': result['pool_preparation'],
        'target_selection': {'selected_p1_place_id': p1, 'selected_p1_place_ids': [p1],
            'selected_p1_identity': {'place_ids': [p1]}, 'fixed_before_delta': True,
            'fixed_distractor_place_ids': distractors, 'effective_k': effective['k'],
            'change_regional_requirement': effective['change_regional_requirement'],
            'selection_source': result['retrieval_scope'],
            'selection_mode': 'seeded_dimension_values_then_seeded_poi', 'complexity': complexity,
            'agent_output': result['agent_direction_output'], 'effective_direction': effective,
            'change_dimensions': effective['change_dimensions'], 'selected_values': result['selected_values'],
            'excluded_p1_place_ids': sorted(set(excluded_ids) | {p0_id}), 'final_pool': result['final_pool'],
            'final_pool_count': len(result['final_pool']), 'minimum_candidate_count': effective['k'] + 1,
            'selectable_pool': result['selectable_pool'], 'eligible_pois': result['all_eligible_pois'],
            'scope_place_ids': result['scope_place_ids'], 'retrieval_audit': result['audit'],
            'direction_attempts': result['direction_attempts'], 'k_zero_fallback': result.get('k_zero_fallback')},
        'constraint_states': {'initial': {'effective_constraints': constraints,
            'regional_requirement': deepcopy(saved.get('activity_intent') or {}),
            'regional_source': deepcopy(saved.get('selected_regional_rule') or {})}}}
