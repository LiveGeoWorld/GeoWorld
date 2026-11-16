"""Replay fixed Region C1 with actual event effects over the full saved pool."""
from copy import deepcopy
from datetime import datetime

from shared.opening_hours import intervals_on_date
from .region_c1_conditions import RegionSemantics
from .safety_c1_conditions import internal_requirements
from .service_opening import open_at


class EventSemantics(RegionSemantics):
    def __init__(self, source, fixed, events, when):
        super().__init__(source, fixed)
        self.events, self.when = events, when
    def scalar(self, place, obj, attr):
        if attr in {'opens_by','closes_at_or_after'}:
            from .service_opening import opening_windows
            from task_module.task_types.region_aware.generator import _region_opening_intervals
            at = datetime.fromisoformat(self.when.replace('Z','+00:00'))
            day_zero = at.replace(hour=0,minute=0,second=0,microsecond=0)
            windows = [(a*60,b*60) for a,b in _region_opening_intervals(place,(at.weekday()+1)%7)]
            windows = opening_windows(place['place_id'], windows, self.events, day_zero)
            if not windows:
                return None,None
            return ((min(a for a,b in windows) if attr=='opens_by' else max(b for a,b in windows))/60),None
        return super().scalar(place,obj,attr)


def replay(source, events, when):
    from shared.event_time import event_active_at
    from .constraint_effects import apply_constraint_event
    from .source_route_effects import project_source
    from .transition_builder import _replay_service_unavailability
    effective = project_source(source, events, when)
    active = [e for e in events if event_active_at(e,when)]
    gt = effective['gt']
    for e in active:
        if e['state_field'] == 'user.constraint_update':
            gt = apply_constraint_event(gt,e)
    effective['gt'] = gt
    requirement = gt['region_effective_requirement']
    expected = gt['dynamic_region_c1']['target_requirement']
    fixed = effective['_region_fixed_target']
    selection = fixed['target_selection']
    adapter = EventSemantics(effective, fixed, active, when)
    if '_effective_route_rows' in effective:
        from task_module.task_types.region_aware.generator import _stage3_route_index
        adapter.route_index = _stage3_route_index({'cache': effective['_effective_route_rows']})
    native = {'activity_intent': requirement['activity_intent'], 'public_place_constraints': requirement['ordinary_constraints']}
    internal = internal_requirements(native)
    proof = adapter.check(internal, selection['final_pool'], {}, selection['selected_p1_place_id'])
    unavailable = _replay_service_unavailability([e for e in active
        if e['state_field'] != 'user.constraint_update' and e.get('scope',{}).get('type') != 'route_operation'])
    at = datetime.fromisoformat(when.replace('Z', '+00:00'))
    minute = (at.hour * 3600 + at.minute * 60 + at.second + at.microsecond / 1_000_000) / 60
    places = {place['place_id']: place for place in selection['final_pool']}
    for row in proof['candidate_results']:
        place = places[row['place_id']]
        intervals = intervals_on_date(place, at.date())
        regular_open = intervals is not None and any(start <= minute < end for start, end in intervals)
        blocked = row['place_id'] in unavailable
        effective_open = open_at(place, active, when, regular_open) and not blocked
        check = {'key': 'available_after_events', 'satisfied': effective_open,
                 'actual': {'activity_time': when, 'frozen_opening_minutes': intervals,
                            'regular_open': regular_open, 'open_with_events': effective_open}}
        if not effective_open:
            check['reason'] = ('unavailable_due_to_event' if blocked else
                               'frozen_opening_hours_missing' if intervals is None else
                               'closed_at_activity_time')
        row['checks'].append(check)
        if not check['satisfied']:
            row['status']='excluded'
            row['failures'].append(check)
    accepted = [r['place_id'] for r in proof['candidate_results'] if r['status']=='feasible']
    proof.update(accepted_place_ids=accepted, valid=accepted == [selection['selected_p1_place_id']])
    return {'effective_region_requirement':deepcopy(requirement), 'requirement_matches_C1':requirement==expected,
            'effective_constraints':deepcopy(requirement['ordinary_constraints']),
            'unavailable_place_ids':unavailable, 'candidate_proof':proof, 'accepted_place_ids':accepted}
