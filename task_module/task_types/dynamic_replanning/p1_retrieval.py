"""Seeded, city-wide direction-to-P1 selection.

The source adapter must supply its original retained-C evaluator. This module
does not infer C0, relax a requirement, construct C1, or create any event.
"""
from copy import deepcopy
from itertools import permutations

from .p1_direction import COMMON_DIMENSIONS, normalize_candidate


ORDER = ('service_category', 'service_subtype', 'coarse_region', 'rating_band')


def select_city_p1(*, places, p0, change_dimensions, rng, check_retained, excluded_ids=(), minimum_candidates=1, prepare_pool=None, allow_empty_direction=False, dimension_match=None, include_p0_in_pool=False):
    """Search dimension orders, target values and then a seeded final POI.

    check_retained(place, dimensions) returns status feasible/excluded/unresolved
    and its evidence. Unknown facts never count as proof of feasibility.
    """
    dimensions = list(change_dimensions)
    if type(minimum_candidates) is not int or minimum_candidates < 1:
        raise ValueError('minimum_candidates must be a positive integer')
    audit = {'change_dimensions': dimensions, 'minimum_candidates': minimum_candidates,
             'orders': [], 'candidates': []}
    if (not dimensions and not allow_empty_direction) or len(set(dimensions)) != len(dimensions) or any(d not in COMMON_DIMENSIONS for d in dimensions):
        return {'valid': False, 'reason': 'invalid_or_empty_direction', 'audit': audit}
    baseline = normalize_candidate(p0)
    missing = [d for d in dimensions if not baseline[d]]
    if missing:
        return {'valid': False, 'reason': 'missing_p0_direction_baseline', 'missing_dimensions': missing, 'audit': audit}
    excluded_targets = set(excluded_ids)
    if include_p0_in_pool:
        excluded_targets.add(p0['place_id'])
    audit['excluded_p1_place_ids'] = sorted(excluded_targets)
    # Canonical ordering makes a seed independent of dict/file iteration order.
    rows = sorted(places, key=lambda p: str(p['place_id']))
    ids = [p['place_id'] for p in rows]
    if len(set(ids)) != len(ids):
        raise ValueError('Duplicate place IDs in city retrieval universe')
    matches = dimension_match or (lambda p, d, v: normalize_candidate(p)[d] == v)
    alternative_values = {d: {normalize_candidate(p)[d] for p in rows}
                         - {'', baseline[d]} for d in dimensions}
    candidates = []
    unresolved = []
    for place in rows:
        attrs = normalize_candidate(place)
        row = {'place_id': place['place_id'], 'name': place.get('name'), 'attributes': attrs}
        if place['place_id'] == p0['place_id'] and not include_p0_in_pool:
            row.update(status='excluded', reason='p0')
        elif not all((any(matches(place, d, v) for v in alternative_values[d])
                      if dimension_match else attrs[d] and attrs[d] != baseline[d]) for d in dimensions):
            row.update(status='excluded', reason='direction_not_matched')
        else:
            check = check_retained(deepcopy(place), tuple(dimensions))
            if check.get('status') not in {'feasible', 'excluded', 'unresolved'}:
                raise ValueError('Retained-C evaluator must return an explicit status')
            row.update(status=check['status'], retained_c_evidence=deepcopy(check))
            if check['status'] == 'feasible':
                candidates.append(place)
            elif check['status'] == 'unresolved':
                unresolved.append(place['place_id'])
        audit['candidates'].append(row)
    ordered = tuple(d for d in ORDER if d in dimensions)
    largest_pool = 0
    target_exhausted = False
    unknown_pools = []
    for order in permutations(ordered):
        trace = {'order': list(order), 'branches': []}
        audit['orders'].append(trace)

        def visit(pool, index, selected):
            nonlocal largest_pool, target_exhausted
            if index == len(order):
                preparation = None
                selectable = pool
                if prepare_pool is not None and len(pool) >= minimum_candidates:
                    preparation = prepare_pool(deepcopy(pool))
                    trace['branches'].append({'stage': 'prepare_before_target_sampling',
                        'selected_values': deepcopy(selected), 'preparation': deepcopy(preparation)})
                    if preparation.get('status') != 'ready':
                        return {'failure': preparation}
                    allowed_ids = set(preparation['selectable_place_ids'])
                    selectable = [p for p in pool if p['place_id'] in allowed_ids]
                largest_pool = max(largest_pool, len(selectable))
                if len(selectable) < minimum_candidates:
                    if preparation and preparation.get('unknown_place_ids'):
                        unknown_pools.append({'selected_values': deepcopy(selected), 'preparation': preparation})
                    return None
                if not any(p['place_id'] not in excluded_targets for p in selectable):
                    target_exhausted = True
                    return None
                return pool, selected, selectable, preparation
            dim = order[index]
            values = sorted({normalize_candidate(p)[dim] for p in pool})
            if dimension_match:
                values = [v for v in values if v and v != baseline[dim]]
            rng.shuffle(values)
            for value in values:
                subset = [p for p in pool if matches(p, dim, value)]
                trace['branches'].append({'dimension': dim, 'value': value,
                                           'place_ids': [p['place_id'] for p in subset],
                                           'pool_count': len(subset)})
                result = visit(subset, index + 1, {**selected, dim: value})
                if result:
                    return result
            return None

        found = visit(candidates, 0, {})
        if found:
            if isinstance(found, dict):
                return {'valid': False, 'reason': 'retained_c_evidence_unresolved',
                        'pool_preparation': found['failure'], 'audit': audit}
            pool, selected, selectable, preparation = found
            pick = deepcopy(rng.choice([p for p in selectable if p['place_id'] not in excluded_targets]))
            return {'valid': True, 'selected_place': pick, 'selected_values': selected,
                    **({'selectable_pool': deepcopy(selectable), 'pool_preparation': preparation}
                       if prepare_pool is not None else {}),
                    'minimum_candidates': minimum_candidates,
                    'all_eligible_pois': deepcopy(candidates), 'final_pool': deepcopy(pool), 'audit': audit}
    return {'valid': False, 'reason': ('retained_c_evidence_unresolved' if unresolved or unknown_pools else
                                     'no_untried_p1' if target_exhausted else
                                     'insufficient_candidate_count' if candidates else 'no_candidate_for_direction'),
            'minimum_candidates': minimum_candidates, 'largest_concrete_pool_count': largest_pool,
            'unresolved_place_ids': sorted(set(unresolved) | {pid for row in unknown_pools for pid in row['preparation']['unknown_place_ids']}),
            **({'unknown_pools': unknown_pools, 'pool_preparation': unknown_pools[-1]['preparation']} if unknown_pools else {}),
            'audit': audit}


def select_with_direction_repair(*, initial_direction, agent, payload, select, select_direction=None):
    """Three direction attempts, then explicit quantity-only k=0 fallback."""
    current = deepcopy(initial_direction)
    attempts = []
    for number in range(1, 4):
        if not isinstance(current, dict):
            result = {'valid': False, 'reason': 'direction_not_json_object'}
        else:
            dims = current.get('change_dimensions')
            k = current.get('k')
            result = ({'valid': False, 'reason': 'invalid_direction_output'}
                      if not isinstance(dims, list) or type(k) is not int or not 0 <= k <= 3
                      else select_direction(current) if select_direction is not None else select(dims, k))
        attempts.append({'attempt': number, 'agent_output': deepcopy(current), 'selection': deepcopy(result)})
        if result.get('valid'):
            return {**result, 'direction_output': current, 'agent_direction_output': deepcopy(current),
                    'direction_attempts': attempts}
        if result.get('reason') in {'retained_c_evidence_unresolved', 'missing_p0_direction_baseline', 'no_untried_p1',
                                    'c1_route_evidence_unresolved', 'c1_comparison_evidence_unresolved'}:
            return {**result, 'direction_attempts': attempts}
        if number < 3 and agent is not None:
            current = agent.choose(payload, feedback=result.get('direction_feedback') or {'stage': 'p1_retrieval', 'reason': result.get('reason'),
                                   'change_dimensions': (current or {}).get('change_dimensions') if isinstance(current, dict) else None,
                                   'k': current.get('k') if isinstance(current, dict) else None,
                                   'minimum_candidates': result.get('minimum_candidates'),
                                   'largest_concrete_pool_count': result.get('largest_concrete_pool_count'),
                                   'attempted_orders': result.get('audit', {}).get('orders', [])})
        else:
            break
    if (len(attempts) == 3 and result.get('reason') in
            {'no_candidate_for_direction', 'insufficient_candidate_count'}):
        effective = {**deepcopy(current), 'k': 0}
        fallback = (select_direction(effective) if select_direction is not None
                    else select(effective['change_dimensions'], 0))
        audit = {'trigger': 'three_direction_attempts_insufficient_pois',
                 'agent_output': deepcopy(current), 'original_k': current['k'], 'effective_k': 0,
                 'selection': deepcopy(fallback)}
        if fallback.get('valid'):
            return {**fallback, 'direction_output': effective, 'agent_direction_output': deepcopy(current),
                    'direction_attempts': attempts, 'k_zero_fallback': audit}
        if fallback.get('reason') in {'no_candidate_for_direction', 'insufficient_candidate_count'}:
            return {**fallback, 'reason': 'no_poi_after_k_zero_fallback', 'next_action': 'next_source',
                    'direction_output': effective, 'agent_direction_output': deepcopy(current),
                    'direction_attempts': attempts, 'k_zero_fallback': audit}
        return {**fallback, 'direction_attempts': attempts, 'k_zero_fallback': audit}
    return {**result, 'direction_attempts': attempts}
