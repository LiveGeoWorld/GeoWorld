"""Portable static-pair identity within one Dynamic output batch."""
from pathlib import Path, PurePosixPath
from shared.io import read_json


def identity(world, city, version, kind, batch, task_id):
    return [str(world), str(city), str(version).removeprefix('v'), str(kind), str(batch), str(task_id)]


def derived_sources(output_batch, world, city):
    used = set()
    if output_batch is None:
        return used
    for folder in (Path(output_batch)/'tasks').glob('*'):
        if not (folder/'task.json').is_file():
            continue
        report = read_json(folder/'task_validation.json') if (folder/'task_validation.json').is_file() else {}
        if report.get('state') != 'formal' or report.get('valid') is not True:
            continue
        sandbox = read_json(folder/'task_sandbox.json')
        source = sandbox.get('source_task') or (sandbox.get('counterfactual_proof') or {}).get('source') or {}
        key = source.get('identity')
        if not key:
            parts = PurePosixPath(str(source.get('task_folder') or '').replace('\\', '/')).parts
            if len(parts) < 3 or parts[-2] != 'tasks':
                raise ValueError(f'Dynamic source identity incomplete: {folder}')
            provenance = read_json(folder/'task_provenance.json') if (folder/'task_provenance.json').is_file() else {}
            version = (provenance.get('generation_context') or {}).get('city_version')
            if not version:
                raise ValueError(f'Dynamic source city version missing: {folder}')
            key = identity(world, city, version, source.get('task_type'), parts[-3], source.get('task_id'))
        if len(key) != 6 or not all(key) or key[:2] != [world, city]:
            raise ValueError(f'Dynamic source identity invalid: {folder}')
        used.add(tuple(key))
    return used
