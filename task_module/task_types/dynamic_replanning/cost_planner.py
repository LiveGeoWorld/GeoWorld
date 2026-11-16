"""Read-only whole-batch scenarios, not model decisions or GT validation."""

from copy import copy, deepcopy
import hashlib
import random
from statistics import mean
from types import SimpleNamespace

from task_module.task_types.route_planning.cost_planner import ReadOnlyRouteIndex, UNIT_PRICE_USD
from task_module.task_types.route_planning.sampler import RouteSampler
from .route_projection import dag_pairs, source_places


class CandidateExhausted(ValueError):
    """A read-only scenario made no acquisition, not a broken source."""


class QueryCounter:
    def __init__(self, index):
        self.index = index
        self.requests = self.hits = 0

    def get_or_compute(self, origin, destination, mode, client=None):
        if not origin.get('place_id') or not destination.get('place_id'):
            raise ValueError('成本预演缺少路线端点 ID')
        if any((p.get('location') or {}).get(k) is None
               for p in (origin, destination) for k in ('lat', 'lng')):
            raise ValueError('成本预演缺少路线端点坐标')
        if self.index.match_kind(origin, destination, mode) == 'missing':
            self.requests += 1
            self.index.mark_planned((origin['place_id'], destination['place_id'], mode, 'static_v1'),
                                    origin, destination, mode)
        else:
            self.hits += 1
        # Static helpers only project these dummy facts; never use them for GT.
        return {'route': {'available': False}, 'route_id': ''}

    get = get_or_compute

    def stats_snapshot(self):
        return {}


def itinerary_cost_timeline(gt):
    """Cost-only adjacency view; never solve or rewrite the inherited plan."""
    native = gt.get('construction_dag') or (gt.get('scenario') or {}).get('construction_dag')
    if native:
        return native
    days = (gt.get('correct_itinerary') or {}).get('days')
    if not days:
        raise ValueError('长程成本来源结构无法恢复：缺少 construction_dag 和 correct_itinerary.days')
    result = []
    for day in days:
        timeline = []
        previous = None
        for event in day.get('events', []):
            pid = event.get('place_id')
            if not pid:
                raise ValueError('长程成本来源结构无法恢复：已选活动缺少 place_id')
            if previous is not None:
                timeline.append({'block_kind': 'transit', 'from_place_id': previous, 'to_place_id': pid})
            slot = event.get('slot_id')
            replaceable = slot and not event.get('is_fixed') and event.get('event_type') != 'personal_activity'
            timeline.append({'block_kind': 'poi_activity' if replaceable else 'fixed',
                             'node_id': slot or event.get('event_id'), 'slot_id': slot, 'place_id': pid})
            previous = pid
        result.append({'day': day.get('day'), 'timeline': timeline})
    return {'days': result}


def itinerary_pairs(gt, rng):
    original = itinerary_cost_timeline(gt)
    dag = deepcopy(original)
    pools = gt.get('itinerary_dynamic_candidate_pools') or {}
    nodes = [n for day in dag.get('days', []) for n in day.get('timeline', [])
             if n.get('block_kind') == 'poi_activity']
    if any(str(n.get('node_id') or n.get('slot_id')) not in pools for n in nodes):
        raise ValueError('长程成本来源结构无法恢复：活动 slot 与候选池未对应')
    if not nodes:
        raise CandidateExhausted('长程已选日程中没有可替换 POI 活动')
    # Uninformed scenario proxy, independent of complexity labels/Agent RNG.
    if not any(p.get('place_id') and p['place_id'] != n.get('place_id')
               for n in nodes for p in pools[str(n.get('node_id') or n.get('slot_id'))]['candidate_pool']):
        raise CandidateExhausted('长程已选活动没有不同于该活动原地点的替代候选')
    for node in rng.sample(nodes, rng.randint(1, len(nodes))):
        pool = pools[str(node.get('node_id') or node.get('slot_id'))]['candidate_pool']
        candidates = [p for p in pool if p.get('place_id') and p['place_id'] != node.get('place_id')]
        if candidates:
            node['place_id'] = rng.choice(candidates)['place_id']
    for day in dag.get('days', []):
        timeline = day.get('timeline', [])
        for i, node in enumerate(timeline):
            if node.get('block_kind') != 'transit':
                continue
            before = next((n for n in reversed(timeline[:i]) if n.get('place_id')), None)
            after = next((n for n in timeline[i+1:] if n.get('place_id')), None)
            if before and after:
                node.update(from_place_id=before['place_id'], to_place_id=after['place_id'])
    return dag_pairs(original) | dag_pairs(dag)


def project_queries(source, rng, counter):
    kind, gt = source['task_type'], source['gt']
    if kind == 'route_planning':
        return
    if kind == 'itinerary':
        places = source.get('_cost_places') or source_places(source)
        for a, b in sorted(itinerary_pairs(gt, rng)):
            if a not in places or b not in places:
                raise ValueError('长程成本预演缺少 DAG 路线端点')
            for mode in RouteSampler._modes_for_distance(RouteSampler.distance(places[a], places[b])):
                counter.get(places[a], places[b], mode)
        return
    sampler = SimpleNamespace(route_cache=counter, route_sampler=RouteSampler)
    if kind == 'multi_entity':
        from task_module.task_types.multi_entity.sampler import MultiEntitySampler
        pool = gt.get('candidate_places') or gt.get('candidate_restaurants') or []
        p0 = gt.get('expected_place_id') or next((p.get('place_id') for p in pool
            if p.get('service_id') and p.get('service_id') == (gt.get('scenario') or {}).get('target_service_id')), None)
        pool = [p for p in pool if p.get('place_id') != p0]
        if not pool:
            raise ValueError('多主体成本预演缺少候选池')
        MultiEntitySampler.precheck_commutes(sampler, gt['participants'], [rng.choice(pool)], maps_client=True)
    elif kind == 'safety_planning':
        from task_module.task_types.safety_planning.sampler import SafetySampler
        if gt.get('cost_safety_choice'):
            from .frozen_assets import region_commutes
            pool = [p for p in gt['cost_candidates'] if p.get('place_id') != gt.get('cost_p0')]
            if not pool:
                raise ValueError('Safety 成本预演缺少候选池')
            region_commutes(counter, gt['character'], [rng.choice(pool)])
            return
        pool = [p for p in [gt.get('risky_target'), *(gt.get('alternatives') or [])] if p and p.get('place_id')]
        p0 = ((gt.get('counterfactual') or {}).get('with_static_risk') or {}).get('place_id')
        pool = list({p['place_id']: p for p in pool if p['place_id'] != p0}.values())
        if not pool:
            raise ValueError('Safety 成本预演缺少候选池')
        SafetySampler.precheck_commutes(sampler, gt['character'], rng.choice(pool), [], [], maps_client=True)
    elif kind == 'region_aware':
        from .frozen_assets import region_commutes
        if gt.get('dynamic_source_graph_error'):
            raise ValueError(f"Region 来源恢复失败：{gt['dynamic_source_graph_error']}")
        pool = (gt.get('dynamic_source_graph') or {}).get('main_pois') or []
        p0 = ((gt.get('stage3_private_evidence') or {}).get('target') or {}).get('place_id')
        pool = [p for p in pool if p.get('place_id') != p0]
        if not pool:
            raise CandidateExhausted('Region 的 R+ 中没有不同于 P0 的替代候选')
        region_commutes(counter, gt['character'], [rng.choice(pool)])
    else:
        raise ValueError('未知动态来源类型')


def build_dynamic_cost_preview(*, loader, targets, world, cache_payload, batch_seed, samples=24, cost_inputs=None):
    from .cost_inputs import CostInputs
    cost_inputs = cost_inputs or CostInputs(world, {}, cache_payload, {})
    pools = {}
    for kind, target in targets.items():
        if not target['additional']:
            continue
        pools[kind] = [s for s in loader._scan_type(kind) if loader._eligible(s)
                       and tuple(s['identity']) not in loader.derived]
        if len(pools[kind]) < target['additional']:
            raise ValueError('来源数量已变化，请重新确认派生配置')
    prepared, outcomes, exhausted, shortfalls = {}, [], [], []
    attempted = 0
    base_index = ReadOnlyRouteIndex(cache_payload, world)
    for number in range(samples):
        seed = hashlib.sha256(f'{batch_seed}|dynamic-cost|{number}'.encode()).digest()
        rng = random.Random(int.from_bytes(seed, 'big'))
        index = copy(base_index)
        index._planned_keys = set()
        index._planned_coordinates = set()
        counter = QueryCounter(index)
        for kind, pool in pools.items():
            remaining = list(pool)
            completed = 0
            while remaining and completed < targets[kind]['additional']:
                raw = remaining.pop(rng.randrange(len(remaining)))
                attempted += 1
                key = tuple(raw['identity'])
                try:
                    if key not in prepared:
                        prepared[key] = cost_inputs.prepare(raw)
                    project_queries(prepared[key], rng, counter)
                    completed += 1
                except CandidateExhausted as exc:
                    exhausted.append({'scenario': number + 1, 'task_type': kind,
                        'task_id': raw.get('task_id') or list(key),
                        'status': 'candidate_exhausted', 'reason': str(exc)})
                except (ValueError, KeyError, TypeError) as exc:
                    raise ValueError(f"{kind} / {raw.get('task_id') or key}: {exc}") from exc
            if completed < targets[kind]['additional']:
                shortfalls.append({'scenario': number + 1, 'task_type': kind,
                    'requested': targets[kind]['additional'], 'projected': completed,
                    'reason': 'source_pool_exhausted'})
        outcomes.append(counter.requests)
    def metric(value):
        return {'api_requests': value, 'cost_usd': round(value * UNIT_PRICE_USD, 4)}
    return {'expected': metric(mean(outcomes)), 'minimum': metric(min(outcomes)),
            'maximum': metric(max(outcomes)), 'sample_count': len(outcomes),
            'unit_price_usd': UNIT_PRICE_USD, 'estimate_kind': 'whole_batch_scenario_proxy',
            'candidate_exhausted_attempts': exhausted,
            'sampled_attempts': attempted,
            'source_pool_shortfalls': shortfalls,
            'target_coverage_complete': not shortfalls,
            'yield_guaranteed': False,
            'not_a_cost_cap': True,
            'proxy_assumptions': 'Uniform candidate/slot-subset scenarios, not measured Agent probabilities; excludes rejected constructions and provider retries.'}
