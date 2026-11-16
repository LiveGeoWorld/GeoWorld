"""Construct target C after fixing P1; do not edit initial C or static artifacts."""

from copy import deepcopy

from task_module.task_types.itinerary.requirement_builder import _natural_unique_facts


class _BoundRoutes:
    """Lazy native cache access; never project the full city route cache."""
    def __init__(self, source):
        self.source, self.cache = source, None
        self.rows = {}

    def _get_cache(self):
        if self.cache is None:
            from world_module.registry import resolve_world_route_cache
            from .frozen_assets import route_cache_at
            from .route_authoring import current_authoring
            parts = self.source.get('world_binding', '').split('/')
            if len(parts) != 3:
                raise ValueError('target_C_world_binding_missing')
            path = resolve_world_route_cache(parts[0], parts[1], parts[2].removeprefix('v'))
            if not path:
                raise ValueError('target_C_route_cache_missing')
            authoring = current_authoring()
            self.cache = authoring.cache_at(path) if authoring else route_cache_at(path)
        return self.cache

    def get(self, origin, destination, mode):
        row = self._get_cache().get(origin, destination, mode)
        if row:
            self.rows[(origin['place_id'], destination['place_id'], mode)] = deepcopy(row)
        return row

    def resolve(self, origin, destination, mode):
        from .route_authoring import current_authoring
        authoring = current_authoring()
        if authoring:
            return authoring.lookup(self._get_cache(), origin, destination, mode)
        return self.get(origin, destination, mode)


def itinerary_target_constraints(source, target, *, route_cache=None, route_resolver=None):
    """Reuse static minimum distinguishing C search, only for replaced slots.

    Candidate/proof records stay private. The event author receives selected C1,
    not an invitation to invent a predicate and hope it uniquely selects P1.
    """
    gt = source.get('gt') or {}
    if 'itinerary_constraint_candidates' not in gt:
        return None  # Old standalone replay fixtures have no construction universe.
    candidates = gt['itinerary_constraint_candidates']
    from .route_projection import source_places
    place_lookup = source_places(source)
    place_lookup.update({p['place_id']: p for p in candidates})
    if route_cache is None:
        route_cache = _BoundRoutes(source)
        route_resolver = route_cache.resolve
    scenario = gt.get('scenario') or {}
    original = {(d['day'], n['node_id']): n
                for d in (scenario.get('construction_dag') or {}).get('days', [])
                for n in d.get('timeline', [])}
    requirements = scenario.get('public_requirements') or []
    selected = (target.get('post_event_solver_input') or {}).get('scenario') or {}
    changes, audit = [], []
    for day in (selected.get('construction_dag') or {}).get('days', []):
        timeline = day.get('timeline') or []
        for node_index, node in enumerate(timeline):
            before = original.get((day['day'], node['node_id']), {})
            if node.get('block_kind') != 'poi_activity' or before.get('place_id') == node.get('place_id'):
                continue
            bound = [(i, r) for i, r in enumerate(requirements)
                     if r.get('requirement_id') == before.get('requirement_id')]
            if len(bound) != 1:
                raise ValueError('target_C_requirement_binding_missing:' + node['node_id'])
            index, c0 = bound[0]
            service = node.get('selected_service_type') or node.get('event_type') or c0.get('activity_direction')
            poi = next((p for p in candidates if p.get('place_id') == node.get('place_id')
                        and p.get('service_type') == service), None)
            if poi is None:
                raise ValueError('target_C_frozen_candidate_missing:' + node['node_id'])
            constraints, matches = _natural_unique_facts(
                poi, candidates, int(day.get('weekday_index') or 0), timeline=timeline,
                node_index=node_index, route_cache=route_cache,
                place_lookup=place_lookup, route_resolver=route_resolver)
            matching_ids = sorted({p['place_id'] for p in matches})
            if matching_ids != [poi['place_id']]:
                # This is a failed construction attempt, not invalid static GT.
                raise ValueError(f'target_C_construction_ambiguous:{node["node_id"]}:{matching_ids}')
            proof = deepcopy(constraints)
            for c in constraints:
                # Static schedule-repair evidence is not a user predicate. The
                # event author expresses the computed numeric range naturally.
                c.pop('_time_repair', None)
            c1 = deepcopy(c0)
            c1['constraints'] = constraints
            primary = poi.get('primary_service_type') or service
            required = poi.get('required_service_types') or [primary]
            if required == [primary]:
                c1.pop('service_types', None)
                c1['primary_service_type'] = primary
            else:
                c1.pop('primary_service_type', None)
                c1['service_types'] = deepcopy(required)
            c1['activity_direction'] = service
            changes.append({'slot_id': node['node_id'], 'requirement_id': c0['requirement_id'],
                            'constraint_ref': f'scenario.public_requirements.{index}',
                            'initial_requirement': deepcopy(c0), 'target_requirement': c1})
            audit.append({'slot_id': node['node_id'], 'target_place_id': poi['place_id'],
                          'comparison_universe_count': len(candidates),
                          'matching_place_ids': matching_ids, 'selected_fact_evidence': proof})
    return {'changes': changes, 'audit': audit}
