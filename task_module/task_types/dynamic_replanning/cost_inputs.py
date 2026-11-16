"""Small read-only cost inputs; never prepare a Dynamic episode or prove GT."""
import random

from task_module.task_types.itinerary.sampler import ItinerarySampler
from task_module.task_types.itinerary.generator import _resolve_itinerary_routing_place_ids
from task_module.task_types.region_aware.stage3_candidate_builder import Stage3CandidateBuilder


class CostInputs:
    def __init__(self, world, characters, route_payload, route_pool, *, region_assets=None):
        self.world, self.characters = world, characters
        self.route_payload, self.route_pool = route_payload, route_pool
        self.places = {p['place_id']: p for p in world.get('places', []) if p.get('place_id')}
        self.region_assets = region_assets
        self.region_builder = None
        self.region_pools = {}
        self.itinerary_universe = None

    def prepare(self, source):
        kind, original = source['task_type'], source['gt']
        if kind in {'route_planning', 'multi_entity'}:
            return source
        if kind == 'safety_planning':
            decision = original.get('safety_choice')
            if not isinstance(decision, dict):
                return source
            # These are the static activity's actual POIs, before ordinary C.
            places = {p['place_id']: p for p in decision.get('world', {}).get('places', []) if p.get('place_id')}
            ids = decision.get('activity_place_ids') or list((decision.get('identities') or {}).values())
            missing = [pid for pid in ids if pid not in places and pid not in self.places]
            if missing:
                raise ValueError(f'Safety 成本输入缺少地点坐标记录：{missing}')
            return {**source, 'gt': {'cost_safety_choice': True, 'character': decision['character'],
                'cost_candidates': [places.get(pid) or self.places[pid] for pid in ids],
                'cost_p0': decision.get('target_place_id')}}
        if kind == 'region_aware':
            if not self.region_assets:
                # Supports already projected in-memory input, without construction.
                return source
            if self.region_builder is None:
                self.region_builder = Stage3CandidateBuilder(world=self.world, characters=self.characters,
                    **self.region_assets)
            evidence = original.get('stage3_private_evidence') or {}
            rule_id = (evidence.get('selected_regional_rule') or {}).get('rule_id')
            if rule_id not in self.region_pools:
                matched, _ = self.region_builder.retrieve_rule_candidates(rule_id)
                self.region_pools[rule_id] = [r['place'] for r in matched]
            person = evidence.get('character') or {}
            character = next((p for p in self.characters.get('characters', [])
                if p.get('character_id') == person.get('character_id')), person)
            return {**source, 'gt': {'character': character, 'stage3_private_evidence': evidence,
                'dynamic_source_graph': {'main_pois': self.region_pools[rule_id]}}}
        if kind == 'itinerary':
            if self.itinerary_universe is None:
                ids = _resolve_itinerary_routing_place_ids(self.world, self.route_pool, self.route_payload.get('cache', []))
                # Candidate projection never queries routes; no route cache required.
                sampler = ItinerarySampler(self.world, self.characters, None,
                    rng=random.Random(0), routing_place_ids=ids)
                self.itinerary_universe = sampler.routing_activity_candidates()
            pools = {}
            for menu in original.get('menus', []):
                for slot in [*menu.get('required_slots', []), *menu.get('optional_slots', [])]:
                    if slot.get('event_type') == 'personal_activity':
                        continue
                    current = next(iter(slot.get('candidates') or []), {})
                    required = set(current.get('required_service_types') or [])
                    selected = current.get('selected_service_type') or current.get('service_type')
                    if selected:
                        required.add(selected)
                    pools[str(slot.get('slot_id') or '')] = {'candidate_pool': [p for p in self.itinerary_universe
                        if required.issubset(set(p.get('service_types') or []))]}
            return {**source, 'gt': {'construction_dag': original.get('construction_dag') or
                (original.get('scenario') or {}).get('construction_dag'),
                'correct_itinerary': original.get('correct_itinerary'),
                'itinerary_dynamic_candidate_pools': pools}, '_cost_places': self.places}
        raise ValueError(f'Unknown cost source: {kind}')
