"""Selected source C0 for the other POI direction tasks; no candidate search."""
from copy import deepcopy
import json
from pathlib import Path

from .multi_entity_direction import place_direction_facts


def _pick(value, keys):
    return {k: deepcopy(value[k]) for k in keys if k in value}


def _context(value):
    result = _pick(value, ('city', 'number_of_days', 'start_weekday', 'daily_scenarios',
                          'lodging', 'preferred_transportation', 'starting_place', 'task_time'))
    if isinstance(value.get('traveler'), dict):
        result['traveler'] = _pick(value['traveler'], ('name', 'age'))
    if isinstance(value.get('date_time'), dict):
        result['date_time'] = _pick(value['date_time'], ('instruction_time', 'episode_start', 'timezone'))
    return result


def _base(source, p0, complexity, c0):
    return {'task_type': source['task_type'], 'original_task': source.get('user_prompt', ''),
            'c0': c0, 'p0': p0, 'complexity': complexity}


def single_place_direction_payload(source, p0_place, complexity):
    gt = source.get('gt') or {}
    kind = source['task_type']
    context, initial = {}, {}
    if kind == 'safety_planning':
        choice = gt.get('safety_choice') or {}
        if choice:
            if 'activity_intent' not in choice or 'public_place_constraints' not in choice:
                raise ValueError('saved_safety_selected_C0_missing')
            c0 = _pick(choice, ('activity_intent', 'public_place_constraints'))
            context = _context(choice.get('task_context') or {})
            # Saved notices and their effects, not candidate exposure/proof tables.
            events = []
            for record in choice.get('events') or []:
                event = record.get('event') or {}
                entry = _pick(event, ('app', 'effects'))
                if record.get('public_event'):
                    entry['public_event'] = deepcopy(record['public_event'])
                else:
                    entry.update(_pick(event, ('title', 'description', 'active_window')))
                if entry:
                    events.append(entry)
            if events:
                initial['safety_events'] = events
        else:
            contract = (gt.get('dynamic_key_constraints') or {}).get('writer_contract') or {}
            if not contract.get('activity_intent') or 'public_place_constraints' not in contract:
                raise ValueError('saved_legacy_safety_selected_C0_missing')
            c0 = _pick(contract, ('activity_intent', 'public_place_constraints'))
            context = _context(contract.get('task_context') or {})
    elif kind == 'region_aware':
        saved = gt.get('stage3_private_evidence') or {}
        if not saved.get('activity_intent') or not any(k in saved for k in
                ('writer_public_place_constraints', 'ordinary_constraints')):
            raise ValueError('saved_region_selected_C0_missing')
        c0 = _pick(saved, ('activity_intent', 'writer_public_place_constraints'))
        if 'writer_public_place_constraints' not in c0:
            c0['ordinary_constraints'] = deepcopy(saved['ordinary_constraints'])
        rule = saved.get('selected_regional_rule') or {}
        if rule.get('statement'):
            c0['regional_dependency'] = {'statement': deepcopy(rule['statement'])}
    else:
        raise ValueError('unsupported_single_place_direction_source:' + str(kind))
    payload = _base(source, place_direction_facts(source, p0_place), complexity, c0)
    if context:
        payload['context'] = context
    if initial:
        payload['initial_world_facts'] = initial
    return payload


def _saved_itinerary_contract(source):
    gt = source.get('gt') or {}
    path = Path(source['folder']) / 'generation_log' / 'llm_in.txt' if source.get('folder') else None
    if path is not None and path.is_file():
        messages = json.loads(path.read_text(encoding='utf-8-sig'))
        record = next((json.loads(m['content']) for m in reversed(messages) if m.get('role') == 'user'), None)
        if (isinstance(record, dict) and isinstance(record.get('fixed_events'), list)
                and isinstance(record.get('activity_groups'), list) and record['activity_groups'] and all(
                'public_place_constraints' in g for g in record['activity_groups'])):
            return record
        raise ValueError('saved_itinerary_writer_selected_C0_invalid')
    snapshot = gt.get('dynamic_key_constraints') or {}
    if (snapshot.get('evidence') or {}).get('origin') == 'recorded_writer_input':
        return deepcopy(snapshot['writer_contract'])
    # Explicitly saved fields only: never build a new Writer request from DAG clocks.
    requirements = (gt.get('scenario') or {}).get('public_requirements', gt.get('public_requirements'))
    fixed = gt.get('fixed_events', (gt.get('scenario') or {}).get('fixed_events'))
    if isinstance(requirements, list) and requirements and isinstance(fixed, list):
        from .writer_constraints import _selected
        return {'public_requirements': [_selected(r) for r in requirements], 'fixed_events': deepcopy(fixed)}
    raise ValueError('saved_itinerary_selected_C0_and_fixed_events_required')


def itinerary_direction_payload(source, inputs, complexity):
    record = _saved_itinerary_contract(source)
    c0 = {'fixed_events': deepcopy(record.get('fixed_events') or [])}
    if 'activity_groups' in record:
        groups = []
        for group in record['activity_groups']:
            item = _pick(group, ('requirement_id', 'day', 'weekday', 'public_place_constraints'))
            intent = group.get('activity_intent') or {}
            item['activity_intent'] = _pick(intent, ('activity_direction',))
            groups.append(item)
        c0['activity_groups'] = groups
        ids = {g.get('requirement_id') for g in groups}
    else:
        c0['public_requirements'] = deepcopy(record['public_requirements'])
        ids = {r.get('requirement_id') for r in record['public_requirements']}
    gt = source.get('gt') or {}
    dag = (gt.get('scenario') or {}).get('construction_dag') or gt.get('construction_dag') or {}
    nodes = {(day.get('day'), n.get('node_id')): n for day in dag.get('days', [])
             for n in day.get('timeline', []) if n.get('block_kind') == 'poi_activity'}
    p0 = []
    for slot in inputs:
        node = nodes.get((slot.get('day'), slot['slot_id'])) or {}
        requirement_id = node.get('requirement_id')
        if not requirement_id or requirement_id not in ids:
            raise ValueError('direction_slot_C0_binding_missing:' + slot['slot_id'])
        p0.append({'slot_id': slot['slot_id'], 'requirement_id': requirement_id,
                   'day': slot.get('day'), 'activity': slot.get('activity_direction'),
                   'poi': place_direction_facts(source, slot.get('p0') or {})})
    payload = _base(source, p0, complexity, c0)
    context = _context(record.get('trip_context') or {})
    if context:
        payload['context'] = context
    return payload
