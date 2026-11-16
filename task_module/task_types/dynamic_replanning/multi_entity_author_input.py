"""Multi-Entity author instructions and facts; no C1 or event solving here."""
from copy import deepcopy

from .prompt_inputs import clean


MULTI_ENTITY_AUTHOR_GUIDANCE = """
Task and input interpretation
The request involves several people completing an activity together. You receive
their original requirements and reference place, complete updated requirements,
the designated final place, and fixed competing places that also satisfy the
updated requirements before your events occur.
- original_request: the original user request.
- target_constraint_changes: initial_requirement is the original selected
  requirements; target_requirement is the complete updated requirements.
  requirement_diff records their script-computed differences. constraint_ref
  identifies the corresponding structured update field.
- p0: the reference place under the original request.
- fixed_p1: the designated final place, linked by place_id to place facts.
- fixed_target_group.distractor_place_ids: the fixed competing places.
- initial_constraints_and_facts: people, the complete filtered candidate pool,
  the original place and the reference arrangement. These are evidence for
  understanding the scene; actual requirements are in the supplied snapshots.
- frozen_route_records, initial_app_state, time_context and the attached map:
  route facts, existing App states, the event window and spatial evidence.

Event construction objective
Use the actual requirement differences and place/route facts to construct
events that realize the supplied changes, leave the designated place feasible,
and make the fixed competing places infeasible. Consider effects on the rest
of the candidate pool as well, so the designated place is the only final valid
choice. The target place, updated requirements and fixed competing places are
already determined. Competitor count does not prescribe event count: one event
may affect several places and several events may work together. Select natural
mechanisms and issuers from the evidence. Public content and structured effects
must express the same changes. Requirements not changed remain effective and
need not be repeated individually in public messages.
For a source with activity.legacy_selected_conditions=true, this private marker
only identifies the saved meeting-contract adapter. Preserve it; never mention
it publicly. Participant dietary/budget requirements remain effective. The
_legacy_writer_venue_fact records are original task-local service evidence, not
new city-wide facts. Missing values have not been invented for other places.

Time and numeric interpretation
Participant available_from is an earliest departure time; must_leave_by is a
latest departure from the activity venue. activity.duration_min is the shared
activity duration, excluding travel. Route duration is travel evidence used to
compute arrivals and joint feasibility. Reference meeting clocks are computed
arrangements, not additional requirements. Distinguish earliest departure,
latest venue departure, shared start, shared duration and one-way travel time.
Use the complete target requirements as supplied; express their actual changes
without replacing them with a different departure window or activity duration.
Each in_ranges value is a union (OR) of at most three ranges; separate conditions
are ANDed. Keep the original units and express bounds in everyday language,
using phrases such as “at least,” “no more than,” “more than,” or “less than”
as appropriate. Use minutes and seconds for fractional minutes, and avoid adding
“inclusive” when the wording already makes the boundary clear.
When several one-way travel time ranges are acceptable, use the contrast
between a shorter and a longer trip to connect them naturally as alternatives,
preserving each range's bounds and any stated preference.
commute_min is in minutes;
start_time range endpoints are minutes since midnight and should be expressed
as clock times in public content. price_maximum uses the supplied currency and
the frozen price_range maximum.
"""


def project_multi_entity_input(source, target, payload):
    """Preserve Q and selected C; expose existing differences, not search proofs."""
    gt = source['gt']
    people_fields = ('character_id', 'name', 'home_place_id', 'home_place_name',
                     'home_lat', 'home_lng')
    arrangement_fields = ('place_id', 'place_name', 'meeting_start', 'meeting_end',
                          'assignments', 'pickup_order')
    payload['initial_constraints_and_facts'] = {
        'participants': [{k: deepcopy(p[k]) for k in people_fields if k in p}
                         for p in gt.get('participants', [])],
        'candidate_places': clean(deepcopy(gt['candidate_places'])),
        'dynamic_initial_place': clean(deepcopy(gt.get('dynamic_initial_place') or {})),
        'reference_arrangement': [{k: deepcopy(plan[k]) for k in arrangement_fields if k in plan}
                                  for plan in gt.get('acceptable_plans', [])],
    }
    construction = target['target_constraint_construction']
    payload['target_constraint_changes'] = deepcopy(construction['changes'])
    payload['target_constraint_changes'][0]['requirement_diff'] = deepcopy(
        construction['audit'].get('changes', []))
    return payload
