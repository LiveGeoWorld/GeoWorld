"""City retrieval -> seeded fixed groups -> C1 -> existing event pipeline."""
from copy import deepcopy
from datetime import datetime
from math import comb

from shared.opening_hours import intervals_on_date

from .multi_entity_direction import selected_c0
from .multi_entity_p1_retrieval import select_target, prepare_selected_routes
from .multi_entity_c1_conditions import route_key
from .multi_entity_c1_search import search_fixed_group


def _route_data(c0, pool, evidence):
    """Use IDs internally; duplicate public names must not overwrite routes."""
    by_id = {p['place_id']: p for p in pool}
    people = {p['name']: p for p in c0['participants']}
    routes, records = {}, {}
    for pid, proof in evidence.items():
        for row in proof['participants']:
            values = {}
            for record in row['records']:
                data = record.get('route') or {}
                if record.get('route_id'):
                    records[record['route_id']] = deepcopy(record)
                if data.get('available') is not False and type(data.get('duration_s')) in (int, float):
                    values[record['mode']] = data['duration_s'] / 60
            routes[route_key(people[row['participant']], by_id[pid])] = values
    return routes, list(records.values())


def construct_target_c1(source, rng, direction_agent, *, route_resolver=None):
    """At most three distinct seeded groups; never treat missing data as no-solution."""
    failed_pools = {}

    def construct(selected):
        selection = selected['target_selection']
        key = (tuple(sorted(selection['change_dimensions'])),
               tuple(sorted(selection['selected_values'].items())),
               selection['effective_direction']['k'])
        if key not in failed_pools:
            result = _construct_fixed_groups(source, rng, selected, route_resolver)
            if result.get('reason') != 'c1_group_search_exhausted':
                return result
            failed_pools[key] = deepcopy(result)
            return result
        return {**deepcopy(failed_pools[key]), 'reused_c1_failure': True}

    return select_target(source, rng, direction_agent, route_resolver=route_resolver,
                         prepare_routes=False, construct_c1=construct)


def _construct_fixed_groups(source, rng, selected, route_resolver):
    from .frozen_assets import route_cache_at
    from .route_authoring import current_authoring
    context = source['_p1_city_context']
    authoring = current_authoring()
    cache = authoring.cache_at(context['route_cache_path']) if authoring else route_cache_at(context['route_cache_path'])
    from .multi_entity_legacy_input import runtime_c0
    c0 = runtime_c0(source)
    selection = selected['target_selection']
    pool = selection['final_pool']
    time_context = source.get('time_context') or {}
    activity_time = ((time_context.get('planning_window') or {}).get('activity_anchor_time')
                     or time_context.get('instruction_time'))
    if activity_time:
        activity_date = datetime.fromisoformat(activity_time).date()
        for place in pool:
            place['activity_opening_intervals'] = intervals_on_date(place, activity_date)
    by_id = {p['place_id']: p for p in pool}
    k = selection['effective_direction']['k']
    excluded_targets = set(selection.get('excluded_p1_place_ids', []))
    excluded_count = len(set(by_id) & excluded_targets)
    group_count = comb(len(pool), k + 1) - (comb(excluded_count, k + 1) if excluded_count >= k + 1 else 0)
    evidence = {pid: prepare_selected_routes(source, p, c0, cache, acquire=False) for pid, p in by_id.items()}
    first = selection['selected_p1_place_id']
    attempts, tried = [], set()
    # Preserve the first selected P1; retry both target and distractors using
    # the same RNG. No duplicate unordered target groups are re-evaluated.
    def groups():
        p1 = first
        subset = rng.sample(sorted(set(by_id) - {p1}), k)
        yield p1, subset
        while len(tried) < min(3, group_count):
            selected_ids = rng.sample(sorted(by_id), k + 1)
            if selected_ids[0] not in excluded_targets and frozenset(selected_ids) not in tried:
                yield selected_ids[0], selected_ids[1:]

    for p1, subset in groups():
        group = frozenset((p1, *subset))
        if group in tried:
            continue
        if len(attempts) == 3:
            break
        tried.add(group)
        row = {'attempt': len(attempts) + 1, 'p1_place_id': p1, 'distractor_place_ids': list(subset)}
        attempts.append(row)
        for pid in (p1, *subset):
            if evidence[pid]['status'] == 'acquisition_required':
                evidence[pid] = prepare_selected_routes(source, by_id[pid], c0, cache, route_resolver)
            if evidence[pid]['status'] != 'ready':
                row.update(status='evidence_unresolved', route_evidence=deepcopy(evidence[pid]))
                return {'valid': False, 'reason': 'c1_route_evidence_unresolved', 'failure_stage': 'target_constraint_construction',
                        'target_selection': selection, 'group_attempts': attempts}
        routes, records = _route_data(c0, pool, evidence)
        result = search_fixed_group(c0=c0, dimensions=selection['change_dimensions'],
            selected_values=selection['selected_values'], places=pool, routes=routes,
            p1_id=p1, distractor_ids=list(subset), rng=rng)
        # Missing comparison routes are acquired only for candidates not
        # already excluded by the concrete attribute requirements.
        if result['status'] == 'evidence_unresolved':
            unresolved = (result.get('proof') or {}).get('unresolved_place_ids') or []
            attempted_acquisition = False
            for pid in unresolved:
                if pid in by_id and evidence[pid]['status'] == 'acquisition_required':
                    attempted_acquisition = True
                    evidence[pid] = prepare_selected_routes(source, by_id[pid], c0, cache, route_resolver)
            if attempted_acquisition:
                routes, records = _route_data(c0, pool, evidence)
                result = search_fixed_group(c0=c0, dimensions=selection['change_dimensions'],
                    selected_values=selection['selected_values'], places=pool, routes=routes,
                    p1_id=p1, distractor_ids=list(subset), rng=rng)
        row.update(status=result['status'], search=deepcopy(result))
        if result['status'] == 'evidence_unresolved':
            return {'valid': False, 'reason': 'c1_comparison_evidence_unresolved',
                    'failure_stage': 'target_constraint_construction', 'target_selection': selection, 'group_attempts': attempts}
        if result['status'] != 'success':
            continue
        selection.update(selected_p1_place_id=p1, selected_p1_identity={'place_id': p1},
                         fixed_distractor_place_ids=list(subset), group_attempts=attempts)
        # Search and all subsequent solvers share the complete retrieval pool.
        # P0 stays a separate historical fact, not a reintroduced competitor.
        gt = source['gt']
        p0 = next((p for p in context['places'] if p['place_id'] == selected['baseline_solution']['place_id']), None)
        if p0 is not None:
            gt['dynamic_initial_place'] = deepcopy(p0)
            initial_evidence = prepare_selected_routes(source, p0, c0, cache, acquire=False)
            initial_routes, initial_records = _route_data(c0, [p0], {p0['place_id']: initial_evidence})
            routes.update(initial_routes)
            records.extend(initial_records)
        gt['candidate_places'] = deepcopy(pool)
        gt.setdefault('route_data', {}).update(routes)
        old_rows = (gt.get('dynamic_route_graph') or {}).get('route_records') or []
        all_rows = {r['route_id']: r for r in [*old_rows, *records] if r.get('route_id')}
        gt['dynamic_route_graph'] = {'route_records': list(all_rows.values())}
        scenario = gt.setdefault('scenario', {})
        scenario['dynamic_public_requirements'] = deepcopy(c0)
        scenario['dynamic_c1_target_requirements'] = deepcopy(result['target_c1'])
        scenario['dynamic_c1_target_group'] = [p1, *subset]
        target_c = {'changes': [{'constraint_ref': 'scenario.dynamic_public_requirements',
                    'initial_requirement': deepcopy(c0), 'target_requirement': deepcopy(result['target_c1'])}],
                    'audit': deepcopy(result), 'group_attempts': deepcopy(attempts)}
        if c0['activity'].get('legacy_selected_conditions'):
            target_c['original_selected_C0'] = selected_c0(source)
        selected.update(stage='target_c1_constructed', ready_for_c1=True,
                        target_selection=selection, target_constraint_construction=target_c)
        selected['route_pool_preparation'] = {'status': 'ready', 'required_candidate_count': k + 1,
                                              'fixed_group_place_ids': [p1, *subset]}
        return selected
    failed_candidates = []
    for attempt in attempts:
        proof = attempt.get('search', {}).get('proof') or {}
        group = {attempt['p1_place_id'], *attempt['distractor_place_ids']}
        failed_candidates.extend(
            {'place': row['name'], 'failures': row['failures']}
            for row in proof.get('candidate_results', [])
            if row['place_id'] in group and row.get('failures')
        )
    return {'valid': False, 'reason': 'c1_group_search_exhausted', 'next_action': 'next_source',
            'failure_stage': 'target_constraint_construction', 'target_selection': selection, 'group_attempts': attempts,
            'direction_feedback': {'stage': 'target_constraint_construction',
                                   'reason': 'c1_group_search_exhausted',
                                   'change_dimensions': selection['change_dimensions'],
                                   'selected_values': selection['selected_values'], 'k': k,
                                   'groups_tried': len(attempts), 'failed_candidates': failed_candidates}}
