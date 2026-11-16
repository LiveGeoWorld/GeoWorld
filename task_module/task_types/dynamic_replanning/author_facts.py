"""Task projection for the event author; full world evidence stays script-side."""

from copy import deepcopy
from .prompt_inputs import clean


def _identities(value, key):
    if isinstance(value, dict):
        result = {str(value[key])} if value.get(key) else set()
        for child in value.values():
            result.update(_identities(child, key))
        return result
    if isinstance(value, list):
        return set().union(*(_identities(child, key) for child in value)) if value else set()
    return set()


def author_facts(source, target):
    gt = source.get("gt") or {}
    # The sampler pool is used to SELECT P1. Once selected, it is not the
    # event author's search universe. Retain facts for the original and fixed
    # replacement slots, without modifying the script's full candidate graph.
    facts = clean({key: value for key, value in gt.items()
                   if key not in {"itinerary_dynamic_candidate_pools", "dynamic_key_constraints",
                                  "itinerary_constraint_candidates"}})
    if target.get('target_constraint_construction') and source.get('task_type') == 'multi_entity':
        selection = target['target_selection']
        relevant = {selection['selected_p1_place_id'], *selection.get('fixed_distractor_place_ids', []),
                    (target.get('baseline_solution') or {}).get('place_id')}
        for key in ('candidate_places', 'candidate_restaurants'):
            if key in facts:
                facts[key] = [p for p in facts[key] if p.get('place_id') in relevant]
    if 'safety_choice' in facts:
        decision = facts['safety_choice']
        allowed = set(decision['activity_place_ids'])
        original_world = decision['world']
        anchor_refs = {(r.get('event', {}).get('scope') or {}).get('center_ref')
                       for r in decision.get('events', [])}
        places = [dict(p, source_ref=f'world#/places/{i}')
            for i, p in enumerate(original_world['places'])
            if p['place_id'] in allowed or f'world#/places/{i}' in anchor_refs]
        districts = {p.get('district_id') for p in places}
        # Do not recursively discover IDs in city-wide services, information
        # items or corridor catalogs: those are not this task's dependencies.
        decision['world'] = {'places': places, 'districts': [d for d in original_world.get('districts', [])
            if d.get('district_id') in districts]}
    selection = (target.get("target_selection") or {}).get("selected_p1_identity") or {}
    ids = _identities(facts, "place_id") | _identities(target.get("baseline_solution") or {}, "place_id")
    ids.update(str(v) for v in selection.get("place_ids", []))
    if selection.get("place_id"):
        ids.add(str(selection["place_id"]))
    for row in gt.get("itinerary_dynamic_route_cache") or []:
        ids.update(str(row[k]) for k in ("origin_place_id", "dest_place_id") if row.get(k))
    pools = gt.get("itinerary_dynamic_candidate_pools") or {}
    if pools:
        facts["itinerary_dynamic_candidate_pools"] = {
            key: {**{k: deepcopy(v) for k, v in pool.items() if k != "candidate_pool"},
                  "candidate_pool": [deepcopy(p) for p in pool.get("candidate_pool", [])
                                     if str(p.get("place_id")) in ids]}
            for key, pool in pools.items()}
    evidence = source.get("dynamic_spatial_evidence") or {}
    places = [row for row in evidence.get("places", []) if str(row.get("place_id")) in ids]
    district_ids = _identities(facts, "district_id")
    district_ids.update(str((row.get("facts") or {}).get("district_id")) for row in places)
    # Existing task risk scopes may name a district without a POI membership.
    def scopes(value):
        if isinstance(value, dict):
            if value.get("type") == "district" and value.get("id"):
                district_ids.add(str(value["id"]))
            for child in value.values():
                scopes(child)
        elif isinstance(value, list):
            for child in value:
                scopes(child)
    scopes(facts)
    area = {"world_binding": evidence.get("world_binding"),
            "places": deepcopy(places),
            "districts": [deepcopy(row) for row in evidence.get("districts", [])
                          if str(row.get("district_id")) in district_ids]}
    return facts, area
