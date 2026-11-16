"""Safety direction/k retrieval and fixed group only; no C1 or event authoring."""
from copy import deepcopy

from .p1_retrieval import select_city_p1, select_with_direction_repair


def retrieve_group(source, rng, direction_agent=None, *, route_resolver=None):
    from .transition_builder import _target_complexity
    from .direction_payloads import single_place_direction_payload
    from .construction_retry import identity_key
    from .route_authoring import current_authoring
    from .frozen_assets import route_cache_at
    from task_module.task_types.safety_planning.activity_matching import match_activity
    from task_module.task_types.region_aware.generator import (
        _region_constraint_matches_place, _region_weekday_index,
        _stage3_map_details, _stage3_price_fact,
    )
    d = source['gt']['safety_choice']
    context = source['_p1_city_context']
    places = deepcopy(context['places'])
    p0 = next((p for p in places if p['place_id'] == d['target_place_id']), None)
    if p0 is None:
        return {'valid': False, 'reason': 'p0_missing_from_city_world'}
    try:
        activity_ids = set(match_activity(places=places, services=context.get('services', []),
            target_id=p0['place_id'], selected_service_type=d['activity_intent']['service_type'])['activity_place_ids'])
    except ValueError as exc:
        return {'valid': False, 'reason': 'safety_activity_baseline_evidence_unresolved',
                'diagnostic': str(exc), 'failure_kind': 'evidence'}
    deferred = {'route_duration_range', 'walking_distance_range', 'opens_by', 'closes_at_or_after'}
    attr_context = {'character': d['character'], 'route_index': {},
        'district_names': context['district_names'], 'weekday_index': _region_weekday_index(d['time_context'])}

    def retained(place, dimensions):
        failures, missing_fields = [], []
        if 'service_category' not in dimensions and place['place_id'] not in activity_ids:
            failures.append('activity_service_capability')
        for c in d['public_place_constraints']:
            if not c.get('enabled', True) or c['type'] in deferred:
                continue
            if c['type'] == 'primary_type' and 'service_subtype' in dimensions:
                continue
            if c['type'] == 'district_name' and 'coarse_region' in dimensions:
                continue
            if c['type'] not in {'primary_type', 'district_name', 'service_feature', 'price_maximum', 'price_target_amount'}:
                return {'status': 'unresolved', 'reason': 'unmapped_safety_retrieval_condition', 'constraint': deepcopy(c)}
            kind = c['type']
            if kind in {'price_maximum', 'price_target_amount'}:
                low, high, currency = _stage3_price_fact(place)
                if high is None or not currency or kind == 'price_target_amount' and low is None:
                    failures.append({'constraint': c.get('constraint_id', kind), 'reason': 'missing_price_fact'})
                    continue
            missing = ((kind == 'primary_type' and not place.get('primary_type'))
                or (kind == 'district_name' and not place.get('district_name'))
                or (kind == 'service_feature' and _stage3_map_details(place).get(c['value']) is None))
            if missing:
                missing_fields.append(deepcopy(c))
                continue
            if not _region_constraint_matches_place(place, c, **attr_context):
                failures.append(c.get('constraint_id', c['type']))
        return {'status': 'excluded' if failures else 'unresolved' if missing_fields else 'feasible',
                'failures': failures, 'missing_evidence': missing_fields,
                'scope': 'retained_attributes_only_not_route_time_opening_or_safety_feasibility'}

    complexity = _target_complexity(source, rng)
    payload = single_place_direction_payload(source, p0, complexity)
    initial = source.get('p1_direction')
    if not isinstance(initial, dict) and direction_agent is not None:
        initial = direction_agent.choose(payload)
    excluded = (source.get('_construction_retry') or {}).get('excluded', set())
    excluded_ids = [p['place_id'] for p in places if identity_key({'place_id': p['place_id']}) in excluded]
    authoring = current_authoring()
    cache = None
    from task_module.task_types.safety_planning.task_time import applies
    at_time = d.get('task_time') or d['time_context']['instruction_time']
    modes = {c['transportation_mode'] for c in d['public_place_constraints']
             if c.get('enabled', True) and c['type'] in {'route_duration_range', 'walking_distance_range'}}
    for record in d['events']:
        event = record['event']
        if not applies(event['active_window'], at_time):
            continue
        modes.update(e['transportation_mode'] for e in event.get('effects', []) if e.get('kind') == 'delay')
        if event.get('scope', {}).get('kind') == 'route_segment':
            ref = event['scope']['source_ref'].split('/')
            modes.add(d['route_cache']['cache'][int(ref[2])]['mode'])
    if modes:
        path = context.get('route_cache_path')
        if not path:
            return {'valid': False, 'reason': 'safety_route_cache_missing', 'failure_kind': 'evidence'}
        cache = authoring.cache_at(path) if authoring else route_cache_at(path)
    if route_resolver is None and authoring is not None:
        route_resolver = lambda a, b, mode: authoring.lookup(cache, a, b, mode)
    preparations = {}
    def prepare_pool(pool):
        key = tuple(p['place_id'] for p in pool)
        if key not in preparations:
            evidence = prepare_group_routes(d, pool, modes, cache, route_resolver)
            if evidence['status'] != 'ready':
                preparations[key] = {'status': evidence['status'], 'route_preparation': evidence}
            else:
                from .safety_initial_effects import apply_initial_effects
                try:
                    overlay = apply_initial_effects(source, pool, evidence['records'], at_time)
                    preparations[key] = {**overlay, 'route_preparation': evidence}
                except (ValueError, KeyError, TypeError) as exc:
                    preparations[key] = {'status': 'evidence_unresolved', 'reason': str(exc),
                                         'route_preparation': evidence}
        return deepcopy(preparations[key])
    result = select_with_direction_repair(initial_direction=initial, agent=direction_agent, payload=payload,
        select=lambda dims, k: select_city_p1(places=places, p0=p0, change_dimensions=dims,
            rng=rng, check_retained=retained, excluded_ids=excluded_ids, minimum_candidates=k + 1,
            prepare_pool=prepare_pool))
    if not result.get('valid'):
        return result
    p1 = result['selected_place']
    k = result['direction_output']['k']
    pool = result['final_pool']
    selectable = result['selectable_pool']
    distractors = rng.sample(sorted(p['place_id'] for p in selectable if p['place_id'] != p1['place_id']), k)
    overlay = result['pool_preparation']
    evidence = overlay['route_preparation']
    return {'valid': True, 'base_task_type': 'safety_planning', 'stage': 'fixed_safety_target_group',
        'ready_for_c1': evidence['status'] == 'ready', 'ready_for_event_generation': False,
        'route_preparation': evidence,
        'initial_safety_effects': overlay,
        'baseline_solution': {'solver': 'inherited_static_gt', 'place_id': p0['place_id'],
            'expected_feasible': True, 'constraints': deepcopy(d['public_place_constraints'])},
        'target_selection': {'selected_p1_place_id': p1['place_id'],
            'selected_p1_identity': {'place_id': p1['place_id']}, 'fixed_before_delta': True,
            'fixed_distractor_place_ids': distractors, 'effective_k': k,
            'selection_source': 'frozen_city_world', 'selection_mode': 'seeded_dimension_values_then_seeded_poi',
            'complexity': complexity, 'change_dimensions': result['direction_output']['change_dimensions'],
            'agent_output': result['agent_direction_output'], 'effective_direction': result['direction_output'],
            'excluded_p1_place_ids': sorted(excluded_ids), 'selected_values': result['selected_values'],
            'final_pool': pool, 'final_pool_count': len(pool), 'minimum_candidate_count': k + 1,
            'selectable_pool': selectable, 'selectable_pool_count': len(selectable),
            'eligible_pois': result['all_eligible_pois'], 'retrieval_audit': result['audit'],
            'direction_attempts': result['direction_attempts'], 'k_zero_fallback': result.get('k_zero_fallback')},
        'constraint_states': {'initial': {'activity_intent': deepcopy(d['activity_intent']),
            'effective_constraints': deepcopy(d['public_place_constraints']),
            'initial_safety_events': deepcopy(d['events'])}}}


def prepare_group_routes(decision, group, modes, cache, resolver):
    """Acquire required evidence for the fixed group; never apply a time bound."""
    from task_module.task_types.region_aware.generator import _character_route_endpoint
    origin = _character_route_endpoint(decision['character']) if modes else None
    rows, missing, errors = [], [], []
    for place in group:
        for mode in sorted(modes):
            key = {'origin_place_id': origin['place_id'], 'dest_place_id': place['place_id'], 'mode': mode}
            row = cache.get(origin, place, mode)
            if row is None and resolver is not None:
                try:
                    row = resolver(origin, place, mode)
                    if not row or row.get('api_error'):
                        raise ValueError('route_acquisition_returned_no_evidence')
                except Exception as exc:
                    errors.append({**key, 'reason': str(exc), 'error_type': type(exc).__name__})
                    continue
            if row is None:
                missing.append(key)
            else:
                route = row.get('route') or {}
                fields = {'duration_s'}
                if any(c.get('enabled', True) and c['type'] == 'walking_distance_range'
                       and c['transportation_mode'] == mode for c in decision['public_place_constraints']):
                    fields.add('distance_m' if mode == 'WALK' else 'walking_distance_m')
                import math
                invalid = [field for field in fields if type(route.get(field)) not in (int, float)
                           or not math.isfinite(route[field]) or route[field] < 0]
                if route.get('available') is False or invalid:
                    errors.append({**key, 'reason': 'route_evidence_unusable'})
                else:
                    saved = deepcopy(row)
                    for field, value in key.items():
                        saved.setdefault(field, value)
                    rows.append(saved)
    return {'status': 'acquisition_failed' if errors else 'acquisition_required' if missing else 'ready',
            'required_modes': sorted(modes), 'records': rows, 'missing': missing, 'errors': errors,
            'group_place_ids': [p['place_id'] for p in group],
            'scope': 'fixed_group_route_evidence_not_C1_or_final_feasibility'}
