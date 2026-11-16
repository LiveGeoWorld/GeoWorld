"""Selected itinerary evidence for event authoring, not a new scheduling gate."""

from copy import deepcopy

from .prompt_inputs import clean
from .route_projection import dag_pairs


def project_itinerary_input(source, target, payload):
    """Keep C, fixed destinations, reference clocks and route facts distinct."""
    gt = source.get('gt') or {}
    original = (gt.get('scenario') or {}).get('construction_dag') or {}
    selected = ((target.get('post_event_solver_input') or {}).get('scenario') or {}).get('construction_dag') or original
    nodes = {(d['day'], n['node_id']): n for d in selected.get('days') or []
             for n in d.get('timeline') or []}
    activities, ids = [], set()
    fields = ('node_id', 'block_kind', 'event_type', 'requirement_id',
              'place_id', 'place_name', 'from_place_id', 'to_place_id')
    for day in original.get('days') or []:
        for before in day.get('timeline') or []:
            after = nodes.get((day['day'], before['node_id']), before)
            for item in (before, after):
                ids.update(str(item[k]) for k in ('place_id', 'from_place_id', 'to_place_id') if item.get(k))
            row = {'day': day['day'], **{k: deepcopy(after[k]) for k in fields if k in after},
                   'original_place_id': before.get('place_id'),
                   'reference_arrangement': {k: deepcopy(before[k]) for k in ('start', 'end', 'mode', 'activity_name') if k in before}}
            if before.get('block_kind') == 'poi_activity':
                row['target_changed'] = before.get('place_id') != after.get('place_id')
            activities.append(row)
    places = {}
    # Pool rows contain activity-specific factual enrichments; do not replace
    # these with bare endpoint or world-slice identities.
    for menu in gt.get('menus') or []:
        for key in ('required_slots', 'optional_slots'):
            for slot in menu.get(key) or []:
                for place in slot.get('candidates') or []:
                    if str(place.get('place_id')) in ids:
                        places[place['place_id']] = clean(place, geometry=True, routes=True)
    for pool in (gt.get('itinerary_dynamic_candidate_pools') or {}).values():
        for place in pool.get('candidate_pool') or []:
            if str(place.get('place_id')) in ids:
                places[place['place_id']] = clean(place, geometry=True, routes=True)
    for place in [gt.get('hotel') or {}, *(source.get('world_slice') or {}).get('places', [])]:
        if str(place.get('place_id')) in ids:
            places.setdefault(place['place_id'], clean(place, geometry=True, routes=True))
    pairs = dag_pairs(original) | dag_pairs(selected)
    payload['frozen_route_records'] = [r for r in payload.get('frozen_route_records') or []
        if (r.get('origin_place_id'), r.get('dest_place_id')) in pairs]
    payload['initial_constraints_and_facts'] = {
        'character': clean(gt.get('character') or {}, geometry=True, routes=True),
        'places': list(places.values())}
    # Spatial reference identity is needed, but copying the full raw Google
    # record here would repeat POI facts and unrelated provider metadata.
    area = payload.get('frozen_area_evidence') or {}
    payload['frozen_area_evidence'] = {
        'world_binding': area.get('world_binding'),
        'places': [{k: deepcopy(p[k]) for k in ('source_ref', 'place_id', 'name', 'location') if k in p}
                   for p in area.get('places') or [] if str(p.get('place_id')) in ids],
        'districts': deepcopy(area.get('districts') or [])}
    payload['itinerary_planning_context'] = {
        'activities_in_reference_order': activities,
        'interpretation': 'All selected P1 activities, including unchanged ones, remain in scope. '
            'reference_arrangement is the computed P0 plan, not additional user C. '
            'Explicit requirements and fixed appointments come from initial_key_constraints. '
            'Use the related incoming/outgoing route catalog without requiring the old mode. '
            'Events update C/state; subsequent scheduling computes clocks under effective C. '
            'An internally chosen transport mode does not require its own permission event.'}
    # Do not duplicate a complete solver DAG/certificate alongside the compact
    # reference plan or present a stale allocation test as target infeasibility.
    payload['p0'] = {'place_ids': [n.get('place_id') for d in original.get('days') or []
        for n in d.get('timeline') or [] if n.get('block_kind') == 'poi_activity']}
    payload.pop('p1_feasibility_preview', None)
    return payload
