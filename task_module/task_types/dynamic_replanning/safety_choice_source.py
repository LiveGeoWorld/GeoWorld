"""Native Safety choice input and target selection, never a legacy risk case."""
from copy import deepcopy

from .p1_direction import available_dimensions, validate_direction, filter_candidates


def select_target(source, rng, direction_agent=None):
    if source.get('_p1_city_context'):
        from .safety_p1_retrieval import retrieve_group
        return retrieve_group(source, rng, direction_agent)
    from .transition_builder import _target_complexity, _remaining_targets
    decision = source['gt']['safety_choice']
    proof = deepcopy(decision.get('proof') or {})
    places = {p['place_id']: p for p in decision['world']['places']}
    candidates = [places[pid] for pid in decision['activity_place_ids']]
    p0 = places[decision['target_place_id']]
    alternatives = [p for p in candidates if p['place_id'] != p0['place_id']]
    complexity = _target_complexity(source, rng)
    allowed = available_dimensions(candidates)
    direction = source.get('p1_direction')
    if not isinstance(direction, dict) and direction_agent is not None:
        from .direction_payloads import single_place_direction_payload
        try:
            payload = single_place_direction_payload(source, p0, complexity)
        except (ValueError, OSError) as exc:
            return {'valid': False, 'reason': 'safety_direction_input_unavailable', 'diagnostic': str(exc)}
        direction = direction_agent.choose(payload)
    if not isinstance(direction, dict):
        return {'valid': False, 'reason': 'safety_p1_direction_unavailable'}
    dimensions = validate_direction(direction, allowed=allowed)
    eligible = filter_candidates(alternatives, p0, change_dimensions=dimensions)
    eligible = _remaining_targets(source, eligible, lambda p: {'place_id': p['place_id']})
    if not eligible:
        return {'valid': False, 'reason': 'no_safety_p1_candidate_for_direction'}
    selected = rng.choice(eligible)['place_id']
    return {'valid': True, 'base_task_type': 'safety_planning',
        'baseline_solution': {'solver': 'inherited_static_gt', 'place_id': p0['place_id'],
            'expected_feasible': True, 'constraints': deepcopy(decision['public_place_constraints']),
            'proof': deepcopy(proof)},
        'target_selection': {'selected_p1_place_id': selected, 'selected_p1_identity': {'place_id': selected},
            'selection_source': 'safety_choice.activity_place_ids',
            'selection_mode': 'complexity_direction_then_random_fixed_before_delta',
            'candidate_count': len(eligible), 'fixed_before_delta': True, 'complexity': complexity,
            'available_dimensions': allowed, 'change_dimensions': dimensions, 'agent_output': deepcopy(direction)},
        'constraint_states': {'initial': {'effective_constraints': deepcopy(decision['public_place_constraints']),
            'initial_safety_events': deepcopy(decision['events']), 'proof': deepcopy(proof)}}}
