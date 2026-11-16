"""Recompute Dynamic's fixed-destination DAG, never the static source DAG.

Clock allocations are a reference witness, not user predicates. Fixed nodes,
day boundaries and the executed prefix stay fixed. Routes use factual seconds;
the remaining ordered activities fill the feasible intervals within those anchors.
"""

from copy import deepcopy
from datetime import datetime, timedelta
from itertools import product
import math

from task_module.task_types.itinerary.clock_precision import clock_seconds, format_minutes
from .itinerary_connections import explicit_modes
from .itinerary_constraint_effects import slot_requirement
from .source_route_effects import effective_rows


class ScheduleConstructionError(ValueError):
    def __init__(self, code, **details):
        super().__init__(code)
        self.issues = [{'level': 'chain', 'code': code, 'stage': 'itinerary_schedule',
                        'actual': details, 'not_run': ['final_GT', 'history_commit']}]


def _clock(value, day):
    if str(value).startswith('day'):
        prefix, value = value.split(' ', 1)
        return (int(prefix[3:]) - day) * 86400 + clock_seconds(value)
    return clock_seconds(value)


def _format(seconds):
    return format_minutes(seconds / 60)


def _propagate(lower, upper, durations):
    """Bounds consistency for one continuous ordered interval (integer seconds)."""
    while True:
        before = (tuple(lower), tuple(upper))
        for i, exact in enumerate(durations):
            minimum = exact if exact is not None else 1  # existing positive-use contract
            lower[i + 1] = max(lower[i + 1], lower[i] + minimum)
            upper[i] = min(upper[i], upper[i + 1] - minimum)
            if exact is not None:
                lower[i] = max(lower[i], lower[i + 1] - exact)
                upper[i + 1] = min(upper[i + 1], upper[i] + exact)
        if any(a > b for a, b in zip(lower, upper)):
            return False
        if before == (tuple(lower), tuple(upper)):
            return True


def _fit(nodes, start, end, durations, openings, day):
    """Find a continuous witness, retaining reference boundaries where feasible."""
    for windows in product(*openings):
        lower, upper = [start] * (len(nodes) + 1), [end] * (len(nodes) + 1)
        lower[0] = upper[0] = start
        lower[-1] = upper[-1] = end
        for i, (opened, closed) in enumerate(windows):
            lower[i] = max(lower[i], opened)
            upper[i + 1] = min(upper[i + 1], closed)
        if not _propagate(lower, upper, durations):
            continue
        for boundary in range(1, len(nodes)):
            reference = _clock(nodes[boundary - 1]['end'], day)
            chosen = max(lower[boundary], min(upper[boundary], reference))
            lower[boundary] = upper[boundary] = chosen
            if not _propagate(lower, upper, durations):
                break
        else:
            return lower
    raise ScheduleConstructionError('itinerary_schedule_no_witness_in_fixed_interval',
        nodes=[n['node_id'] for n in nodes], start_seconds=start, end_seconds=end,
        route_durations=durations, opening_windows=openings)


def _places(gt):
    # Same service-enriched projections as native C and opening checks.
    result = {p['place_id']: p for p in gt.get('itinerary_constraint_candidates') or []}
    for pool in (gt.get('itinerary_dynamic_candidate_pools') or {}).values():
        result.update({p['place_id']: p for p in pool.get('candidate_pool') or []})
    for menu in gt.get('menus') or []:
        for key in ('required_slots', 'optional_slots'):
            for slot in menu.get(key) or []:
                for p in slot.get('candidates') or []:
                    result.setdefault(p['place_id'], p)
    return result


def recalculate_itinerary(source, original, selected, events):
    """Return a new scenario and audit; use the same temporal replay as GT checks."""
    if not (source.get('gt') or {}).get('itinerary_dynamic_candidate_pools'):
        return deepcopy(selected), []  # legacy solver-only fixtures have no route facts
    result = deepcopy(selected)
    reference = deepcopy(selected)
    gt = source['gt']
    midnight = datetime.fromisoformat(source['time_context']['instruction_time'].replace('Z', '+00:00')).replace(
        hour=0, minute=0, second=0, microsecond=0)
    occurrences = [datetime.fromisoformat(e['activation_time'].replace('Z', '+00:00')) for e in events]
    cutoff = min(occurrences) if occurrences else midnight
    places = _places(gt)
    original_days = {d['day']: d for d in (original.get('construction_dag') or {}).get('days') or []}
    audits, seen = [], set()
    # Re-evaluate temporal effects at the computed use times. A repeated state
    # is a construction diagnostic, never proof that a static task is invalid.
    while True:
        signature = tuple((d['day'], n['node_id'], n['start'], n['end'], n.get('mode'))
            for d in result['construction_dag']['days'] for n in d['timeline'])
        if signature in seen:
            raise ScheduleConstructionError('itinerary_schedule_effect_time_cycle', states=len(seen))
        seen.add(signature)
        updated = deepcopy(reference)
        effective_requirements = deepcopy((original or {}).get('public_requirements') or [])
        by_requirement = {r.get('requirement_id'): i for i, r in enumerate(effective_requirements)}
        pass_audit = []
        for day, previous in zip(updated['construction_dag']['days'], result['construction_dag']['days']):
            number, nodes = day['day'], day['timeline']
            old = original_days[number]['timeline']
            day_zero = midnight + timedelta(days=number - 1)
            durations, openings, locked = [], [], []
            effective_scenario = deepcopy(original)
            reqs = deepcopy(effective_requirements)
            for node in previous['timeline']:
                if node.get('block_kind') == 'poi_activity' and node.get('requirement_id') in by_requirement:
                    req, _ = slot_requirement(source, node, events, day_zero + timedelta(seconds=_clock(node['start'], number)))
                    reqs[by_requirement[node['requirement_id']]] = req
            effective_scenario['public_requirements'] = reqs
            effective_requirements = reqs
            for i, node in enumerate(nodes):
                past = day_zero + timedelta(seconds=_clock(old[i]['start'], number)) <= cutoff
                fixed = node.get('block_kind') == 'fixed_event' or node.get('event_type') == 'overnight_personal_activity'
                locked.append(past or fixed)
                if fixed and node != old[i]:
                    raise ScheduleConstructionError('itinerary_schedule_fixed_node_changed', node_id=node['node_id'])
                if past and any(node.get(k) != old[i].get(k) for k in ('place_id', 'from_place_id', 'to_place_id')):
                    raise ScheduleConstructionError('itinerary_schedule_cannot_rewrite_executed_node', node_id=node['node_id'])
                duration = None
                if node.get('block_kind') == 'transit' and not locked[-1]:
                    at = day_zero + timedelta(seconds=_clock(previous['timeline'][i]['start'], number))
                    rows, _ = effective_rows(source, events, at)
                    required = explicit_modes(effective_scenario, day, i)
                    matches = [r for r in rows if r.get('origin_place_id') == node.get('from_place_id')
                        and r.get('dest_place_id') == node.get('to_place_id')
                        and (not required or r.get('mode') in required)
                        and r.get('route', {}).get('available') is not False
                        and type(r.get('route', {}).get('duration_s')) in (int, float)
                        and math.isfinite(r['route']['duration_s']) and r['route']['duration_s'] > 0]
                    if len(required) > 1 or not matches:
                        raise ScheduleConstructionError('itinerary_schedule_route_unavailable',
                            node_id=node['node_id'], required_modes=sorted(required), use_time=at.isoformat())
                    preferred = [r for r in matches if r.get('mode') == node.get('mode')]
                    chosen = min(preferred or matches, key=lambda r: (r['route']['duration_s'], str(r.get('route_id'))))
                    duration = math.ceil(chosen['route']['duration_s'])
                    node['mode'] = chosen['mode']
                    pass_audit.append({'day': number, 'node_id': node['node_id'], 'route_id': chosen.get('route_id'),
                        'duration_seconds': chosen['route']['duration_s'], 'mode': chosen['mode'], 'use_time': at.isoformat()})
                durations.append(duration)
                windows = [(0, 86400)]
                if node.get('block_kind') == 'poi_activity' and not locked[-1]:
                    place = places.get(node.get('place_id'), {})
                    weekly = place.get('weekly_opening_intervals')
                    values = weekly.get(str(day['weekday_index']), []) if weekly else place.get('opening_intervals')
                    if values:
                        windows = [(int(a * 60), int(b * 60)) for a, b in values]
                    elif weekly:
                        windows = []
                    from .service_opening import opening_windows
                    windows = opening_windows(node.get('place_id'), windows, events, day_zero)
                    if not windows:
                        raise ScheduleConstructionError('itinerary_schedule_place_closed_on_day',
                            node_id=node['node_id'], place_id=node.get('place_id'),
                            weekday_index=day['weekday_index'], frozen_opening_intervals=values or [],
                            reference_use_start=(day_zero + timedelta(seconds=_clock(node['start'], number))).isoformat(),
                            reference_use_end=(day_zero + timedelta(seconds=_clock(node['end'], number))).isoformat(),
                            correction='Current chain supplies no effective opening. LocalServiceApp may announce temporary opening covering actual use; return a revised complete chain.')
                openings.append(windows)
            cursor = 0
            while cursor < len(nodes):
                if locked[cursor]:
                    nodes[cursor] = deepcopy(old[cursor])
                    cursor += 1
                    continue
                end_index = cursor
                while end_index < len(nodes) and not locked[end_index]:
                    end_index += 1
                start = _clock(nodes[cursor - 1]['end'], number) if cursor else _clock(old[0]['start'], number)
                end = _clock(old[end_index]['start'], number) if end_index < len(nodes) else _clock(old[-1]['end'], number)
                values = _fit(nodes[cursor:end_index], start, end, durations[cursor:end_index], openings[cursor:end_index], number)
                for j in range(cursor, end_index):
                    nodes[j]['start'], nodes[j]['end'] = _format(values[j - cursor]), _format(values[j - cursor + 1])
                cursor = end_index
        updated['public_requirements'] = effective_requirements
        final_signature = tuple((d['day'], n['node_id'], n['start'], n['end'], n.get('mode'))
            for d in updated['construction_dag']['days'] for n in d['timeline'])
        result = updated
        audits = pass_audit
        if final_signature == signature:
            break
    for day, old in zip(result['construction_dag']['days'], reference['construction_dag']['days']):
        for node, before in zip(day['timeline'], old['timeline']):
            inherited = next((n for n in original_days[day['day']]['timeline'] if n['node_id'] == node['node_id']), {})
            if node.get('block_kind') == 'poi_activity' and node.get('place_id') != inherited.get('place_id'):
                # A display label computed for the old POI is not an effective
                # activity requirement. Do not leave "Explore old aquarium"
                # on a newly selected park in the verified private witness.
                node['activity_name'] = 'Visit ' + str(node.get('place_name') or node['place_id'])
            if any(node.get(k) != before.get(k) for k in ('start', 'end', 'mode')):
                if 'local_completion' in node:
                    node.pop('local_completion')  # P0 calculation remains in the source/audit.
                audits.append({'day': day['day'], 'node_id': node['node_id'],
                    'before': {k: before.get(k) for k in ('start', 'end', 'mode')},
                    'after': {k: node.get(k) for k in ('start', 'end', 'mode')}})
    return result, audits


def rebind_protection(declaration, *, preview_uses, final_uses, world_binding, owner_task_id):
    """Keep Agent-owned spatial extent; bind script-owned clocks/routes after replay."""
    from .protection_declaration import compile_declaration
    compile_declaration(declaration, verified_uses=preview_uses,
                        world_binding=world_binding, owner_task_id=owner_task_id)
    preview = {row['use_ref']: row for row in preview_uses}
    final = {row['use_ref']: row for row in final_uses}
    if set(preview) != set(final):
        raise ValueError('itinerary_protection_use_identity_changed')
    result = deepcopy(declaration)
    for row in result['uses']:
        before, after = preview[row['use_ref']], final[row['use_ref']]
        if before['dependency_kind'] != after['dependency_kind']:
            raise ValueError('itinerary_protection_use_kind_changed')
        row['active_window'] = deepcopy(after['active_window'])
        if after['dependency_kind'] == 'route':
            row['route_ref'] = after['source_ref']
        elif before['source_ref'] != after['source_ref']:
            raise ValueError('itinerary_protection_place_identity_changed')
    return result
