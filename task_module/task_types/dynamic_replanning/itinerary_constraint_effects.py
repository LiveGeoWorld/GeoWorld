"""Slot-owned user requirements; never mutate the frozen POI or DAG schedule."""

from copy import deepcopy
from datetime import datetime

from shared.event_time import event_active_at
from .constraint_effects import apply_constraint_event


def slot_requirement(source, node, events, use_time):
    gt = source['gt']
    requirements = (gt.get('scenario') or {}).get('public_requirements') or []
    matches = [(i, r) for i, r in enumerate(requirements)
               if r.get('requirement_id') == node.get('requirement_id')]
    if not matches:
        return None, []
    if len(matches) != 1:
        raise ValueError('itinerary_requirement_identity_ambiguous')
    index, requirement = matches[0]
    current = deepcopy(gt)
    contributors = []
    prefix = f'scenario.public_requirements.{index}.'
    for event in events:
        if event.get('state_field') != 'user.constraint_update':
            continue
        # Validate every supplied ref, even when it belongs to another slot.
        updated = apply_constraint_event(current, event)
        refs = [u['constraint_ref'] for u in event['state_patch']['constraint_updates']]
        if not any(ref == prefix[:-1] or ref.startswith(prefix) for ref in refs):
            continue
        occurred = datetime.fromisoformat(event['activation_time'].replace('Z', '+00:00'))
        if occurred >= use_time:
            raise ValueError('itinerary_requirement_update_after_slot')
        if not event_active_at(event, use_time):
            continue
        before = current['scenario']['public_requirements'][index]
        after = updated['scenario']['public_requirements'][index]
        if before != after:
            contributors.append(event)
        current = updated
    return current['scenario']['public_requirements'][index], contributors


def matches_requirement(place, requirement, weekday, *, source, timeline, node_index, events, use_time):
    from task_module.task_types.itinerary.requirement_builder import _matches
    if requirement.get('primary_service_type'):
        if place.get('primary_service_type') != requirement['primary_service_type']:
            return False
    elif requirement.get('service_types'):
        if not set(requirement['service_types']) <= set(place.get('service_types') or []):
            return False
    # Route requirements need their original anchor binding, not POI fields.
    constraints = [c for c in requirement.get('constraints') or [] if c.get('enabled', True)]
    for c in constraints:
        if c.get('type') != 'route_duration_range':
            continue
        reverse = c.get('relation') == 'gt_to_end_anchor'
        if c.get('relation') not in {'gt_to_end_anchor', 'start_anchor_to_gt'}:
            raise ValueError('itinerary_requirement_route_relation_unknown')
        indices = range(node_index + 1, len(timeline)) if reverse else range(node_index - 1, -1, -1)
        transit = next((timeline[i] for i in indices if timeline[i].get('block_kind') == 'transit'), None)
        if transit is None:
            raise ValueError('itinerary_requirement_route_anchor_missing')
        origin = place['place_id'] if reverse else transit.get('from_place_id')
        dest = transit.get('to_place_id') if reverse else place['place_id']
        from .source_route_effects import effective_rows
        rows, _ = effective_rows(source, events, use_time)
        matches = [r['route'] for r in rows if r.get('origin_place_id') == origin
                   and r.get('dest_place_id') == dest and r.get('mode') == c.get('mode')]
        if not matches:
            raise ValueError('itinerary_requirement_route_fact_missing')
        if not any(r.get('available') is not False and isinstance(r.get('duration_s'), (int, float))
                   and c['minimum'] * 60 <= r['duration_s'] <= c['maximum'] * 60 for r in matches):
            return False
    return _matches(place, [c for c in constraints if c.get('type') != 'route_duration_range'], weekday)
