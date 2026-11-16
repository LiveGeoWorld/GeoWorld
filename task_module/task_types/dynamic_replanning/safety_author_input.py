"""Safety event-author projection and isolated construction/replay view."""
from copy import deepcopy

from .prompt_inputs import clean


SAFETY_C1_AUTHOR_GUIDANCE = """
Task and input interpretation
You receive an existing place-selection request, its original requirements and
reference place, complete updated requirements, a designated final place, and
fixed competing places that also satisfy the updated requirements after the
original Safety events have taken effect.
- original_request is the original user request.
- target_constraint_changes supplies initial_requirement, target_requirement,
  their script-computed requirement_diff, and the editable constraint_ref.
- p0 is the original reference place. fixed_p1 is the designated final place.
  Link their place_id values to the supplied place facts.
- fixed_target_group.distractor_place_ids identifies the fixed competing places.
- initial_constraints_and_facts provides the full filtered candidate pool,
  original place and traveler facts. These facts do not automatically become
  user requirements; the supplied requirement snapshots define those.
- initial_safety_risks describes the original events, their effects and windows.
- initial_safety_state supplies already processed opening/availability and
  effective route minutes at the fixed use time. Original-event delays are
  already included: do not add them again. frozen_route_records contains
  baseline navigation evidence for choosing actual affected road sections.
- initial_app_state, time_context and the attached map provide existing App
  states, the event window and spatial evidence.

Event construction objective
Use the actual requirement differences and frozen place/route facts to choose
natural event mechanisms, Apps and combinations that realize the supplied
changes, keep the designated place feasible and make its fixed competitors
infeasible. Consider the whole candidate pool, including places unavailable
under the original events, so only the designated place is finally valid.
The target, updated requirements and competing places are already determined;
do not select them again. Competitor count does not prescribe event count.
Public content and structured effects must express the same changes.
Choose mechanisms from the evidence; no particular event combination is required.

Time and numeric interpretation
Keep the supplied use_time and starting_place unchanged. Distinguish event
occurrence from the fixed service-use time. Numeric in_ranges is the union (OR)
of at most three ranges; separate conditions are ANDed. Preserve units and
endpoint inclusivity. Route durations are minutes after the original effects;
opening-bound endpoints are minutes since midnight, expressed as clock times.
Original events are existing world information, not a request to rewrite them.
"""


def prepare_event_source(source, target):
    """Never mutate historical sources; preserve original E0 reference indices."""
    result = deepcopy(source)
    gt = result['gt']
    d = gt['safety_choice']
    selection = target['target_selection']
    construction = target['target_constraint_construction']
    places = d['world']['places']
    indices = {p['place_id']: i for i, p in enumerate(places)}
    for place in selection['final_pool']:
        if place['place_id'] in indices:
            places[indices[place['place_id']]] = deepcopy(place)
        else:
            indices[place['place_id']] = len(places)
            places.append(deepcopy(place))
    district_ids = {r.get('district_id') for r in d['world'].get('districts', [])}
    for ident, name in result['_p1_city_context']['district_names'].items():
        if ident not in district_ids:
            d['world'].setdefault('districts', []).append({'district_id': ident, 'name': name})
    d['activity_place_ids'] = [p['place_id'] for p in selection['final_pool']]
    d['dynamic_public_requirements'] = deepcopy(construction['initial_requirement'])
    d['dynamic_c1_target_requirements'] = deepcopy(construction['target_requirement'])
    d['dynamic_c1_target_place_id'] = selection['selected_p1_place_id']
    # Original d.route_cache stays intact: E0 source_ref uses its array indices.
    from .source_route_effects import frozen_routes
    rows = {r['route_id']: deepcopy(r) for r in frozen_routes(source)}
    for r in target['route_preparation']['records']:
        rows[r['route_id']] = deepcopy(r)
    gt['dynamic_route_graph'] = {'route_records': list(rows.values())}
    return result


def project_safety_input(source, target, payload):
    d = source['gt']['safety_choice']
    selection = target['target_selection']
    construction = target['target_constraint_construction']
    before = construction['initial_requirement']
    payload['target_constraint_changes'] = [{
        'constraint_ref': 'safety_choice.dynamic_public_requirements',
        'initial_requirement': deepcopy(before),
        'target_requirement': deepcopy(construction['target_requirement']),
        'requirement_diff': deepcopy(construction['changes'])}]
    payload['fixed_target_group'] = {'p1': deepcopy(selection['selected_p1_identity']),
        'distractor_place_ids': deepcopy(selection['fixed_distractor_place_ids'])}
    original = (target.get('baseline_solution') or {}).get('place_id')
    person_keys = ('character_id', 'name', 'mobility', 'home_place_id', 'home_place_name')
    payload['initial_constraints_and_facts'] = {
        'character': {k: deepcopy(d['character'][k]) for k in person_keys if k in d['character']},
        'candidate_places': clean(selection['final_pool']),
        'original_place': clean(next((p for p in d['world']['places'] if p['place_id'] == original), {}))}
    payload['initial_key_constraints'] = deepcopy(before)
    overlay = target['initial_safety_effects']
    payload['initial_safety_state'] = {'at_time': overlay['at_time'],
        'candidates': [{k: deepcopy(p[k]) for k in ('place_id', 'name', 'unavailable',
            'open_at_task_time', 'event_refs', 'routes')} for p in overlay['pool_after']]}
    for item, record in zip(payload['initial_safety_risks'], d['events']):
        item['original_event'] = clean(record['event'], geometry=True)
    payload['_private_map_facts'] = {'core_places': deepcopy([*selection['final_pool'],
            payload['initial_constraints_and_facts']['original_place']]),
        'all_routes_in_task': deepcopy(payload['frozen_route_records'])}
    return payload
