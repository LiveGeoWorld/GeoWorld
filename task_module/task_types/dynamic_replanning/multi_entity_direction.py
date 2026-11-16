"""Exact selected C0 and P0-only facts for Multi-Entity direction authoring."""
from copy import deepcopy
import json
from pathlib import Path

from .p1_direction import normalize_candidate


def original_p0_place_id(gt):
    """Use the same current/legacy P0 identity contract as target selection."""
    if gt.get('expected_place_id'):
        return str(gt['expected_place_id'])
    service_id = str((gt.get('scenario') or {}).get('target_service_id') or '')
    if not service_id:
        return ''
    return str(next((p.get('place_id') for p in
                     gt.get('candidate_places') or gt.get('candidate_restaurants') or []
                     if str(p.get('service_id') or '') == service_id), '') or '')


def selected_c0(source):
    """Read saved requirements; never infer C from profiles or today's Writer."""
    gt = source.get('gt') or {}
    path = (Path(source['folder']) / 'generation_log' / 'public_fact_projection.json'
            if source.get('folder') else None)
    if path is not None and path.is_file():
        projection = json.loads(path.read_text(encoding='utf-8-sig'))
    else:
        projection = (gt.get('scenario') or {}).get('public_fact_projection')
    if not isinstance(projection, dict) or not projection.get('participants') or not (
            isinstance(projection.get('activity'), dict) or isinstance(projection.get('meeting'), dict)):
        raise ValueError('saved_multi_entity_selected_C0_missing_or_invalid')
    # Older projections may also contain candidate_venues, which are not C0.
    # Keep actual additions as well as the original participant/activity fields.
    return {k: deepcopy(projection[k]) for k in
            ('participants', 'activity', 'meeting', 'additional_constraints') if k in projection}


def place_direction_facts(source, p0_place):
    """Read only the same P0's saved facts, without old-pool eligibility cuts."""
    attributes = normalize_candidate(p0_place)
    if not attributes.get('coarse_region') and p0_place.get('district'):
        attributes['coarse_region'] = str(p0_place['district'])
    p0_id = p0_place.get('place_id')
    bound = [p for p in (source.get('world_slice') or {}).get('places', [])
             if p0_id and p.get('place_id') == p0_id]
    records = (bound if len(bound) == 1 else []) + [source.get('_direction_p0_place') or {}]
    records += [r.get('facts') or {} for r in (source.get('dynamic_spatial_evidence') or {}).get('places', [])
                if p0_id and r.get('place_id') == p0_id]
    for record in records:
        if record.get('place_id') not in (None, p0_id):
            continue
        for key, value in normalize_candidate(record).items():
            if not attributes.get(key) and value:
                attributes[key] = value
    return {'name': p0_place.get('name') or p0_place.get('place_name') or '',
            'attributes': {k: v for k, v in attributes.items() if v}}


def build_direction_payload(source, p0_place, complexity):
    return {
        'task_type': 'multi_entity',  # Routing only; omitted from model-facing User JSON.
        'original_task': source.get('user_prompt', ''),
        'c0': selected_c0(source),
        'p0': place_direction_facts(source, p0_place),
        'complexity': complexity,
    }
