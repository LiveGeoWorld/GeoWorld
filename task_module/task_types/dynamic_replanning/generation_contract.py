"""Explicit updated-pipeline admission and proofs; never a legacy fallback."""
from copy import deepcopy

UPDATED_TYPES = {'multi_entity', 'safety_planning'}
CONTRACT = 'direction_k_fixed_group_c1.v1'


def source_contract(source, *, require_city_context=True):
    kind = source.get('task_type')
    if kind not in UPDATED_TYPES:
        if kind == 'region_aware' and source.get('_p1_city_context'):
            return {'status': 'separate_pipeline', 'task_type': kind,
                    'contract': 'region_direction_k_fixed_group_c1.v1',
                    'completed_scope': 'through_C1', 'event_stage':'fixed_C1_authoring_connected'}
        return {'status': 'separate_pipeline', 'task_type': kind,
                'contract': {'route_planning': 'route_boolean', 'region_aware': 'region_existing',
                             'itinerary': 'itinerary_existing'}.get(kind, 'unsupported')}
    result = {'status': 'blocked', 'task_type': kind, 'contract': CONTRACT}
    if kind == 'multi_entity':
        from .multi_entity_legacy_input import runtime_c0
        try:
            c0 = runtime_c0(source)
        except (ValueError, OSError) as exc:
            return {**result, 'reason': 'updated_multi_selected_C0_unavailable', 'detail': str(exc)}
        from .multi_entity_c1_conditions import validate_requirements
        try:
            validate_requirements(c0)
        except (ValueError, KeyError, TypeError) as exc:
            return {**result, 'reason': 'updated_multi_C0_not_supported', 'detail': str(exc)}
        unused = sorted({k for p in c0['participants'] for k in ('budget', 'dietary') if k in p})
        if unused and not c0['activity'].get('legacy_selected_conditions'):
            return {**result, 'reason': 'updated_multi_adopted_participant_conditions_not_supported',
                    'unsupported_fields': unused, 'saved_selected_C0': deepcopy(c0)}
    elif 'safety_choice' not in source.get('gt', {}):
        return {**result, 'reason': 'updated_safety_native_choice_adapter_required',
                'detail': 'The revised Safety pipeline requires the saved native safety_choice C0/E0 contract.'}
    if require_city_context and not source.get('_p1_city_context'):
        return {**result, 'reason': 'updated_pipeline_city_context_missing'}
    return {**result, 'status': 'ready'}


def blocked_selection(assessment):
    return {'valid': False, 'reason': assessment['reason'], 'failure_stage': 'source_contract',
            'next_action': 'next_source', 'pipeline_contract': deepcopy(assessment)}


def target_contract(source, target):
    """A stored k is not proof that the updated construction actually ran."""
    region = source.get('task_type') == 'region_aware' and bool(source.get('_p1_city_context'))
    if (source.get('task_type') not in UPDATED_TYPES and not region) or not target.get('valid'):
        return target
    assessment = source_contract(source)
    if assessment['status'] != 'ready' and not region:
        return blocked_selection(assessment)
    selection = target.get('target_selection') or {}
    construction = target.get('target_constraint_construction') or {}
    expected_stage = {'multi_entity': 'target_c1_constructed', 'safety_planning': 'safety_target_c1_constructed',
                      'region_aware': 'region_target_c1_constructed'}[source['task_type']]
    k = selection.get('effective_k', (selection.get('effective_direction') or {}).get('k'))
    distractors = selection.get('fixed_distractor_place_ids')
    pool = selection.get('final_pool')
    proof = construction.get('proof') or (construction.get('audit') or {}).get('proof') or {}
    p1 = selection.get('selected_p1_place_id')
    complete = isinstance(pool, list) and bool(pool) and isinstance(distractors, list)
    desired = {p1, *(distractors or [])}
    if not (target.get('stage') == expected_stage and type(k) is int and 0 <= k <= 3
            and complete and len(distractors) == k and len(desired) == k + 1
            and p1 and desired <= {p['place_id'] for p in pool}
            and proof.get('valid') is True and set(proof.get('accepted_place_ids', [])) == desired
            and set(proof.get('candidate_place_ids', [])) == {p['place_id'] for p in pool}):
        return {'valid': False, 'reason': 'updated_pipeline_fixed_group_C1_proof_missing_or_inconsistent',
                'failure_stage': 'target_contract', 'pipeline_contract': assessment,
                'observed_stage': target.get('stage'), 'next_action': 'next_source'}
    return {**target, 'pipeline_contract': {**assessment, 'verified_stage': expected_stage}}
