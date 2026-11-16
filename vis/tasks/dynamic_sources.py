"""Read-only Dynamic source inventory using the actual source admission rules."""
from task_module.task_types.dynamic_replanning.source_loader import SourceLoader, SOURCE_TYPES
from pathlib import Path, PurePosixPath
from collections import Counter
import hashlib
import json
import math
import secrets
import time
from shared.io import read_json
from task_module._shared.benchmark_layout import latest_batch

UI_ADMISSION_MODES = ('all_validated_static', 'audit_approved_only')
CONFIRMATIONS = {}
_INVENTORIES = {}


def confirm_configuration(inventory, targets):
    if not inventory['city']:
        raise ValueError('请先选择城市。')
    if not isinstance(targets, dict) or set(targets) != set(SOURCE_TYPES):
        raise ValueError('请分别配置五类静态来源的派生目标。')
    plan = {}
    for row in inventory['rows']:
        kind = row['task_type']
        spec = targets[kind]
        mode, value = spec.get('mode'), spec.get('value')
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            raise ValueError('请输入有效数量或比例。')
        if mode == 'ratio' and 0 <= value <= 100:
            target = math.floor(row['static_total'] * value / 100)
        elif mode == 'count' and value == int(value) and value >= 0:
            target = int(value)
        else:
            raise ValueError('数量须为非负整数，比例须在 0–100% 之间。')
        additional = max(0, target - row['current'])
        if target > row['static_total'] or additional > row['available']:
            raise ValueError(f'{kind} 的新增目标超过当前可选且未派生的静态题数。')
        plan[kind] = dict(mode=mode, value=value, target=target, additional=additional, batch=row['batch'])
    count = sum(r['additional'] for r in plan.values())
    if count < 1:
        raise ValueError('当前目标无需新增任务，请提高至少一类的派生目标。')
    now = time.monotonic()
    for key in list(CONFIRMATIONS):
        if now - CONFIRMATIONS[key]['created'] > 86400:
            del CONFIRMATIONS[key]
    result = dict(token=secrets.token_urlsafe(24), fingerprint=inventory['fingerprint'],
                  city=inventory['city'], world_id=inventory['world_id'], admission=inventory['admission'],
                  targets=plan, count=count, created=now,
                  output_mode=inventory.get('output_mode', 'new'),
                  output_batch=next(iter(inventory.get('output_batches') or ['']), ''))
    CONFIRMATIONS[result['token']] = result
    return result


def validate_confirmation(inventory, token, count):
    config = CONFIRMATIONS.get(str(token))
    if not config or time.monotonic() - config['created'] > 86400:
        raise ValueError('请先在右侧确认派生配置。')
    if config['fingerprint'] != inventory['fingerprint'] or config['count'] != count:
        raise ValueError('来源或生成数量已变化，请重新确认派生配置。')
    return config


def task_overview(root, manifest, cities):
    """Count existing visible Dynamic artifacts, never eligible static inputs."""
    counts = Counter()
    city_counts = Counter()
    groups = Counter()
    folders = {kind: [] for kind in [*SOURCE_TYPES, 'unknown']}
    for task in manifest.get('tasks', []):
        if task.get('task_type') != 'dynamic_replanning':
            continue
        folder = str(task.get('folder_ref') or '')
        try:
            sandbox = read_json(Path(root)/folder/'task_sandbox.json')
        except (OSError, ValueError):
            sandbox = {}
        source = sandbox.get('source_task') or (sandbox.get('counterfactual_proof') or {}).get('source') or {}
        kind = source.get('task_type') or (task.get('summary') or {}).get('base_task_type')
        kind = kind if kind in SOURCE_TYPES else 'unknown'
        # Parse recorded paths from either host OS; do not open source artifacts.
        parts = PurePosixPath(str(source.get('task_folder') or '').replace('\\', '/')).parts
        batch = parts[-3] if len(parts) >= 3 and parts[-2] == 'tasks' else ''
        city = task.get('city_id') or ''
        counts[kind] += 1
        city_counts[city] += 1
        groups[city, kind, batch] += 1
        folders[kind].append(folder)
    rows = [dict(city_id=c, task_type=k, source_batch=b, count=n) for (c,k,b),n in sorted(groups.items())]
    known = {c['city_id']: c for c in cities}
    for city in city_counts:
        known.setdefault(city, {'city_id':city, 'city_name':city})
    return dict(total=sum(counts.values()), counts=dict(counts), folders=folders, rows=rows,
                cities=[dict(city_id=c, name=v.get('city_name') or c, count=city_counts[c]) for c,v in known.items()],
                populated_cities=sum(n > 0 for n in city_counts.values()))


def source_inventory(root, world_id, cities, city='', admission='all_validated_static',
                     output_mode='new', output_batch='', *, loader_sink=None):
    if admission not in UI_ADMISSION_MODES:
        raise ValueError('Unsupported static source selection')
    if output_mode not in {'new', 'append'}:
        raise ValueError('Invalid output batch mode')
    if output_batch and (output_batch in {'.', '..'} or '/' in output_batch or '\\' in output_batch):
        raise ValueError('Invalid output batch')
    selected = [item for item in cities if not city or item['city_id'] == city]
    if city and not selected:
        raise ValueError('Selected city does not belong to the current world')
    from .dynamic_fingerprints import source_stamps, fingerprint
    from copy import deepcopy
    key = (str(Path(root).resolve()), world_id, city, admission, output_mode, output_batch,
           json.dumps(selected, sort_keys=True))
    stamps = source_stamps(root, world_id, selected, SOURCE_TYPES, output_mode)
    cached = _INVENTORIES.get(key)
    if cached and cached[0] == stamps:
        if loader_sink is not None:
            loader_sink.update(cached[2])
        return deepcopy(cached[1])
    loaders = {}
    rows = []
    bindings = []
    derived = []
    resolved_batches = []
    for item in selected:
        batch_dir = None
        if output_mode == 'append':
            batch_dir = (Path(root)/'dynamic_replanning'/world_id/item['city_id']/output_batch
                         if output_batch and output_batch != 'latest' else
                         latest_batch(root, 'dynamic_replanning', world_id, item['city_id']))
            if batch_dir is None or not batch_dir.is_dir():
                raise ValueError('当前没有可沿用的动态批次，请选择新建批次。')
        resolved_batches.append(batch_dir.name if batch_dir else '')
        loader = SourceLoader(item['city_id'], admission, True, benchmark_root=root,
                              world_id=world_id, city_version=int(item.get('active_version') or 0),
                              inventory_only=True, output_batch=batch_dir)
        rows.extend(dict(row, city_id=item['city_id']) for row in loader.inventory_rows())
        loaders[item['city_id']] = loader
        if loader_sink is not None:
            loader_sink[item['city_id']] = loader
        derived.extend(sorted(loader.derived))
        for tasks in loader._cache.values():
            for task in tasks:
                if loader._eligible(task):
                    folder = Path(task['folder'])
                    hashes = {name: fingerprint(folder/name)
                              for name in ('task.json','task_sandbox.json','route_sandbox.json',
                                           'static_app_state.json','world_slice.json','task_provenance.json','task_validation.json')
                              if (folder/name).is_file()}
                    bindings.append((str(folder), hashes, task['audit_status']))
    counts = {kind: sum(r['eligible'] for r in rows if r['task_type'] == kind) for kind in SOURCE_TYPES}
    result = dict(world_id=world_id, city=city, admission=admission, rows=rows,
                  output_mode=output_mode, output_batches=resolved_batches,
                  counts=counts, total=sum(counts.values()))
    result['fingerprint'] = hashlib.sha256(json.dumps([result, sorted(bindings), selected, derived],
        sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    if stamps != source_stamps(root, world_id, selected, SOURCE_TYPES, output_mode):
        raise ValueError('静态来源在读取期间变化，请重新确认')
    if len(_INVENTORIES) >= 4:
        _INVENTORIES.clear()
    _INVENTORIES[key] = (stamps, deepcopy(result), loaders)
    return result
