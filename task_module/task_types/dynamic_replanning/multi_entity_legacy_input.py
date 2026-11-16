"""Lossless adapter for currently formal participants/meeting writer records."""
from copy import deepcopy


def runtime_c0(source):
    from .multi_entity_direction import selected_c0
    raw = selected_c0(source)
    if 'activity' in raw:
        return raw
    meeting = raw.get('meeting') or {}
    if set(meeting) - {'duration_min', 'arrival_mode'} or meeting.get('arrival_mode') != 'independent':
        raise ValueError('legacy_multi_meeting_fields_require_adapter')
    if type(meeting.get('duration_min')) is not int or meeting['duration_min'] <= 0:
        raise ValueError('legacy_multi_explicit_duration_required')
    import math
    from task_module.task_types.multi_entity.legacy_choice_verification import LEGACY_BUDGET_CAP
    for person in raw['participants']:
        budget = person.get('budget')
        if budget is not None and not (isinstance(budget,str) and budget in LEGACY_BUDGET_CAP
                or type(budget) in (int,float) and math.isfinite(budget) and budget>=0):
            raise ValueError('legacy_multi_budget_semantics_not_supported')
    return {'participants': deepcopy(raw['participants']),
        'activity': {**deepcopy(meeting), 'required_place_type': None, 'legacy_selected_conditions': True},
        **({'additional_constraints': deepcopy(raw['additional_constraints'])} if 'additional_constraints' in raw else {})}


def attach_venue_facts(source, places):
    """Join original writer facts by the source's unambiguous POI identity only."""
    from pathlib import Path
    import json
    path = Path(source['folder'])/'generation_log/public_fact_projection.json' if source.get('folder') else None
    projection = json.loads(path.read_text(encoding='utf-8-sig')) if path and path.is_file() else (
        (source['gt'].get('scenario') or {}).get('public_fact_projection') or {})
    identities = source['gt'].get('candidate_restaurants') or source['gt'].get('candidate_places') or []
    facts = {}
    for item in projection.get('candidate_venues', []):
        matches = [p for p in identities if p['name'] == item['name']]
        if len(matches) != 1:
            raise ValueError('legacy_writer_venue_identity_ambiguous:' + item['name'])
        pid = matches[0]['place_id']
        if pid in facts:
            raise ValueError('legacy_writer_venue_identity_duplicated:' + pid)
        facts[pid] = deepcopy(item)
    for place in places:
        if place['place_id'] in facts:
            place['_legacy_writer_venue_fact'] = facts[place['place_id']]
    return places


def attribute_check(c0, place):
    """Reuse the historical selected-C comparisons; no inferred service values."""
    from task_module.task_types.multi_entity.selected_constraint_checks import compare_selected_C
    from task_module.task_types.multi_entity.legacy_choice_verification import LEGACY_BUDGET_CAP
    fact = place.get('_legacy_writer_venue_fact')
    if fact is None:
        priced = any(type(p.get('budget')) in (int,float) or isinstance(p.get('budget'),str) and p['budget'] in LEGACY_BUDGET_CAP
                     for p in c0['participants'])
        return {'status': 'excluded' if priced else 'unresolved',
            'failures': [{'constraint':'budget','reason':'missing_original_price_per_person'}] if priced else [],
            'missing_evidence': [{'field':'original_writer_venue_fact','place_id':place['place_id']}]}
    facts = {'participants':deepcopy(c0['participants']),
        'meeting':{k:deepcopy(c0['activity'][k]) for k in ('duration_min','arrival_mode')},
        'candidate_venues':[deepcopy(fact)]}
    checks = [c for c in compare_selected_C(facts, place, {}, legacy=True)
              if c['constraint']['type'] in {'party_size','dietary','budget'}]
    for check in checks:
        if check['constraint']['type']=='budget' and check['satisfied'] is None:
            check['satisfied']=False
            check['reason']='missing_required_price_fact'
    failed = [c for c in checks if c['satisfied'] is False]
    missing = [c for c in checks if c['satisfied'] is None]
    return {'status':'excluded' if failed else 'unresolved' if missing else 'feasible',
        'failures':failed,'missing_evidence':missing,'checks':checks}
