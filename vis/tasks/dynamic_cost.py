"""Input-bound Dynamic cost preview credentials; no generation side effects."""
import hashlib
import json
import random
import secrets
import time
from threading import RLock
from pathlib import Path

from shared.io import read_json
from task_module._shared.batch_state import next_task_index
from task_module.task_types.dynamic_replanning.source_loader import SourceLoader
from task_module.task_types.dynamic_replanning.cost_planner import build_dynamic_cost_preview
from task_module.task_types.dynamic_replanning.cost_inputs import CostInputs
from world_module.registry import PIPELINE_ROOT, resolve_world_route_cache

PREFLIGHTS = {}
_preview_lock = RLock()


def resources(handler, config, *, load_inputs=True):
    from vis.tasks.generation_http import _multi_entity_effective_route_payload
    world_id, city = config['world_id'], config['city']
    entry = next((c for c in handler._current_world_cities() if c['city_id'] == city), None)
    if not entry or world_id != handler._current_browsing_world_id():
        raise ValueError('城市或 World 已变化，请重新确认配置')
    version = int(entry['active_version'])
    path = resolve_world_route_cache(world_id, city, version)
    if not path:
        raise ValueError('缺少绑定城市版本的共享路线缓存')
    artifacts = handler._active_city_artifacts(world_id, city, version)
    registry_path = PIPELINE_ROOT / 'outputs' / 'worlds' / world_id / 'cities' / f'{city}.json'
    registry = read_json(registry_path) if registry_path.is_file() else {}
    files = [path, path.with_name('route_cache.pending.jsonl'), path.parent / 'route_poi_pool.json', registry_path]
    for name in ('service_detail_cache', 'map_world', 'characters'):
        asset = handler._registered_artifact_path(artifacts, name)
        if asset:
            files.append(asset)
        relative = ((registry.get('artifacts') or {}).get(name) or {}).get('path')
        if relative:
            files.append(PIPELINE_ROOT / relative)
    if config['targets'].get('region_aware', {}).get('additional'):
        root = PIPELINE_ROOT / 'outputs' / 'worlds' / world_id / 'artifacts' / 'cultural' / city / 'region_source_pipeline_formal'
        files += [root / 'regional_rules.json', root / 'regional_rule_stage2_assessments.json']
    batch = None
    if config['output_mode'] == 'append':
        batch = Path(handler.benchmarks_root) / 'dynamic_replanning' / world_id / city / config['output_batch']
        files += [batch / 'batch_metadata.json', batch / 'seed_attempts.json', batch / 'dynamic_generation_diagnostics.json']
    position = next_task_index(batch) if batch else 1
    from .dynamic_fingerprints import fingerprint
    state = {'version': version,
             'artifacts': artifacts, 'next_task_index': position,
             'files': {str(f): fingerprint(f) for f in files}}
    digest = hashlib.sha256(json.dumps(state, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    return dict(version=version, path=path,
                route=_multi_entity_effective_route_payload(path) if load_inputs else None,
                world=handler._route_city_world(world_id, city) if load_inputs else None,
                characters=handler._route_city_characters(world_id, city) if load_inputs else None,
                batch=batch, position=position, digest=digest)


def preview(handler, config, *, loader=None):
    with _preview_lock:
        return _preview(handler, config, loader=loader)


def _preview(handler, config, *, loader=None):
    from vis.tasks.generation_http import _route_cost_actual
    started = time.monotonic()
    state = resources(handler, config, load_inputs=False)
    for row in list(PREFLIGHTS.values()):
        if (row['configuration_token'] == config['token']
                and row['fingerprint'] == config['fingerprint']
                and row['resource_state_hash'] == state['digest']
                and started - row['created'] <= 86400):
            return {**row, 'route_cost_actual': _route_cost_actual(state['path'].parent / 'route_cost_events.jsonl')}
    state = resources(handler, config)
    seed, position = handler._cost_preview_batch_context('dynamic_replanning', config['city'],
        config['world_id'], config['output_mode'], config['output_batch'])
    loader = loader or SourceLoader(config['city'], config['admission'], True, rng=random.Random(seed),
        benchmark_root=handler.benchmarks_root, world_id=config['world_id'], city_version=state['version'],
        private_world=state['world'], private_characters=state['characters'], output_batch=state['batch'])
    region_assets = None
    if config['targets'].get('region_aware', {}).get('additional'):
        root = PIPELINE_ROOT / 'outputs' / 'worlds' / config['world_id'] / 'artifacts' / 'cultural' / config['city'] / 'region_source_pipeline_formal'
        artifacts = handler._active_city_artifacts(config['world_id'], config['city'], state['version'])
        service_path = handler._registered_artifact_path(artifacts, 'service_detail_cache')
        if not service_path or not service_path.is_file():
            raise ValueError('缺少绑定城市版本的 Region 服务详情缓存')
        region_assets = dict(rules_asset=read_json(root / 'regional_rules.json'),
            stage2_asset=read_json(root / 'regional_rule_stage2_assessments.json'),
            service_detail_cache=read_json(service_path))
    pool_path = state['path'].parent / 'route_poi_pool.json'
    inputs = CostInputs(state['world'], state['characters'], state['route'],
        read_json(pool_path) if pool_path.is_file() else {}, region_assets=region_assets)
    result = build_dynamic_cost_preview(loader=loader, targets=config['targets'], world=state['world'],
                                        cache_payload=state['route'], batch_seed=seed, cost_inputs=inputs)
    for token in list(PREFLIGHTS):
        if started - PREFLIGHTS[token]['created'] > 86400:
            PREFLIGHTS.pop(token, None)
    token = secrets.token_urlsafe(24)
    record = dict(preflight_id=token, configuration_token=config['token'], fingerprint=config['fingerprint'],
                  resource_state_hash=state['digest'], batch_seed=seed, next_task_index=position,
                  created=started, confirmed=False, cost_preview=result,
                  elapsed_seconds=round(time.monotonic()-started, 3))
    PREFLIGHTS[token] = record
    return {**record, 'route_cost_actual': _route_cost_actual(state['path'].parent / 'route_cost_events.jsonl')}


def validate(handler, config, token, *, confirm=False, inspect_only=False):
    row = PREFLIGHTS.get(str(token))
    if (not row or time.monotonic()-row['created'] > 86400
            or row['configuration_token'] != config['token'] or row['fingerprint'] != config['fingerprint']):
        raise ValueError('请重新预估并确认 Google API 成本')
    if resources(handler, config, load_inputs=False)['digest'] != row['resource_state_hash']:
        raise ValueError('路线、来源依赖或批次进度已变化，请重新预估成本')
    if confirm:
        row['confirmed'] = True
    if not row['confirmed'] and not inspect_only:
        raise ValueError('请先确认 Google API 成本')
    return row
