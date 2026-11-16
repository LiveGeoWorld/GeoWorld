"""Fixed-C1 Region event input; examples belong only in diagnostic artifacts."""
from copy import deepcopy

REGION_C1_AUTHOR_GUIDANCE = """
Task and input interpretation
The input specifies an original place-selection request and follow-up events
to construct. p0 is its original reference place; fixed_p1 is the designated
final place. Link their identities to the supplied place facts. p0 is a reference
answer, not evidence that the user requested, selected or discussed that place.
Use the original request and supplied public conversation to establish what the
user previously said.
- target_constraint_changes provides initial_requirement, target_requirement,
  and requirement_diff: the original requirements, the complete fixed updated
  requirements, and their differences. Use the supplied constraint_ref.
- fixed_target_group.distractor_place_ids identifies the fixed competing places
  that also satisfy target_requirement before the new events.
- initial_constraints_and_facts.places contains the complete filtered candidate
  pool. original_place provides the original answer's facts separately.
- initial_app_state, time_context, frozen_route_records and the attached map
  provide existing App states, the event window and spatial evidence.
Concrete requirements derived from regional knowledge are included in the
supplied requirement snapshots. Realize their specified changes without
redefining them. A withdrawn requirement no longer restricts place selection;
its regional source text remains provenance. Background and place facts do
not automatically become extra user requirements.
Place categories and specific subtypes have different meanings. A category
requirement includes its qualifying subtypes; it does not exclude a venue merely
because that venue has a more specific primary type. Preserve this distinction
in public language and use the supplied complete candidate pool, including any
original reference place it contains, when considering competing choices.

Event construction objective
Construct events that realize the supplied requirement differences and change
the relevant world state so that only the designated final place satisfies the
effective requirements across the complete candidate pool.
The final place, updated requirements and competing places are already fixed.
Choose the event mechanisms, Apps, number and combination from the supplied
facts. The number of competing places does not prescribe the number of events.
Use the shared App descriptions, effect meanings and public-message voice rules
for the chosen App, actual issuer and situation.
Consider the combined effects of the whole chain. Multiple events may affect the
same place or requirement when the situation supports it; avoid redundant updates,
unintended overwrites and inconsistent simultaneous effects.

Structured requirements and numeric interpretation
For a requirement update, use the supplied complete target_requirement as value
for its constraint_ref. When regional_applicability is included, copy all
script-provided entries unchanged. These record support for the concrete regional
requirement, not the final selection result. Do not infer or rewrite this table,
or expose it in public messages.
The complete target requirements are fixed. The structured update carries them
in full. Public messages communicate the actual change in the ongoing situation,
without mechanically restating unchanged requirements or describing edits to a
search filter. Preserve all information needed to understand the change.
For numeric conditions, preserve values, units and endpoint inclusivity.
These boundaries have already been checked by the script; do not round them.
Describe a listed price-range endpoint as such, rather than substituting the
person's intended spending or a per-person amount not supported by the facts.
in_ranges means the union of at most three ranges; separate conditions use AND.
"""


def applicability(source, target, requirement):
    from .region_c1_conditions import RegionSemantics
    adapter = RegionSemantics(source, target)
    req = {'activity_intent': requirement['activity_intent']}
    return [{'place_id': p['place_id'], 'applies': adapter.regional_support(p, req) is True}
            for p in target['target_selection']['final_pool']]


def prepare_event_source(source, target):
    if source['gt'].get('dynamic_region_c1'):
        return deepcopy(source)
    result = deepcopy(source)
    gt, selection = result['gt'], target['target_selection']
    construction = target['target_constraint_construction']
    initial, final = (deepcopy(construction[k]) for k in ('initial_requirement', 'target_requirement'))
    initial['regional_applicability'] = applicability(source, target, initial)
    final['regional_applicability'] = applicability(source, target, final)
    p0 = (target.get('baseline_solution') or {}).get('place_id')
    if not p0:
        p0 = (target['baseline_solution'].get('place_ids') or [None])[0]
    gt['dynamic_initial_place'] = deepcopy(next(p for p in source['_p1_city_context']['places'] if p['place_id'] == p0))
    old_graph = gt.get('dynamic_source_graph') or {}
    rows = {r['route_id']: deepcopy(r) for r in old_graph.get('route_records', []) if r.get('route_id')}
    for p in target.get('route_preparation', {}).get('candidates', []):
        for r in p.get('records', []):
            rows[r['route_id']] = deepcopy(r)
    route_data = deepcopy(old_graph.get('route_data') or {})
    for r in rows.values():
        facts=r.get('route') or {}
        if facts.get('available') is False or type(facts.get('duration_s')) not in (int,float) or facts['duration_s'] <= 0:
            continue
        route_data.setdefault(f"{r['origin_place_id']}->{r['dest_place_id']}",{})[r['mode']] = {
            'duration_min':max(1,facts['duration_s']//60),'distance_m':facts.get('distance_m'),
            'route_id':r['route_id']}
    gt['dynamic_source_graph'] = {**old_graph, 'main_pois': deepcopy(selection['final_pool']),
        'distractors': [], 'route_records': list(rows.values()),'route_data':route_data}
    gt['region_effective_requirement'] = initial
    gt['region_ordinary_constraints'] = deepcopy(initial['ordinary_constraints'])
    gt['dynamic_region_c1'] = {'initial_requirement': initial, 'target_requirement': final}
    result['_region_fixed_target'] = deepcopy(target)
    return result


def _person_reference(person):
    """Selected requirements live in C, not in the raw world biography."""
    result = {k: deepcopy(person[k]) for k in
              ('character_id', 'name', 'name_romanized', 'location', 'starting_place') if k in person}
    mobility = person.get('mobility') or {}
    if not result.get('location') and all(mobility.get(k) is not None for k in ('lat', 'lng')):
        result['location'] = {k: deepcopy(mobility[k]) for k in ('lat', 'lng')}
    return result


def _app_state_references(value):
    if isinstance(value, list):
        return [_app_state_references(v) for v in value]
    if not isinstance(value, dict):
        return deepcopy(value)
    result = {}
    for key, child in value.items():
        if key == 'participants' and isinstance(child, list):
            result[key] = [_person_reference(p) if isinstance(p, dict) and p.get('character_id')
                           else _app_state_references(p) for p in child]
        elif key in {'character', 'traveler'} and isinstance(child, dict) and child.get('character_id'):
            result[key] = _person_reference(child)
        else:
            result[key] = _app_state_references(child)
    return result


def project_input(source, target, payload):
    from .prompt_inputs import clean
    gt = source['gt']
    bundle = gt['dynamic_region_c1']
    payload['target_constraint_changes'] = [{'constraint_ref': 'region_effective_requirement',
        'initial_requirement': deepcopy(bundle['initial_requirement']),
        'target_requirement': deepcopy(bundle['target_requirement']),
        'requirement_diff': deepcopy(target['target_constraint_construction']['changes'])}]
    payload['fixed_target_group'] = {'p1': deepcopy(target['target_selection']['selected_p1_identity']),
        'distractor_place_ids': deepcopy(target['target_selection']['fixed_distractor_place_ids'])}
    payload['initial_key_constraints'] = deepcopy(bundle['initial_requirement'])
    person = gt.get('character') or (gt.get('stage3_private_evidence') or {}).get('character') or {}
    payload['initial_constraints_and_facts'] = {
        'character': clean(_person_reference(person)),
        'places': clean(target['target_selection']['final_pool'], geometry=True, routes=True),
        'original_place': clean(gt['dynamic_initial_place'], geometry=True, routes=True)}
    ids = {p['place_id'] for p in target['target_selection']['final_pool']} | {gt['dynamic_initial_place']['place_id']}
    payload['p0'] = {'place_ids': [gt['dynamic_initial_place']['place_id']]}
    payload['initial_app_state'] = _app_state_references(payload.get('initial_app_state') or {})
    endpoints = set(ids)
    cid = person.get('character_id')
    if cid:
        endpoints.update({cid, 'character:' + cid})
    origin = person.get('starting_place') or {}
    if origin.get('place_id'):
        endpoints.add(origin['place_id'])
    routes = [deepcopy(r) for r in payload.get('frozen_route_records') or []
              if r.get('origin_place_id') in endpoints and r.get('dest_place_id') in endpoints
              and (r.get('origin_place_id') in ids or r.get('dest_place_id') in ids)]
    payload['frozen_route_records'] = routes
    area = payload.get('frozen_area_evidence') or {}
    places = {p['place_id']: p for p in [*target['target_selection']['final_pool'], gt['dynamic_initial_place']]}
    districts = {p.get('district_id') for p in places.values()} - {None, ''}
    payload['frozen_area_evidence'] = {**area,
        'places': [p for p in area.get('places', []) if p.get('place_id') in ids],
        'districts': [d for d in area.get('districts', []) if d.get('district_id') in districts]}
    payload['_private_map_facts'] = {'core_places': deepcopy(list(places.values())),
                                   'all_routes_in_task': deepcopy(routes)}
    return payload


def valid_requirement(value, gt):
    """Bounded native Region condition shapes; script-owned applicability only."""
    from .numeric_ranges import normalize_ranges
    from .safety_c1_conditions import NUMERIC
    from decimal import Decimal
    if not isinstance(value, dict) or set(value) != {'activity_intent','ordinary_constraints','regional_applicability'}:
        return False
    bundle = gt['dynamic_region_c1']
    if value.get('activity_intent') not in [bundle['initial_requirement']['activity_intent'], bundle['target_requirement']['activity_intent']]:
        return False
    if (not isinstance(value['regional_applicability'],list) or any(
            not isinstance(r,dict) or set(r) != {'place_id','applies'} or type(r['applies']) is not bool
            for r in value['regional_applicability'])):
        return False
    matching = next(v for v in bundle.values() if v['activity_intent'] == value['activity_intent'])
    if value['regional_applicability'] != matching['regional_applicability']:
        return False
    conditions = value.get('ordinary_constraints')
    if not isinstance(conditions, list):
        return False
    known = NUMERIC | {'primary_type','district_name','service_feature','price_target_amount','rating_band','service_category'}
    fields = {'type','operator','constraint_id','enabled','value','minimum','maximum','unit',
              'transportation_mode','origin_relation','ranges','weekday_index','duration_basis'}
    try:
        for c in conditions:
            if not isinstance(c, dict) or set(c) - fields or c.get('type') not in known:
                return False
            if 'enabled' in c and type(c['enabled']) is not bool:
                return False
            kind = c['type']
            if 'weekday_index' in c and (kind not in {'opens_by','closes_at_or_after'}
                    or type(c['weekday_index']) is not int or not 0 <= c['weekday_index'] <= 6):
                return False
            if c.get('operator') == 'in_ranges':
                if kind not in NUMERIC or not 1 <= len(c['ranges']) <= 3:
                    return False
                normalize_ranges(c['ranges'])
            elif kind == 'route_duration_range' and c.get('duration_basis') == 'exact_seconds':
                lo, hi = c.get('minimum'), c.get('maximum')
                operator = 'at_most' if lo is None else 'at_least' if hi is None else 'between'
                if (lo is None and hi is None) or c.get('operator') != operator:
                    return False
                normalize_ranges([{'minimum':lo,'maximum':hi}])
            elif kind in {'route_duration_range','walking_distance_range'}:
                if c['minimum'] is None or c['maximum'] is None:
                    return False
                normalize_ranges([{'minimum':c['minimum'],'maximum':c['maximum']}])
            elif kind in NUMERIC | {'price_target_amount'}:
                number = Decimal(str(c['value']))
                if not number.is_finite() or number < 0:
                    return False
            elif not isinstance(c.get('value'),str) or not c['value'].strip():
                return False
            if kind=='rating_band' and c['value'] not in {'below_3_5','3_5_to_3_9','4_0_to_4_4','4_5_plus'}:
                return False
            if kind.startswith('price_') and not c.get('unit'):
                return False
            if kind in {'route_duration_range','walking_distance_range'}:
                if c.get('transportation_mode') not in {'WALK','DRIVE','TRANSIT','BICYCLE'} or c.get('unit') != ('minute' if kind=='route_duration_range' else 'meter'):
                    return False
                if c.get('origin_relation','starting_place_to_target') != 'starting_place_to_target':
                    return False
    except (KeyError, TypeError, ValueError, ArithmeticError):
        return False
    return True
