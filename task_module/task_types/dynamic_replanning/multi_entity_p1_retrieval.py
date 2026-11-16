"""Multi-Entity city retrieval stage, also used by the fixed-group C1 pipeline.

The caller supplies frozen city facts via _p1_city_context. No original C0,
GT or public schema is changed by this retrieval helper.
"""
from copy import deepcopy
from task_module.task_types.multi_entity.type_facts import matches_place_type

from .multi_entity_direction import selected_c0, original_p0_place_id, build_direction_payload
from .p1_retrieval import select_city_p1, select_with_direction_repair


def check_retrieval_attributes(c0, place, dimensions):
    """Apply actual retained place predicates, not background or time solving."""
    changing_type = bool({'service_category', 'service_subtype'} & set(dimensions))
    failures, missing = [], []
    if c0['activity'].get('legacy_selected_conditions'):
        from .multi_entity_legacy_input import attribute_check
        legacy = attribute_check(c0, place)
        if legacy['status'] != 'feasible':
            return legacy
    if not changing_type:
        required = c0['activity']['required_place_type']
        if required is not None and not matches_place_type(place, required):
            failures.append({'constraint': 'required_place_type', 'expected': required,
                             'actual': place.get('primary_type')})
    for c in c0.get('additional_constraints', []):
        if c['object'] != 'place':
            continue
        # Do not silently discard or reinterpret an additional type predicate.
        if changing_type:
            return {'status': 'unresolved', 'reason': 'additional_place_type_change_mapping_unresolved',
                    'constraint': deepcopy(c)}
        values = place.get('types') or (place.get('map_projection') or {}).get('types')
        if not isinstance(values, list):
            missing.append('types')
        elif c['value'] not in values:
            failures.append({'constraint': deepcopy(c), 'actual': values})
    return {'status': 'excluded' if failures else 'unresolved' if missing else 'feasible',
            'failures': failures, 'missing_evidence': missing,
            'scope': 'retrieval_attributes_only_not_C1_feasibility'}


def prepare_selected_routes(source, p1, c0, cache, resolver=None, *, acquire=True):
    """Reuse records; supplement misses without changing P1 or applying time C."""
    from task_module.task_types.route_planning.sampler import RouteSampler
    from .route_authoring import current_authoring
    authoring = current_authoring()
    if acquire and resolver is None and authoring is not None:
        resolver = lambda a, b, mode: authoring.lookup(cache, a, b, mode)
    people = {p['name']: p for p in source['gt']['participants']}
    rows, missing, errors = [], [], []
    for person in c0['participants']:
        saved = people[person['name']]
        origin = {'place_id': saved['home_place_id'], 'name': saved.get('home_place_name') or person['name'],
                  'location': {'lat': saved['home_lat'], 'lng': saved['home_lng']}}
        allowed = set(c0['activity'].get('allowed_travel_modes', ('WALK', 'TRANSIT', 'DRIVE')))
        for c in c0.get('additional_constraints', []):
            if c['object'] in ('all_participants', person['name']) and c['attribute'] == 'travel_mode':
                allowed &= set(c['value'])
        records = []
        for mode in sorted(allowed):
            row = cache.get(origin, p1, mode)
            if row:
                records.append(deepcopy(row))
        if not records:
            modes = [m for m in RouteSampler._modes_for_distance(RouteSampler.distance(origin, p1)) if m in allowed]
            if not modes:
                modes = sorted(allowed)
            if not modes:
                errors.append({'participant': person['name'], 'reason': 'no_allowed_travel_mode'})
            for mode in modes:
                if not acquire or resolver is None:
                    missing.append({'participant': person['name'], 'origin_place_id': origin['place_id'],
                                    'dest_place_id': p1['place_id'], 'mode': mode})
                    continue
                try:
                    row = resolver(origin, p1, mode)
                    if not row or row.get('api_error'):
                        raise ValueError('route_acquisition_returned_no_evidence')
                    records.append(deepcopy(row))
                except Exception as exc:
                    errors.append({'participant': person['name'], 'mode': mode,
                                   'reason': str(exc), 'error_type': type(exc).__name__})
        usable = any((r.get('route') or {}).get('available') is not False
                     and type((r.get('route') or {}).get('duration_s')) in (int, float)
                     and (r.get('route') or {})['duration_s'] >= 0 for r in records)
        rows.append({'participant': person['name'], 'records': records, 'usable_route': usable})
    return {'status': ('acquisition_failed' if errors else 'acquisition_required' if missing else
                       'ready' if all(r['usable_route'] for r in rows) else 'route_evidence_unusable'),
            'participants': rows, 'missing': missing, 'errors': errors,
            'scope': 'route_evidence_only_not_final_feasibility'}


def prepare_pool_routes(source, pool, p1, k, c0, cache, resolver=None):
    """Read the entire concrete pool, then supplement only its missing coverage.

    Cover P1 first and reuse all existing evidence before acquiring anything.
    Preparing routes does not designate the final C1 distractor set.
    """
    by_id = {p['place_id']: p for p in pool}
    evidence = {pid: prepare_selected_routes(source, p, c0, cache, acquire=False)
                for pid, p in by_id.items()}

    def sufficient():
        return (evidence[p1['place_id']]['status'] == 'ready'
                and sum(r['status'] == 'ready' for r in evidence.values()) >= k + 1)

    attempted = []
    for pid in [p1['place_id'], *sorted(set(by_id) - {p1['place_id']})]:
        if sufficient():
            break
        if evidence[pid]['status'] != 'acquisition_required':
            continue
        attempted.append(pid)
        evidence[pid] = prepare_selected_routes(source, by_id[pid], c0, cache, resolver)
    ready = [pid for pid, row in evidence.items() if row['status'] == 'ready']
    status = ('ready' if sufficient() else
              'acquisition_failed' if any(r['status'] == 'acquisition_failed' for r in evidence.values()) else
              'acquisition_required' if any(r['status'] == 'acquisition_required' for r in evidence.values()) else
              'route_evidence_insufficient')
    return {'status': status, 'required_candidate_count': k + 1,
            'pool_count': len(pool), 'route_ready_candidate_count': len(ready),
            'route_ready_place_ids': ready, 'p1_route_ready': p1['place_id'] in ready,
            'candidates': [{'place_id': pid, **row} for pid, row in evidence.items()],
            'supplementation_attempt_place_ids': attempted,
            'scope': 'route_coverage_not_C1_feasibility_or_final_distractor_selection'}


def select_target(source, rng, direction_agent, *, route_resolver=None, prepare_routes=True, construct_c1=None):
    from .transition_builder import _target_complexity
    from .frozen_assets import route_cache_at
    from .construction_retry import identity_key
    context, gt = source['_p1_city_context'], source['gt']
    from .multi_entity_legacy_input import runtime_c0
    c0 = runtime_c0(source)
    if not c0.get('activity'):
        return {'valid': False, 'reason': 'legacy_multi_entity_C0_adapter_requires_discussion'}
    places = deepcopy(context['places'])
    p0_id = original_p0_place_id(gt)
    p0 = next((p for p in places if p['place_id'] == p0_id), None)
    if p0 is None:
        return {'valid': False, 'reason': 'p0_missing_from_city_world'}
    complexity = _target_complexity(source, rng)
    payload = build_direction_payload(source, p0, complexity)
    initial = source.get('p1_direction')
    if not isinstance(initial, dict) and direction_agent is not None:
        initial = direction_agent.choose(payload)
    excluded = (source.get('_construction_retry') or {}).get('excluded', set())
    excluded_ids = [p['place_id'] for p in places if identity_key({'place_id': p['place_id']}) in excluded]

    def select(dimensions, k):
        return select_city_p1(places=places, p0=p0, change_dimensions=dimensions,
                              rng=rng, check_retained=lambda p, dims: check_retrieval_attributes(c0, p, dims),
                              excluded_ids=excluded_ids, minimum_candidates=k + 1)

    def package(result):
        p1 = result['selected_place']
        from .route_authoring import current_authoring
        authoring = current_authoring()
        cache = (authoring.cache_at(context['route_cache_path']) if authoring else
                 route_cache_at(context['route_cache_path']))
        k = result['direction_output']['k']
        routes = (prepare_pool_routes(source, result['final_pool'], p1, k, c0, cache, route_resolver)
                  if prepare_routes else {'status': 'not_prepared', 'candidates': []})
        selected_routes = next((r for r in routes['candidates'] if r['place_id'] == p1['place_id']),
                               {'status': 'not_prepared'})
        return {'valid': True, 'base_task_type': 'multi_entity', 'stage': 'fixed_p1_only',
                'route_preparation': selected_routes, 'route_pool_preparation': routes,
                'ready_for_c1': routes['status'] == 'ready',
                'baseline_solution': {'place_id': p0_id, 'expected_feasible': gt.get('expected_feasible'),
                                      'constraints': deepcopy(gt.get('constraints') or {})},
                'target_selection': {'selected_p1_place_id': p1['place_id'], 'selected_p1_identity': {'place_id': p1['place_id']},
                                     'fixed_before_delta': True, 'selection_source': 'frozen_city_world',
                                     'selection_mode': 'seeded_dimension_values_then_seeded_poi',
                                     'complexity': complexity, 'change_dimensions': result['direction_output']['change_dimensions'],
                                     'agent_output': result['agent_direction_output'],
                                     'effective_direction': result['direction_output'],
                                     'excluded_p1_place_ids': sorted(excluded_ids),
                                     'k_zero_fallback': result.get('k_zero_fallback'),
                                     'candidate_count': len(result['all_eligible_pois']),
                                     'minimum_candidate_count': k + 1, 'final_pool_count': len(result['final_pool']),
                                     'selected_values': result['selected_values'],
                                     'eligible_pois': result['all_eligible_pois'], 'final_pool': result['final_pool'],
                                     'retrieval_audit': result['audit'], 'direction_attempts': result.get('direction_attempts', [])},
                'constraint_states': {'initial': {'effective_constraints': deepcopy(gt.get('constraints') or {}),
                                                 'participants': deepcopy(gt['participants'])}}}

    def select_and_construct(direction):
        result = select(direction['change_dimensions'], direction['k'])
        if not result.get('valid'):
            return result
        prepared = package({**result, 'direction_output': direction, 'agent_direction_output': direction})
        return construct_c1(prepared)

    result = select_with_direction_repair(initial_direction=initial, agent=direction_agent,
                                         payload=payload, select=select,
                                         select_direction=select_and_construct if construct_c1 else None)
    if construct_c1 and result.get('target_selection'):
        selection = result['target_selection']
        selection['direction_attempts'] = result.pop('direction_attempts')
        selection['k_zero_fallback'] = result.pop('k_zero_fallback', None)
        selection['agent_output'] = result.pop('agent_direction_output', selection['agent_output'])
        result.pop('direction_output', None)
        return result
    if not result.get('valid'):
        return result
    return package(result)
