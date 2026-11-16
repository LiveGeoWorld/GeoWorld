"""Recoverable single-writer publication of a Dynamic episode and its ledgers.

The task remains outside tasks/ until both ledger copies are durable. A journal
allows an interrupted commit to finish before a later construction starts.
Existing event identities and ledger filenames are unchanged.
"""
from pathlib import Path
import hashlib
import json
import os

from shared.io import read_json, write_json
from .world_ledger import LEDGER_SCHEMA


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def ledger_payload(ledger):
    validation = ledger.validate()
    if not validation['valid']:
        raise ValueError(f"Invalid city event ledger: {validation['errors']}")
    return dict(schema_version=LEDGER_SCHEMA, city_id=ledger.city_id,
                events=ledger.events, protections=ledger.protections, validation=validation)


def file_state(path):
    return read_json(path) if path.exists() else None


def manifest(folder):
    return {p.relative_to(folder).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(folder.rglob('*')) if p.is_file()}


def finish_commit(journal):
    record = read_json(journal)
    if record['status'] == 'committed':
        return
    batch = journal.parents[2]
    city_path = batch.parent / 'city_event_ledger.json'
    staged = batch / record['staged_folder']
    final = batch / 'tasks' / record['folder_name']
    # Only paths created inside this batch may be published.
    if not staged.resolve().is_relative_to((batch / 'candidates').resolve()):
        raise ValueError('dynamic_commit_staging_path_invalid')
    if final.parent.resolve() != (batch / 'tasks').resolve():
        raise ValueError('dynamic_commit_target_path_invalid')
    available = staged if staged.exists() else final
    if not available.exists() or manifest(available) != record['task_manifest']:
        raise ValueError('dynamic_commit_task_manifest_mismatch')
    current = digest(file_state(city_path))
    after = record['ledger']
    if current not in {record['previous_ledger_hash'], digest(after)}:
        raise ValueError('dynamic_commit_city_ledger_changed')
    write_json(city_path, after)
    write_json(batch / 'city_event_ledger.json', after)
    final.parent.mkdir(parents=True, exist_ok=True)
    if staged.exists():
        if final.exists():
            raise ValueError('dynamic_commit_task_already_exists')
        os.rename(staged, final)
    record['status'] = 'committed'
    write_json(journal, record)


def commit_episode(batch, staged_folder, ledger):
    batch, staged_folder = Path(batch), Path(staged_folder)
    journal = batch / 'generation_log' / 'episode_commits' / (staged_folder.name + '.json')
    if journal.exists():
        raise ValueError('dynamic_commit_journal_already_exists')
    write_json(journal, dict(status='prepared', folder_name=staged_folder.name,
        staged_folder=staged_folder.relative_to(batch).as_posix(),
        previous_ledger_hash=digest(file_state(ledger.path)),
        ledger=ledger_payload(ledger), task_manifest=manifest(staged_folder)))
    finish_commit(journal)


def recover_city_commits(city_root):
    recovered = []
    for journal in sorted(Path(city_root).glob('*/generation_log/episode_commits/*.json')):
        if read_json(journal).get('status') != 'committed':
            finish_commit(journal)
            recovered.append(str(journal))
    return recovered
