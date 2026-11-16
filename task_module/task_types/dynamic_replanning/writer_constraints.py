"""Recover selected source C without promoting construction evidence to C.

The source stays immutable. Audit/path/hash metadata is private; the event author
receives only the selected writing contract and executable requirement bindings.
"""

from copy import deepcopy
import hashlib
import json
from pathlib import Path


def _requirements(gt):
    scenario = gt.get('scenario') or {}
    return scenario.get('public_requirements', gt.get('public_requirements', []))


def _selected(requirement):
    return {k: deepcopy(requirement[k]) for k in ('requirement_id', 'day', 'weekday',
        'activity_direction', 'primary_service_type', 'service_types', 'constraints') if k in requirement}


def _from_writer(group):
    from task_module.task_types.itinerary.clock_precision import clock_minutes
    selected = group['public_place_constraints']
    result = {k: deepcopy(group[k]) for k in ('requirement_id', 'day', 'weekday') if k in group}
    result['activity_direction'] = (group.get('activity_intent') or {}).get('activity_direction')
    services = deepcopy(selected.get('required_service_types') or [])
    if len(services) == 1:
        result['primary_service_type'] = services[0]
    elif services:
        result['service_types'] = services
    result['constraints'] = []
    for item in selected.get('selected_constraints') or []:
        kind = item['attribute']
        predicate = {'type': kind, 'operator': item.get('relation')}
        value = item.get('value')
        if kind == 'route_duration_range':
            predicate.update(minimum=value['minimum_minutes'], maximum=value['maximum_minutes'],
                mode=value['transportation_mode'], relation=value['anchor_relation'])
            if 'actual_minutes' in value:
                predicate['actual_minutes'] = value['actual_minutes']
        else:
            predicate['value'] = clock_minutes(value) if kind in {'opens_by', 'closes_at_or_after'} else deepcopy(value)
        for key in ('currency', 'source_minimum', 'source_maximum'):
            if key in item:
                predicate[key] = deepcopy(item[key])
        result['constraints'].append(predicate)
    return result


def attach_selected_c(source):
    """Called only after sampling, never during inventory or static generation."""
    if source.get('task_type') != 'itinerary':
        return _attach_other_selected_c(source)
    result = deepcopy(source)
    gt = result['gt']
    requirements = [_selected(r) for r in _requirements(gt)]
    evidence = {'origin': 'static_public_requirements', 'status': 'artifact_projection'}
    from task_module.task_types.itinerary.natural_prompt import build_natural_user_input
    payload = json.loads(build_natural_user_input(gt.get('character') or {}, gt.get('hotel') or {},
        gt.get('menus') or [], gt.get('num_days'), gt.get('scenario') or {}, _requirements(gt)))
    path = Path(source['folder']) / 'generation_log' / 'llm_in.txt' if source.get('folder') else None
    if path is not None and path.is_file():
        raw = path.read_bytes()
        try:
            messages = json.loads(raw.decode('utf-8-sig'))
            recorded = next(json.loads(m['content']) for m in reversed(messages)
                            if m.get('role') == 'user')
            groups = recorded.get('activity_groups')
            if not isinstance(groups, list) or any('public_place_constraints' not in g for g in groups):
                raise ValueError('recorded Writer input does not contain selected activity C')
            restored = [_from_writer(g) for g in groups]
            by_id = {r['requirement_id']: r for r in restored}
            if len(by_id) != len(restored) or set(by_id) != {r['requirement_id'] for r in requirements}:
                raise ValueError('recorded Writer requirement IDs do not match the source artifact')
            # Preserve indices used by existing structured event references.
            requirements = [by_id[r['requirement_id']] for r in requirements]
            payload = recorded
            evidence = {'origin': 'recorded_writer_input', 'status': 'exact_record',
                        'source_path': str(path), 'sha256': hashlib.sha256(raw).hexdigest()}
        except (ValueError, KeyError, TypeError, StopIteration) as exc:
            # Missing/legacy logging is not task infeasibility or a new gate.
            evidence['recorded_input_diagnostic'] = str(exc)
    writer_contract = {k: deepcopy(payload[k]) for k in ('trip_context', 'fixed_events', 'activity_groups') if k in payload}
    gt['dynamic_key_constraints'] = {'evidence': evidence, 'writer_contract': writer_contract,
                                     'requirements': requirements}
    # Only the dynamic copy's selected public requirements become replay C.
    # Internal schedule/route_context remain in the original DAG, never here.
    gt.setdefault('scenario', {})['public_requirements'] = deepcopy(requirements)
    return result


def itinerary_selected_character(gt):
    """Do not promote an unselected profile budget into an explicit daily C."""
    character = deepcopy(gt.get('character') or {})
    snapshot = gt.get('dynamic_key_constraints') or {}
    if (snapshot.get('evidence') or {}).get('origin') != 'recorded_writer_input':
        return character
    def contains_daily_budget(value):
        if isinstance(value, dict):
            return any(k in {'budget_daily', 'daily_budget'} or contains_daily_budget(v)
                       for k, v in value.items())
        if isinstance(value, list):
            return any(contains_daily_budget(v) for v in value)
        return False
    if not contains_daily_budget(snapshot.get('writer_contract') or {}):
        character.pop('budget_daily', None)
    return character


def event_contract(source):
    snapshot = (source.get('gt') or {}).get('dynamic_key_constraints')
    if not snapshot:
        return None
    if 'requirements' not in snapshot:
        return {key: deepcopy(snapshot[key]) for key in
                ('writer_contract', 'bindings', 'binding') if key in snapshot}
    return {'writer_contract': deepcopy(snapshot['writer_contract']),
            'requirements': deepcopy(snapshot['requirements']),
            'binding': 'requirements use scenario.public_requirements indices in editable_constraints; '
                       'trip_context contains context/preferences, not additional hard predicates; '
                       'computed DAG clocks and route_context are not selected C'}


def _pick(value, keys):
    return {key: deepcopy(value[key]) for key in keys if key in value}


def _attach_other_selected_c(source):
    """Explicit artifact adapters, not a recursive search for 'constraints'.

    These snapshots describe initial C. They do not replace the native replay
    state, reinterpret missing records, or introduce a source admission gate.
    """
    result = deepcopy(source)
    gt = result.get('gt') or {}
    kind = source.get('task_type')
    evidence = {'status': 'artifact_projection'}
    contract, bindings = {}, {}
    if kind == 'route_planning':
        evidence['origin'] = 'route_sandbox.constraints'
        contract = {'fixed_stops': deepcopy(gt.get('core_places') or []),
                    'constraints': _pick(gt.get('constraints') or {}, (
                        'departure_time_str', 'arrival_deadline_str', 'time_budget_min',
                        'stop_duration_min', 'stop_durations_min', 'semantic_stop_count',
                        'forbidden_modes', 'max_walking_distance_m'))}
        bindings = {'constraints': 'constraints', 'fixed_stops': 'core_places'}
    elif kind == 'region_aware':
        selected = gt.get('stage3_private_evidence') or {}
        evidence['origin'] = 'stage3_private_evidence'
        contract = _pick(selected, ('activity_intent', 'writer_public_place_constraints'))
        # Full Dynamic C includes R. Keep its frozen source distinct from the
        # task's activity requirements and from ordinary public predicates.
        # Do not send retrieval pools, extraction diagnostics or old GT proofs.
        rule = selected.get('selected_regional_rule') or {}
        if rule:
            contract['regional_dependency'] = _pick(rule, (
                'rule_id', 'statement', 'evidence_refs'))
        bindings = {'writer_public_place_constraints':
                    'stage3_private_evidence.ordinary_constraints',
                    'activity_intent': 'stage3_private_evidence.activity_intent',
                    'regional_dependency': 'stage3_private_evidence.selected_regional_rule'}
        if 'writer_public_place_constraints' not in contract and 'ordinary_constraints' in selected:
            contract['selected_ordinary_constraints'] = deepcopy(selected['ordinary_constraints'])
        from .region_author_input import initial_requirement
        initial = initial_requirement(gt)
        if initial is not None:
            gt.setdefault('region_effective_requirement', initial)
    elif kind == 'safety_planning':
        choice = gt.get('safety_choice') or {}
        if choice:
            evidence['origin'] = 'safety_choice.writer_fields'
            contract = _pick(choice, ('task_context', 'activity_intent', 'public_place_constraints'))
            bindings = {'public_place_constraints': 'safety_choice.public_place_constraints',
                        'initial_events': 'safety_choice.events'}
        else:
            # Do not infer legacy C from a risk proof or from today's Writer.
            evidence = {'origin': 'legacy_safety', 'status': 'selected_c_not_recovered'}
    elif kind == 'multi_entity':
        path = (Path(source['folder']) / 'generation_log' / 'public_fact_projection.json'
                if source.get('folder') else None)
        if path is not None and path.is_file():
            try:
                raw = path.read_bytes()
                projection = json.loads(raw.decode('utf-8-sig'))
                if not isinstance(projection, dict):
                    raise ValueError('public fact projection must be an object')
                # Old projections include candidate_venues: those are facts,
                # not user requirements. Preserve old dietary/budget fields
                # in participants exactly; do not reproject with today's Writer.
                contract = _pick(projection, ('participants', 'activity', 'meeting'))
                evidence = {'origin': 'public_fact_projection', 'status': 'exact_record',
                            'source_path': str(path), 'sha256': hashlib.sha256(raw).hexdigest()}
            except (ValueError, TypeError) as exc:
                evidence = {'origin': 'public_fact_projection', 'status': 'selected_c_not_recovered',
                            'diagnostic': str(exc)}
        else:
            evidence = {'origin': 'public_fact_projection', 'status': 'selected_c_not_recovered'}
        bindings = {'participants': 'participants', 'activity': 'scenario', 'meeting': 'scenario'}
    else:
        return result
    if not contract:
        evidence['status'] = 'selected_c_not_recovered'
    gt['dynamic_key_constraints'] = {'evidence': evidence, 'writer_contract': contract,
        'bindings': bindings,
        'binding': 'Initial selected public C only. Bindings locate native replay fields; '
                   'candidate facts, original plan metrics and initial world events are not user C. '
                   'Do not infer extra requirements from absent fields.'}
    result['gt'] = gt
    return result
