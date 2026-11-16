"""Native Safety C1 construction after E0, ready for separate event authoring."""
from copy import deepcopy
from math import comb

from .multi_entity_c1_search import search_fixed_group
from .multi_entity_target_search import requirement_diff
from .safety_c1_conditions import initial_requirements, export_requirements, SafetySemantics


def search_safety_group(source, fixed, rng, *, p1_id=None, distractor_ids=None):
    selection = fixed['target_selection']
    p1 = p1_id or selection['selected_p1_place_id']
    distractors = selection['fixed_distractor_place_ids'] if distractor_ids is None else distractor_ids
    c0 = initial_requirements(source, fixed)
    adapter = SafetySemantics(source, fixed)
    result = search_fixed_group(c0=c0, dimensions=selection['change_dimensions'],
        selected_values=selection['selected_values'], places=selection['final_pool'], routes={},
        p1_id=p1, distractor_ids=distractors, rng=rng, semantics=adapter)
    # Always produce all condition columns, even for cached base exclusions.
    if result['status'] == 'success':
        internal = result['target_c1']
        proof = adapter.check(internal, selection['final_pool'], {}, p1, accepted_ids={p1, *distractors})
        assert proof['valid']
        native_c0 = export_requirements(c0)
        native_c1 = export_requirements(internal)
        result.update(internal_requirements=internal, target_c1=native_c1, c0=native_c0,
            proof=proof, changes=requirement_diff(native_c0, native_c1))
    else:
        result['c0'] = export_requirements(c0)
    return result


def construct_safety_c1(source, rng, direction_agent=None, *, fixed_target=None):
    from .safety_choice_source import select_target
    fixed = deepcopy(fixed_target) if fixed_target is not None else select_target(source, rng, direction_agent)
    if not fixed.get('valid') or not fixed.get('ready_for_c1'):
        return fixed
    selection = fixed['target_selection']
    pool = selection['selectable_pool']
    by_id = {p['place_id']: p for p in pool}
    k = selection['effective_k']
    excluded = set(selection.get('excluded_p1_place_ids', []))
    n = len(set(by_id) & excluded)
    count = comb(len(pool), k + 1) - (comb(n, k + 1) if n >= k + 1 else 0)
    tried, attempts = set(), []
    p1, subset = selection['selected_p1_place_id'], selection['fixed_distractor_place_ids']
    while len(tried) < min(3, count):
        group = frozenset([p1, *subset])
        if group in tried or p1 in excluded:
            sample = rng.sample(sorted(by_id), k + 1)
            p1, subset = sample[0], sample[1:]
            continue
        tried.add(group)
        result = search_safety_group(source, fixed, rng, p1_id=p1, distractor_ids=subset)
        attempts.append({'attempt': len(attempts) + 1, 'p1_place_id': p1,
                         'distractor_place_ids': list(subset), 'search': deepcopy(result)})
        if result['status'] == 'evidence_unresolved':
            return {**fixed, 'valid': False, 'reason': 'safety_c1_evidence_unresolved',
                'failure_stage': 'target_constraint_construction', 'group_attempts': attempts}
        if result['status'] == 'success':
            selection.update(selected_p1_place_id=p1, selected_p1_identity={'place_id': p1},
                             fixed_distractor_place_ids=list(subset), group_attempts=attempts)
            return {**fixed, 'stage': 'safety_target_c1_constructed', 'ready_for_event_generation': True,
                'target_constraint_construction': {'initial_requirement': result['c0'],
                    'target_requirement': result['target_c1'], 'changes': result['changes'],
                    'proof': result['proof'], 'audit': result}, 'group_attempts': attempts}
        sample = rng.sample(sorted(by_id), k + 1)
        p1, subset = sample[0], sample[1:]
    return {**fixed, 'valid': False, 'reason': 'safety_c1_group_search_exhausted',
        'failure_stage': 'target_constraint_construction', 'group_attempts': attempts}
