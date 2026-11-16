"""Model-facing projections only; solvers, renderers and audit keep full inputs."""
from copy import deepcopy
import hashlib
import json

from .p1_direction import normalize_candidate
from shared.opening_hours import FIELDS as OPENING_FIELDS, effective_hours_from_details


COMPLEXITY = {
    'low': 'Prefer a nearby result direction that largely preserves the original activity and intent; choose meaningful factual changes with limited disruption.',
    'medium': 'Prefer a noticeable change in result direction while retaining a clear connection to the original request; weigh which attributes matter together for this task.',
    'high': 'Prefer a substantial but coherent change in result direction that can motivate a richer natural sequence of later updates; do not change attributes merely to inflate difficulty.',
}
DIMENSIONS = {
    'service_category': 'Broad service/activity category of the POI.',
    'service_subtype': 'Specific factual POI/service subtype.',
    'coarse_region': 'Frozen district/region identity, not a computed distance.',
    'rating_band': 'Band of the frozen rating, not a new quality judgement.',
}
AUDIT_KEYS = frozenset({
    '_audit', 'audit_state', 'provenance', 'generation_metadata', 'director_notes',
    'agent_decisions', 'external_request_preflight', 'evidence_sha256',
    'route_subgraph_build', 'itinerary_dynamic_source_audit', 'region_candidate_replay',
    'schema_version', 'allocation_audit', 'proof', 'counterfactual',
})
GEOMETRY_KEYS = frozenset({'polyline_points', 'encoded_polyline', 'encodedPolyline', 'polyline',
                          'geometry', 'coordinates', 'polyline_encodings'})
ROUTE_KEYS = frozenset({'dynamic_route_graph', 'all_routes_in_task',
                       'itinerary_dynamic_route_cache', 'frozen_route_entries', 'route_cache', 'route_records'})


def clean(value, *, geometry=False, routes=False):
    if isinstance(value, dict):
        return {k: clean(v, geometry=geometry, routes=routes) for k, v in value.items()
                if k not in AUDIT_KEYS and not (geometry and k in GEOMETRY_KEYS)
                and not (routes and k in ROUTE_KEYS)}
    if isinstance(value, list):
        return [clean(v, geometry=geometry, routes=routes) for v in value]
    return deepcopy(value)


def direction_input(payload):
    if payload.get('task_type') in {'multi_entity', 'safety_planning', 'region_aware', 'itinerary'}:
        if not isinstance(payload.get('c0'), dict) or not payload['c0']:
            raise ValueError('saved_' + payload['task_type'] + '_selected_C0_required')
        # This C0 is already selected by the source Writer contract. Do not run
        # profile cleanup over it or reproject its predicates with today's code.
        result = {k: deepcopy(payload[k]) for k in
                  ('original_task', 'c0', 'p0', 'complexity', 'context', 'initial_world_facts') if k in payload}
        def place(row):
            attrs = row.get('attributes')
            if not isinstance(attrs, dict):
                attrs = normalize_candidate(row)
            return {'name': row.get('name') or row.get('place_name') or '',
                    'attributes': {k: deepcopy(v) for k, v in attrs.items() if k in DIMENSIONS and v}}
        p0 = payload.get('p0', {})
        if p0 is None:
            p0 = {}
        if isinstance(p0, list):
            result['p0'] = [{**{k: deepcopy(row[k]) for k in ('slot_id', 'requirement_id', 'day', 'activity') if k in row},
                             'poi': place(row.get('poi') or row)} for row in p0]
        else:
            result['p0'] = place(p0)
        result['complexity_explanation'] = COMPLEXITY.get(payload.get('complexity'), '')
        if payload.get('task_type') == 'itinerary':
            from .itinerary_change_quota import activity_change_quota
            result['activity_change_quota'] = activity_change_quota(
                [row['slot_id'] for row in result['p0']], payload['complexity'])
        return result
    result = {k: deepcopy(payload[k]) for k in (
        'task_type', 'original_task', 'complexity', 'available_dimensions',
        'candidate_dimension_values') if k in payload}
    allowed = payload.get('available_dimensions', [])
    result['dimension_definitions'] = {k: DIMENSIONS[k] for k in allowed if k in DIMENSIONS}
    result['complexity_explanation'] = COMPLEXITY.get(payload.get('complexity'), '')
    result['complexity_rule'] = ('Judge the meaning and impact of the attributes in this request, not a fixed number '
        'of dimensions or slots. Complexity does not prescribe an event count. Select only supplied dimensions.')
    def poi(p):
        return {**{k: deepcopy(p[k]) for k in ('place_id', 'name', 'place_name') if k in p},
                'attributes': {k: v for k, v in normalize_candidate(p).items() if k in allowed}}
    p0 = payload.get('p0') or {}
    if isinstance(p0, list):
        result['p0'] = [{**{k: deepcopy(p[k]) for k in ('slot_id', 'day', 'activity', 'time_range',
                         'available_dimensions', 'candidate_dimension_values') if k in p},
                         'poi': poi(p.get('poi') or p)} for p in p0]
    else:
        result['p0'] = poi(p0)
    # Requirements that make a direction natural; no commute geometries/calculation.
    if 'participants' in payload:
        result['participants'] = [{k: clean(p[k]) for k in (
            'character_id', 'name', 'dietary', 'budget', 'preferences', 'constraints',
            'available_from', 'must_leave_by', 'has_car', 'can_drive_others') if k in p}
            for p in payload['participants']]
    if 'scenario' in payload:
        result['scenario'] = clean(payload['scenario'], geometry=True, routes=True)
    _compact_context(result)
    return result


def route_input(row):
    result = clean(row, geometry=True)
    route = row.get('route') or {}
    if isinstance(result.get('route'), dict):
        result['route']['has_frozen_geometry'] = bool(route.get('polyline_points') or route.get('encoded_polyline') or route.get('has_frozen_geometry'))
        for index, step in enumerate(route.get('steps') or []):
            result['route']['steps'][index]['step_index'] = index
            result['route']['steps'][index]['has_frozen_geometry'] = bool(step.get('polyline') or step.get('geometry') or step.get('has_frozen_geometry'))
            # All source families use the same map/segment grounding contract.
            result['route']['steps'][index].pop('startLocation', None)
            result['route']['steps'][index].pop('endLocation', None)
    for key in ('waypoint_place_id', 'waypoint_name'):
        if result.get(key) is None:
            result.pop(key, None)
    return result


def fact_input(facts):
    result = clean(facts, geometry=True, routes=True)
    # A graph can also contain candidate/constraint metadata, not just routes.
    graph = facts.get('dynamic_route_graph')
    if isinstance(graph, dict):
        metadata = clean({k: v for k, v in graph.items()
                          if k not in {'route_records', 'world_route_records'}}, geometry=True, routes=True)
        if metadata:
            result['dynamic_route_graph'] = metadata
    # Keep one authoritative timeline; other graphs retain their non-DAG facts.
    if 'construction_dag' in result:
        for key in ('scenario', 'temporal_graph'):
            if isinstance(result.get(key), dict) and result[key].get('construction_dag') == result['construction_dag']:
                result[key].pop('construction_dag')
    return result


def unique_structures(value):
    """Lossless references for repeated substantial objects, never truncation."""
    seen = {}
    def visit(item, path):
        if isinstance(item, (dict, list)):
            serialized = json.dumps(item, sort_keys=True, ensure_ascii=False, separators=(',', ':'))
            if len(serialized) >= 512:
                if serialized in seen:
                    return {'input_ref': seen[serialized]}
                seen[serialized] = path
            if isinstance(item, dict):
                return {k: visit(v, path + '/' + k.replace('~', '~0').replace('/', '~1')) for k, v in item.items()}
            return [visit(v, path + '/' + str(i)) for i, v in enumerate(item)]
        return deepcopy(item)
    return visit(value, '#')


def event_input(payload):
    result = deepcopy(payload)
    facts = payload.get('initial_constraints_and_facts') or {}
    routes = payload.get('frozen_route_records')
    if routes is None:
        graph = facts.get('dynamic_route_graph') or {}
        routes = graph.get('route_records', graph.get('world_route_records',
            facts.get('all_routes_in_task', facts.get('itinerary_dynamic_route_cache', []))))
    result['initial_constraints_and_facts'] = fact_input(facts)
    result['frozen_route_records'] = [route_input(r) for r in routes]
    result['initial_app_state'] = clean(payload.get('initial_app_state') or {}, geometry=True, routes=True)
    result['p0'] = clean(payload.get('p0') or {}, geometry=True, routes=True)
    if payload.get('static_source_type') == 'multi_entity':
        # solve_coordination reports the P0 plan's observed maximum commute;
        # it does not consume this field as a user limit. Do not advertise a
        # derived answer metric as immutable C to the event author.
        for value in (result['initial_constraints_and_facts'], result['p0']):
            constraints = value.get('constraints')
            if isinstance(constraints, dict):
                constraints.pop('max_commute_min', None)
        scenario = facts.get('scenario') or {}
        if scenario.get('family') == 'independent_meeting' and not scenario.get('resources'):
            homes = {p.get('home_place_id') for p in facts.get('participants') or []}
            homes.discard(None)
            # Static shared-route acquisition also retains person-to-person
            # legs. Independent arrival does not use those pickup connections.
            result['frozen_route_records'] = [r for r in result['frozen_route_records']
                if not (r.get('origin_place_id') in homes and r.get('dest_place_id') in homes)]
    result['frozen_area_evidence'] = clean(payload.get('frozen_area_evidence') or {}, geometry=True)
    result['time_context'] = clean(payload.get('time_context') or {})
    _compact_context(result)
    _compact_event_facts(result)
    if payload.get('static_source_type') == 'itinerary':
        _compact_itinerary_context(result)
    feedback = result.pop('construction_feedback', None)
    result = unique_structures(result)
    if feedback is not None:
        result['construction_feedback'] = feedback
    return result


def _compact_event_facts(result):
    """Only author-facing facts: never prune selected C or replay diagnostics.

    A person's raw world-profile narrative is not a task constraint. Explicit
    selected requirements remain in initial_key_constraints/editable_constraints;
    structured mobility, time windows, resources and dietary fields remain here.
    """
    def person(value):
        for key in ('age', 'gender', 'preferences', 'constraints', 'availability'):
            if key == 'preferences' and isinstance(value.get(key), dict):
                # Retain unshadowed factual dietary/budget values, not hobbies.
                selected = {k: v for k, v in value[key].items()
                            if k in {'dietary', 'budget'} and value.get(k) is None}
                if selected:
                    value[key] = selected
                    continue
            value.pop(key, None)

    def visit(value):
        if isinstance(value, dict):
            if value.get('character_id'):
                person(value)
            for key in ('character', 'traveler'):
                if isinstance(value.get(key), dict):
                    person(value[key])
            for row in value.get('participants') or []:
                if isinstance(row, dict):
                    person(row)
            if value.get('place_id') or value.get('district_id'):
                value.pop('control_tags', None)
                if value.get('relations') == []:
                    value.pop('relations')
            for child in value.values():
                visit(child)
        elif isinstance(value, list):
            for child in value:
                visit(child)

    for key in ('initial_constraints_and_facts', 'frozen_area_evidence', 'initial_app_state'):
        visit(result.get(key) or {})
    facts = result.get('initial_constraints_and_facts') or {}
    for key in ('expected_feasible', 'expected_place_id', 'acceptable_plans',
                'required_output_fields', 'acceptable_plan_ids',
                'minimum_possible_duration_min', 'correct_route_summary'):
        facts.pop(key, None)


def _compact_context(result):
    """Omit provider/biographical authoring noise, preserving factual C inputs."""
    def visit(value):
        if isinstance(value, dict):
            # Asset bookkeeping is not a simulated time or a user requirement.
            if value.get('place_id') or value.get('character_id'):
                for key in ('introduced_at', 'introduced_version', 'source_batch_id'):
                    value.pop(key, None)
            evidence = value.get('source_backed_service_evidence')
            if isinstance(evidence, dict):
                from .region_author_evidence import project_service_evidence
                value['source_backed_service_evidence'] = project_service_evidence(evidence)
            details = value.get('google_place_details')
            if isinstance(details, dict):
                effective = effective_hours_from_details(details)
                for key in (*OPENING_FIELDS, 'current_opening_hours', 'reviews',
                            'field_status', 'details_status', 'details_enriched',
                            'national_phone_number', 'international_phone_number'):
                    details.pop(key, None)
                if effective is not None:
                    # Same priority as the shared reader; never turn a capture-
                    # time openNow/nextOpenTime into a virtual-time service fact.
                    details['regular_opening_hours'] = {k: deepcopy(effective[k])
                        for k in ('periods', 'weekdayDescriptions') if k in effective}
                for key in list(details):
                    if details[key] is None:
                        details.pop(key)
            projection = value.get('map_projection')
            if isinstance(projection, dict):
                for key in ('provider', 'google_place_id', 'source_place_id', 'osm_id'):
                    projection.pop(key, None)
            people = [value] if value.get('character_id') else []
            people.extend(value[key] for key in ('character', 'traveler') if isinstance(value.get(key), dict))
            for character in people:
                for key in ('occupation', 'personality', 'personality_traits', 'communication', 'source'):
                    character.pop(key, None)
                # The task/replay's direct field is authoritative. Do not send
                # a second, possibly conflicting value from the world profile.
                # Unshadowed preferences and operative mobility remain intact.
                preferences = character.get('preferences')
                if isinstance(preferences, dict):
                    for key in ('dietary', 'budget'):
                        if key in character and character[key] is not None:
                            preferences.pop(key, None)
                    if not preferences:
                        character.pop('preferences', None)
            for child in value.values():
                visit(child)
        elif isinstance(value, list):
            for child in value:
                visit(child)
    visit(result)


def _compact_itinerary_context(result):
    """Remove duplicate/unused author context, not script-side evidence.

    Identity, executable C references, route status/timing and segment identity
    remain available. Exact geometry is already owned by the script and map.
    """
    facts = result['initial_constraints_and_facts']
    character = facts.get('character') or {}
    facts['character'] = {k: deepcopy(character[k]) for k in
                          ('character_id', 'name', 'dietary') if k in character}
    key_c = result.get('initial_key_constraints') or {}
    context = (key_c.get('writer_contract') or {}).get('trip_context') or {}
    if isinstance(context.get('traveler'), dict):
        context['traveler'] = {k: deepcopy(context['traveler'][k]) for k in ('name', 'character_id')
                              if k in context['traveler']}
    if key_c.get('writer_contract') and isinstance(key_c.get('requirements'), list):
        key_c['requirement_bindings'] = [{
            'requirement_id': r.get('requirement_id'),
            'replay_path': f'scenario.public_requirements.{i}'}
            for i, r in enumerate(key_c.pop('requirements'))]
        key_c['binding'] = ('writer_contract contains selected initial C; requirement_bindings '
            'identify native replay locations. editable_constraints lists writable fields. '
            'Trip preferences and calculated reference arrangements are not extra hard predicates.')


def feedback_input(feedback):
    result = deepcopy(feedback)
    _compact_context(result)
    for row in result:
        for issue in row.get('issues') or []:
            for key in ('actual', 'expected', 'effective_inputs'):
                if key in issue:
                    value = issue[key]
                    # Effective route timings/statuses are diagnostic evidence,
                    # not another copy of all geometry and navigation steps.
                    def evidence(v):
                        if isinstance(v, dict):
                            return {k: evidence(x) for k, x in v.items() if k not in AUDIT_KEYS
                                    and k not in GEOMETRY_KEYS and k not in {'steps', 'world'}}
                        if isinstance(v, list):
                            return [evidence(x) for x in v]
                        return deepcopy(v)
                    issue[key] = evidence(value)
            # Replay diagnostics often expose the exact same snapshot under
            # both names. One copy is enough; retain all actual quantities.
            if 'actual' in issue and issue.get('effective_inputs') == issue['actual']:
                issue.pop('effective_inputs', None)
    return result


def input_metrics(original, projected):
    encode = lambda x: json.dumps(x, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    raw, sent = encode(original), encode(projected)
    return {'original_bytes': len(raw), 'projected_bytes': len(sent),
            'projected_sha256': hashlib.sha256(sent).hexdigest(),
            'fields_bytes': {k: len(encode(v)) for k, v in projected.items()}}
