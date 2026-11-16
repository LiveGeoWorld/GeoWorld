"""Bind selected Dynamic POIs to routes, without treating P0 modes as C.

Only Dynamic copies are modified. This pass preserves clock allocations; a
duration that needs a schedule repair is reported, not silently rounded away.
"""

from copy import deepcopy

from task_module.task_types.itinerary.clock_precision import clock_seconds


def explicit_modes(scenario, day, index):
    """Read selected public C, never the computed activity-group route context."""
    timeline = day.get('timeline') or []
    requirements = {r.get('requirement_id'): r for r in scenario.get('public_requirements') or []}
    modes = set()
    for indices, relation in ((range(index + 1, len(timeline)), 'start_anchor_to_gt'),
                              (range(index - 1, -1, -1), 'gt_to_end_anchor')):
        owner = next((timeline[i] for i in indices if timeline[i].get('block_kind') != 'transit'), None)
        if not owner or owner.get('block_kind') != 'poi_activity':
            continue
        for c in (requirements.get(owner.get('requirement_id')) or {}).get('constraints') or []:
            if c.get('enabled', True) and c.get('type') == 'route_duration_range' and c.get('relation') == relation and c.get('mode'):
                modes.add(str(c['mode']).upper())
    return modes


def required_mode_pairs(scenario):
    result = {}
    for day in (scenario.get('construction_dag') or {}).get('days') or []:
        for index, node in enumerate(day.get('timeline') or []):
            if node.get('block_kind') == 'transit':
                modes = explicit_modes(scenario, day, index)
                if modes:
                    result.setdefault((node['from_place_id'], node['to_place_id']), set()).update(modes)
    return result


def align_selected_connections(original, target, rows, *, enforce_effective_c=False):
    """Rebind changed endpoint pairs, using the static fastest-route convention.

Before events this is only a factual preview: even explicit C0 may subsequently
be changed by an event. Final binding must use effective C, not this preview.
Unchanged transits, all clocks, fixed events and POI identities stay untouched.
"""
    result = deepcopy(target)
    original_nodes = {(d['day'], n['node_id']): n
                      for d in (original.get('construction_dag') or {}).get('days') or []
                      for n in d.get('timeline') or []}
    audit = []
    for day in (result.get('construction_dag') or {}).get('days') or []:
        for index, node in enumerate(day.get('timeline') or []):
            if node.get('block_kind') != 'transit':
                continue
            before = original_nodes.get((day['day'], node['node_id']), {})
            if all(before.get(k) == node.get(k) for k in ('from_place_id', 'to_place_id')):
                continue
            required = explicit_modes(result, day, index)
            candidates = [r for r in rows if r.get('origin_place_id') == node.get('from_place_id')
                          and r.get('dest_place_id') == node.get('to_place_id')
                          and (not enforce_effective_c or not required or str(r.get('mode')).upper() in required)
                          and r.get('route', {}).get('available') is not False
                          and isinstance(r.get('route', {}).get('duration_s'), (int, float))
                          and r['route']['duration_s'] > 0]
            row = {'day': day['day'], 'node_id': node['node_id'], 'original_mode': before.get('mode'),
                   'explicit_modes': sorted(required)}
            if (enforce_effective_c and len(required) > 1) or not candidates:
                audit.append({**row, 'status': 'unresolved', 'reason': 'explicit_mode_conflict' if len(required) > 1 else 'route_fact_unavailable'})
                continue
            capacity = clock_seconds(node['end']) - clock_seconds(node['start'])
            fitting = [r for r in candidates if r['route']['duration_s'] <= capacity]
            choices = fitting or candidates
            preferred = [r for r in choices if r.get('mode') == before.get('mode')]
            chosen = min(preferred or choices, key=lambda r: (r['route']['duration_s'], str(r.get('mode')), str(r.get('route_id'))))
            node['mode'] = chosen['mode']
            audit.append({**row, 'mode': node['mode'], 'route_id': chosen.get('route_id'),
                          'duration_seconds': chosen['route']['duration_s'], 'reserved_seconds': capacity,
                          'status': 'bound' if fitting else 'schedule_adjustment_required'})
    return result, audit
