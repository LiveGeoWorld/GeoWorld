"""Construct Region C1 over the prepared full pool, stopping before events."""
from copy import deepcopy
from math import comb

from .multi_entity_c1_search import search_fixed_group
from .multi_entity_target_search import requirement_diff
from .region_c1_conditions import initial_requirements, export_requirements, RegionSemantics


def search_region_group(source, fixed, rng, *, p1_id=None, distractor_ids=None):
    selection = fixed['target_selection']
    p1 = p1_id or selection['selected_p1_place_id']
    distractors = selection['fixed_distractor_place_ids'] if distractor_ids is None else distractor_ids
    c0 = initial_requirements(source)
    unsupported = [c['value']['type'] for c in c0['additional_constraints']
                   if c['value']['type'] == 'walking_distance_preference']
    if unsupported:
        return {'status': 'evidence_unresolved', 'reason': 'region_proximity_preference_search_adapter_pending'}
    semantics = RegionSemantics(source, fixed)
    result = search_fixed_group(c0=c0, dimensions=selection['change_dimensions'],
        selected_values=selection['selected_values'], places=selection['final_pool'], routes={},
        p1_id=p1, distractor_ids=distractors, rng=rng, semantics=semantics)
    if result['status'] == 'success':
        proof = semantics.check(result['target_c1'], selection['final_pool'], {}, p1,
                                accepted_ids={p1, *distractors})
        assert proof['valid']
        native_c0, native_c1 = export_requirements(c0), export_requirements(result['target_c1'])
        result.update(internal_requirements=result['target_c1'], c0=native_c0, target_c1=native_c1,
                      changes=requirement_diff(native_c0, native_c1), proof=proof)
    return result


def construct_region_c1(source, rng, direction_agent=None, *, fixed_target=None):
    from .region_p1_retrieval import retrieve_group
    fixed = deepcopy(fixed_target) if fixed_target is not None else retrieve_group(source, rng, direction_agent)
    if not fixed.get('valid') or not fixed.get('ready_for_c1'):
        return fixed
    selection = fixed['target_selection']
    by_id = {p['place_id']: p for p in selection['selectable_pool']}
    k, excluded = selection['effective_k'], set(selection['excluded_p1_place_ids'])
    n = len(set(by_id) & excluded)
    count = comb(len(by_id), k + 1) - (comb(n, k + 1) if n >= k + 1 else 0)
    tried, attempts = set(), []
    p1, subset = selection['selected_p1_place_id'], selection['fixed_distractor_place_ids']
    while len(tried) < min(3, count):
        group = frozenset([p1, *subset])
        if group in tried or p1 in excluded:
            sample = rng.sample(sorted(by_id), k + 1)
            p1, subset = sample[0], sample[1:]
            continue
        tried.add(group)
        result = search_region_group(source, fixed, rng, p1_id=p1, distractor_ids=subset)
        attempts.append({'attempt': len(attempts) + 1, 'p1_place_id': p1,
                         'distractor_place_ids': list(subset), 'search': deepcopy(result)})
        if result['status'] == 'evidence_unresolved':
            return {**fixed, 'valid': False, 'reason': 'region_c1_adapter_or_evidence_unresolved',
                    'failure_stage': 'target_constraint_construction', 'group_attempts': attempts}
        if result['status'] == 'success':
            selection.update(selected_p1_place_id=p1, selected_p1_place_ids=[p1],
                selected_p1_identity={'place_ids': [p1]}, fixed_distractor_place_ids=list(subset), group_attempts=attempts)
            return {**fixed, 'stage': 'region_target_c1_constructed', 'ready_for_event_generation': True,
                'target_constraint_construction': {'initial_requirement': result['c0'],
                    'target_requirement': result['target_c1'], 'changes': result['changes'],
                    'proof': result['proof'], 'audit': result}, 'group_attempts': attempts}
        sample = rng.sample(sorted(by_id), k + 1)
        p1, subset = sample[0], sample[1:]
    return {**fixed, 'valid': False, 'reason': 'region_c1_group_search_exhausted',
            'failure_stage': 'target_constraint_construction', 'group_attempts': attempts}
