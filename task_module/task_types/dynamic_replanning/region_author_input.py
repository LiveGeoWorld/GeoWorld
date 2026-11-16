"""Region-only target conditions and author guidance; frozen R stays immutable."""
from copy import deepcopy
from itertools import combinations


REGION_AUTHOR_GUIDANCE = """
You construct events for a dynamic task. A user has already requested a place
selection, with an original answer under the original requirements. We now add
later messages or events so the user must choose using the new information.
The input specifies the place that should be selected after the events, called
P1; the original answer is called P0.

Your task is to construct plausible, natural subsequent events from real place
facts so that the complete effective requirements uniquely select P1. Events
may change user requirements or change service/environment state through the
supported effects.

Input information
- Original request and requirements: what the user wanted and the conditions
  used to select a place.
- Original answer P0 and target place P1: the intended change in selection.
- Regional source R: the regional material and related source excerpts.
- Frozen facts: place capabilities, routes and facts for comparing candidates.
- Target-condition reference: conditions computed by the script to distinguish
  P1 from other candidates. numeric_reference supplies actual values for P1 and
  relevant competing candidates.
initial_key_constraints stores the original regional source, concrete activity
requirements and ordinary place conditions; target_constraint_changes stores
the target-condition reference.
Background and examples in regional material are not automatically mandatory
user requirements. Concrete activity requirements are listed separately. Read
source excerpts in context. retrieval_matches contains search clues, not activity
requirements or proof of a place's capabilities. Interpret the contextual evidence
and express the updated R-derived requirement in the event's structured value.
You do not need to reuse the matched words.

How to construct events
Compare the original requirements, target-condition reference and place facts
to identify what must change, then construct events that bring about those changes.
For user updates, write concise, natural conversational messages a real user
would send.
The target-condition reference is not wording or numeric values to copy.
For numeric requirements, use the real target and competitor values to choose
everyday, reasonable bounds or explicit preferences. Do not merely convert
precise computed endpoints into another unit. The resulting complete requirements
must still uniquely select the target place.
Other events should sound like their issuer, such as a merchant notice, weather
bulletin or news report, not task-construction instructions.

Output requirements
Return the complete event chain in the existing event format. Each event includes:
- A public message explaining the change to the user or testing Agent.
- A structured effect specifying the changed condition/state and its new value.
Their meanings must agree. Do not add limits to private fields that the public
message does not express, or expose internal IDs, P0/P1 labels or private proofs.
For Region requirement updates use state_field="user.constraint_update";
inside state_patch.constraint_updates, use the supplied constraint_ref and put
the complete updated requirement in value.
The frozen regional source remains unchanged as provenance. Keeping that source
does not keep activity requirements that the user has withdrawn in force.

Field hierarchy
Each item in state_patch.constraint_updates contains:
- constraint_ref: the condition reference to update; use the supplied reference.
- value: the complete new requirement for that reference. For Region this holds
  activity_intent, ordinary_constraints and private regional_applicability.
- regional_applicability: one {place_id, applies} entry for every place in
  initial_constraints_and_facts.places. Use each supplied place_id once and a
  boolean applies to express whether that place supports the updated R-derived
  requirement, based on its facts and source excerpts. This does not choose the
  final answer: ordinary C, route and state checks are applied separately.
  Keep these candidate judgments private, not in the public message.
The target reference preserves the original R expression for context, not as a
required new R. Its ordinary conditions are provisional construction references.
The fields used by each ordinary_constraints item depend on its condition type:
- type: the condition type.
- operator: a comparison supported by that type.
- target: the desired numeric value for a proximity preference.
- minimum / maximum: lower / upper limits explicitly requested in the message.
- minimum_inclusive / maximum_inclusive: whether the corresponding endpoint is included.
- unit: the numeric unit.
- transportation_mode: the travel mode involved in a route condition.
- origin_relation: which task entities form the route's origin and destination.
Include only fields supported by the selected type and needed by this requirement;
not every condition uses all these fields. The outer value holds the complete
requirement, whereas an inner target holds the desired proximity value. Do not
confuse them. Other condition types that specify value still use their own protocol.

Distance rules
The reference interval explains how the target differs from other candidates;
it does not require the user to request that exact interval. Use real values to
formulate natural, reasonable requirements and matching structured conditions.
Distinguish two kinds of requirement:
- Range limits determine which candidates may be considered. Record a lower or
  upper bound only when the message explicitly requests it, with accurate
  inclusive/exclusive endpoint semantics.
- Proximity preferences select, among candidates satisfying all limits, the one
  whose actual value differs least from the desired value. Equal differences
  remain tied.
When both are requested, filter by the range before comparing proximity.
Do not add unrequested limits to structured fields or a redundant preference
that does not affect the selection.

Distance preference encoding (field protocol, not a required story)
Within ordinary_constraints use type=walking_distance_preference,
operator=closest_to, unit=meter, transportation_mode=WALK,
origin_relation=starting_place_to_target and numeric target.
minimum with boolean minimum_inclusive, and maximum with boolean
maximum_inclusive, are independently optional; omit each pair unless requested.
"""


def project_region_input(source, payload):
    """Keep source R/C in initial_key_constraints, never copy old GT evidence."""
    from .prompt_inputs import clean
    gt = source.get('gt') or {}
    graph = gt.get('dynamic_source_graph') or {}
    places = {p['place_id']: p for p in [*(graph.get('main_pois') or []),
                                        *(graph.get('distractors') or [])] if p.get('place_id')}
    character = gt.get('character') or {}
    # Region's selected R/C is authoritative, not biography or hidden world
    # profile constraints. Keep identity, origin and explicit person effects.
    person = {k: deepcopy(character[k]) for k in
              ('character_id', 'name', 'location', 'dietary', 'budget') if k in character}
    mobility = character.get('mobility') or {}
    origin = {k: deepcopy(mobility[k]) for k in ('lat', 'lng', 'current_place') if k in mobility}
    if origin:
        person['mobility'] = origin
    place_fields = {'place_id', 'name', 'location', 'address', 'primary_type',
                    'district_id', 'district_name', 'service_types', 'primary_service_type',
                    'map_projection', 'google_place_details', 'source_backed_service_evidence'}
    payload['initial_constraints_and_facts'] = {
        'character': clean(person, geometry=True, routes=True),
        'places': [clean({k: v for k, v in p.items() if k in place_fields}, geometry=True, routes=True)
                   for p in places.values()]}
    area = payload.get('frozen_area_evidence') or {}
    payload['frozen_area_evidence'] = {
        'world_binding': area.get('world_binding'),
        'places': [{k: deepcopy(p[k]) for k in ('source_ref', 'place_id', 'name', 'location') if k in p}
                   for p in area.get('places') or [] if p.get('place_id') in places],
        'districts': deepcopy(area.get('districts') or [])}
    return payload


def initial_requirement(gt):
    evidence = gt.get('stage3_private_evidence') or {}
    if not evidence.get('activity_intent'):
        return None
    return {'activity_intent': deepcopy(evidence['activity_intent']),
            'ordinary_constraints': deepcopy(gt.get('region_ordinary_constraints',
                                                   evidence.get('ordinary_constraints', [])))}


def requirement(gt):
    return deepcopy(gt.get('region_effective_requirement') or initial_requirement(gt))


def comparison_places(gt):
    graph = gt.get('dynamic_source_graph') or {}
    return list({p['place_id']: p for p in [*(graph.get('main_pois') or []),
                 *(graph.get('distractors') or [])] if p.get('place_id')}.values())


def applicability_errors(value, gt):
    """Structural diagnostics only; no semantic interpretation of the judgment."""
    rows = value.get('regional_applicability')
    original = initial_requirement(gt)
    if rows is None:
        if original and value.get('activity_intent') == original['activity_intent']:
            return []
        return [('regional_applicability', 'missing_field', None,
                 'Supply one {place_id, applies:boolean} per comparison candidate for updated R')]
    if not isinstance(rows, list):
        return [('regional_applicability', 'invalid_type', rows, 'List of {place_id, applies:boolean}')]
    expected = {p['place_id'] for p in comparison_places(gt)}
    seen, errors = set(), []
    for i, row in enumerate(rows):
        path = f'regional_applicability[{i}]'
        if not isinstance(row, dict) or set(row) != {'place_id', 'applies'}:
            errors.append((path, 'invalid_fields', row, 'Exactly place_id and applies'))
            continue
        pid = row['place_id']
        if not isinstance(pid, str) or pid not in expected:
            errors.append((path + '.place_id', 'unknown_candidate', pid, 'Use a supplied comparison place_id'))
        elif pid in seen:
            errors.append((path + '.place_id', 'duplicate_candidate', pid, 'Each candidate exactly once'))
        else:
            seen.add(pid)
        if type(row['applies']) is not bool:
            errors.append((path + '.applies', 'invalid_type', row['applies'], 'JSON boolean'))
    if expected - seen:
        errors.append(('regional_applicability', 'missing_candidates', sorted(expected - seen),
                       'Cover every supplied comparison candidate'))
    return errors


def regional_partition(gt):
    """Consume the author's R judgments, or unchanged inherited static membership."""
    value = requirement(gt)
    errors = applicability_errors(value, gt) if value else []
    if errors:
        raise ValueError('region_applicability_unresolved:' + errors[0][1])
    rows = (value or {}).get('regional_applicability')
    if rows is None:
        graph = gt.get('dynamic_source_graph') or {}
        return deepcopy(graph.get('main_pois') or []), deepcopy(graph.get('distractors') or [])
    accepted = {row['place_id'] for row in rows if row['applies']}
    places = comparison_places(gt)
    return ([deepcopy(p) for p in places if p['place_id'] in accepted],
            [deepcopy(p) for p in places if p['place_id'] not in accepted])


def valid_requirement(value, gt):
    if gt.get('dynamic_region_c1'):
        from .region_event_input import valid_requirement as fixed_requirement
        return fixed_requirement(value, gt)
    from .constraint_effects import PREDICATE_FIELDS
    from .region_distance_preference import TYPE, valid
    from decimal import Decimal, InvalidOperation
    if (not isinstance(value, dict) or not {'activity_intent', 'ordinary_constraints'} <= set(value)
            or set(value) - {'activity_intent', 'ordinary_constraints', 'regional_applicability'}):
        return False
    original = initial_requirement(gt)
    intent = value.get('activity_intent')
    if not original or not isinstance(intent, dict):
        return False
    field = 'source_backed_place_requirements'
    if {k: v for k, v in intent.items() if k != field} != {
            k: v for k, v in original['activity_intent'].items() if k != field}:
        return False
    phrases = intent.get(field)
    if not isinstance(phrases, list) or not all(isinstance(p, str) and p for p in phrases):
        return False
    # Validate the event structure, not whether its wording repeats search hits.
    # Accepting this shape does not certify post-event GT or activity support.
    if applicability_errors(value, gt):
        return False
    predicates = value.get('ordinary_constraints')
    if not isinstance(predicates, list):
        return False
    allowed = {'constraint_id', 'type', 'operator', 'value', 'unit', 'minimum', 'maximum',
               'actual_value', 'transportation_mode', 'origin_relation', 'enabled', 'duration_basis'}
    for row in predicates:
        if isinstance(row, dict) and row.get('type') == TYPE:
            if not valid(row):
                return False
            continue
        if not isinstance(row, dict) or set(row) - allowed or row.get('type') not in PREDICATE_FIELDS:
            return False
        if row['type'] == 'route_duration_range' and row.get('duration_basis') == 'exact_seconds':
            from .numeric_ranges import normalize_ranges
            lo, hi = row.get('minimum'), row.get('maximum')
            operator = 'at_most' if lo is None else 'at_least' if hi is None else 'between'
            if ((lo is None and hi is None) or row.get('operator') != operator
                    or row.get('unit') != 'minute' or row.get('transportation_mode') not in {'WALK', 'TRANSIT', 'DRIVE'}):
                return False
            try:
                normalize_ranges([{'minimum': lo, 'maximum': hi}])
            except ValueError:
                return False
            continue
        for key, kind in PREDICATE_FIELDS[row['type']].items():
            v = row.get(key)
            if kind == 'string':
                if not isinstance(v, str) or not v.strip():
                    return False
            else:
                try:
                    if type(v) not in (str, int, float) or not Decimal(str(v)).is_finite() or Decimal(str(v)) < 0:
                        return False
                except InvalidOperation:
                    return False
        if 'minimum' in row and row['minimum'] > row['maximum']:
            return False
    return sum(c.get('type') == TYPE and c.get('enabled', True) for c in predicates) <= 1


def target_conditions(source, target):
    from task_module.task_types.region_aware.generator import (
        _region_atomic_constraints, _region_constraint_matches_place,
        _region_weekday_index, _stage3_route_index)
    from .source_route_effects import frozen_routes
    gt = source['gt']
    before = requirement(gt)
    if before is None:
        return None  # Legacy fixtures have no native Region writing contract.
    places = comparison_places(gt)
    selected_identity = target['target_selection']['selected_p1_identity']
    identity = selected_identity.get('place_id') or selected_identity['place_ids'][0]
    poi = next(p for p in places if p.get('place_id') == identity)
    intent = deepcopy(before['activity_intent'])
    # R is authored by the event Agent. Do not invent it from lexical hits or
    # assume a new R partition before the Agent's explicit judgments exist.
    regional = places
    kwargs = dict(character=gt.get('character') or {},
                  route_index=_stage3_route_index({'cache': frozen_routes(source)}),
                  district_names=gt.get('region_district_names') or {},
                  weekday_index=_region_weekday_index(source.get('time_context') or {}))
    # Native fact enumeration and comparisons, without imposing the STATIC
    # ablation requirement that an R-minus alternative must remain feasible.
    atoms = _region_atomic_constraints(poi, regional, **kwargs)
    annotated = [(a, {p['place_id'] for p in regional
                     if _region_constraint_matches_place(p, a, **kwargs)}) for a in atoms]
    selected = None
    for count in range(len(annotated) + 1):
        for rows in combinations(annotated, count):
            modes = {a.get('transportation_mode') for a, _ in rows if a.get('transportation_mode')}
            ids = set.intersection(*(ids for _, ids in rows)) if rows else {p['place_id'] for p in regional}
            if len(modes) <= 1 and ids == {identity}:
                selected = [deepcopy(a) for a, _ in rows]
                break
        if selected is not None:
            break
    if selected is None:
        # Ordinary C alone need not distinguish P1: the author may distinguish
        # it through updated R. Final uniqueness is checked after replay.
        selected = []
    after = {'activity_intent': intent, 'ordinary_constraints': selected}
    numeric_reference = []
    from .region_distance_preference import distance
    for row in selected:
        if row['type'] != 'walking_distance_range' or row.get('transportation_mode') != 'WALK':
            continue
        value = distance(poi, kwargs['character'], kwargs['route_index'])
        peers = [(p['place_id'], distance(p, kwargs['character'], kwargs['route_index']))
                 for p in regional if p['place_id'] != identity]
        peers = [(pid, v) for pid, v in peers if v is not None]
        lower = max((v for _, v in peers if v < value), default=None)
        upper = min((v for _, v in peers if v > value), default=None)
        numeric_reference.append({'constraint_id': row.get('constraint_id'), 'unit': 'meter',
            'target_value': float(value), 'nearby_competitors': [
                {'place_id': pid, 'value': float(v)} for pid, v in peers if v in {lower, value, upper}]})
    return {'changes': [{'constraint_ref': 'region_effective_requirement',
                         'initial_requirement': before, 'target_requirement': after,
                         'numeric_reference': numeric_reference}],
            'audit': [{'comparison_count': len(places), 'regional_match_count': len(regional),
                       'reference_only': True, 'regional_applicability_source': 'event_agent_pending',
                       'frozen_regional_rule': deepcopy(
                           (gt.get('stage3_private_evidence') or {}).get('selected_regional_rule'))}]}
