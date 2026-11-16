"""Fixed-group dynamic C1 search, ranked against the original selected C0."""
from copy import deepcopy
import json
import logging

log = logging.getLogger(__name__)

from .multi_entity_c1_conditions import (
    joint_check, validate_requirements, route_options_for, place_value, price_fact,
)
from .multi_entity_target_search import requirement_diff
from .numeric_ranges import range_options

DIMENSION_ATTRIBUTE = {'service_category': 'service_category', 'service_subtype': 'primary_type',
                       'coarse_region': 'coarse_region', 'rating_band': 'rating_band'}


def signature(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def family(c):
    return c['object'], c['attribute']


def retrieval_base(c0, dimensions, selected_values):
    """Carry retrieval's actual preserved/changed requirements into C1."""
    base = deepcopy(c0)
    old_numeric = {}
    retained = []
    changed = {DIMENSION_ATTRIBUTE[d] for d in dimensions}
    for c in base.get('additional_constraints', []):
        if c['object'] == 'place' and (c['attribute'] in changed
                or c['attribute'] == 'district_name' and 'coarse_region' in changed):
            continue
        if c['attribute'] in {'commute_min', 'start_time', 'rating', 'price_maximum'}:
            old_numeric.setdefault(family(c), []).append(c)
        else:
            retained.append(c)
    if 'service_subtype' in selected_values:
        base['activity']['required_place_type'] = selected_values['service_subtype']
    elif 'service_category' in selected_values:
        base['activity']['required_place_type'] = None
    for dim, value in selected_values.items():
        if dim == 'service_subtype':
            continue  # Expressed by the activity's existing type field.
        c = {'object': 'place', 'attribute': DIMENSION_ATTRIBUTE[dim], 'relation': 'eq', 'value': value}
        if c not in retained:
            retained.append(c)
    base['additional_constraints'] = retained
    validate_requirements(base)
    return base, old_numeric


def numeric_domain(base, old_numeric, places, routes, desired):
    """Generate fact-backed interval unions; supplied old numeric C stays an option."""
    by_id = {p['place_id']: p for p in places}
    options = {signature(bundle): deepcopy(bundle) for bundle in old_numeric.values()}
    people = base['participants']

    def add_ranges(obj, attribute, values, currency=None, observed_values=None):
        if any(pid not in values or not values[pid] for pid in desired):
            return
        target_values = [v for pid in desired for v in values[pid]]
        observed = observed_values if observed_values is not None else [v for rows in values.values() for v in rows]
        for ranges in range_options(target_values, observed, natural_minutes=attribute == 'commute_min'):
            value = {'currency': currency, 'ranges': ranges} if currency else ranges
            bundle = [{'object': obj, 'attribute': attribute, 'relation': 'in_ranges', 'value': value}]
            options[signature(bundle)] = bundle

    commute = {}
    all_commute_values = []
    for person in people:
        values = {}
        observed = []
        allowed = set(base['activity'].get('allowed_travel_modes', ('WALK', 'TRANSIT', 'DRIVE')))
        for c in base.get('additional_constraints', []):
            if c['object'] in {'all_participants', person['name']} and c['attribute'] == 'travel_mode':
                allowed &= set(c['value'])
        for p in places:
            modes = route_options_for(routes, person, p)
            numeric = [v for m, v in modes.items() if m in allowed and type(v) in (int, float) and v >= 0]
            if numeric:
                values[p['place_id']] = [min(numeric)]
                observed.extend(numeric)
        commute[person['name']] = values
        all_commute_values.extend(observed)
        add_ranges(person['name'], 'commute_min', values, observed_values=observed)
    common = {p['place_id']: [v for values in commute.values() for v in values.get(p['place_id'], [])]
              for p in places if all(p['place_id'] in values for values in commute.values())}
    add_ranges('all_participants', 'commute_min', common, observed_values=all_commute_values)
    report = joint_check(base, places, routes, next(iter(sorted(desired))), accepted_ids=desired)
    starts = {}
    for row in report['candidate_results']:
        if row['status'] == 'feasible':
            h, m = map(int, row['meeting_start'].split(':'))
            starts[row['place_id']] = [h * 60 + m]
    add_ranges('activity', 'start_time', starts)
    ratings = {p['place_id']: [place_value(p, 'rating')] for p in places if place_value(p, 'rating') is not None}
    add_ranges('place', 'rating', ratings)
    target_prices = [price_fact(by_id[pid]) for pid in desired]
    currencies = {c for v, c in target_prices if v is not None}
    if len(currencies) == 1 and all(v is not None for v, c in target_prices):
        currency = currencies.pop()
        prices = {p['place_id']: [price_fact(p)[0]] for p in places
                  if price_fact(p)[0] is not None and price_fact(p)[1] == currency}
        add_ranges('place', 'price_maximum', prices, currency)
    for mode in ('WALK', 'TRANSIT', 'DRIVE'):
        c = [{'object': 'all_participants', 'attribute': 'travel_mode', 'relation': 'in', 'value': [mode]}]
        options[signature(c)] = c
    return [options[key] for key in sorted(options)]


def search_fixed_group(*, c0, dimensions, selected_values, places, routes, p1_id, distractor_ids, rng, semantics=None):
    build_base = semantics.retrieval_base if semantics else retrieval_base
    check = semantics.check if semantics else joint_check
    make_domain = semantics.numeric_domain if semantics else numeric_domain
    desired = {p1_id, *distractor_ids}
    if len(desired) != len(distractor_ids) + 1 or not desired <= {p['place_id'] for p in places}:
        raise ValueError('invalid_fixed_target_group')
    base, old_numeric = build_base(c0, dimensions, selected_values)
    initial = check(base, places, routes, p1_id, accepted_ids=desired)
    target_rows = [r for r in initial['candidate_results'] if r['place_id'] in desired]
    if any(r['status'] == 'unresolved' for r in target_rows):
        return {'status': 'evidence_unresolved', 'proof': initial}
    if any(r['status'] != 'feasible' for r in target_rows):
        return {'status': 'no_solution_in_generated_domain', 'reason': 'target_group_fails_retained_requirements',
                'proof': initial}
    fixed_exclusions = {r['place_id']: r for r in initial['candidate_results'] if r['status'] == 'excluded'}
    active_places = [p for p in places if p['place_id'] not in fixed_exclusions]
    def evaluate(req):
        # Every searched requirement retains this same base and only adds AND
        # clauses. Reuse its exclusion certificates, retaining the FULL pool
        # in every proof; condition semantics owns missing-evidence judgement.
        checked = check(req, active_places, routes, p1_id, accepted_ids=desired)
        rows = {**fixed_exclusions, **{r['place_id']: r for r in checked['candidate_results']}}
        checked['candidate_results'] = [rows[p['place_id']] for p in places]
        checked['candidate_place_ids'] = [p['place_id'] for p in places]
        return checked
    expand_valid = bool(semantics and getattr(semantics, 'search_valid_base', False) and old_numeric)
    needs_domain = not initial['valid'] or expand_valid
    domain = make_domain(base, old_numeric, places, routes, desired) if needs_domain else []
    log.info('C1 group %s: %d generated bundles, %d comparison POIs', sorted(desired), len(domain), len(places))
    evaluations = 1
    valid_options, option_proofs = [], []
    for bundle in domain:
        req = deepcopy(base)
        req['additional_constraints'] += bundle
        proof = evaluate(req)
        evaluations += 1
        if evaluations % 1000 == 0:
            log.info('C1 evaluated %d combinations', evaluations)
        if all(r['status'] == 'feasible' for r in proof['candidate_results'] if r['place_id'] in desired):
            valid_options.append(bundle)
            option_proofs.append(proof)
    best, solutions, seen = None, {}, set()

    def assess(req, proof):
        nonlocal best
        # Restore original numeric conditions whenever jointly compatible.
        # Search all compatible restorations, rather than assuming predicates
        # can be validated independently of each other.
        bundles = list(old_numeric.items())
        current = {family(c) for c in req['additional_constraints']}
        pending = [(f, b) for f, b in bundles if f not in current]
        def restore(i, candidate, checked):
            nonlocal best, evaluations, solutions
            if i < len(pending):
                restore(i + 1, candidate, checked)
                attempt = deepcopy(candidate)
                attempt['additional_constraints'] += pending[i][1]
                result = evaluate(attempt)
                evaluations += 1
                if result['valid']:
                    restore(i + 1, attempt, result)
                return
            families = {}
            for c in candidate['additional_constraints']:
                families.setdefault(family(c), []).append(c)
            removed = sum(f not in families for f in old_numeric)
            modified = sum(f in families and signature(families[f]) != signature(b) for f, b in old_numeric.items())
            base_families = {family(c) for c in base.get('additional_constraints', [])}
            added = sum(f not in old_numeric and f not in base_families for f in families)
            segments = sum(len(c['value'].get('ranges', [])) if isinstance(c['value'], dict) else len(c['value'])
                           for c in candidate['additional_constraints'] if c['relation'] == 'in_ranges')
            score = (removed, modified, added, segments, len(candidate['additional_constraints']))
            if best is None or score < best:
                best, solutions = score, {}
            if score == best:
                solutions[signature(candidate)] = (deepcopy(candidate), checked)
        restore(0, req, proof)

    def visit(indices, req, proof, depth_limit=None):
        nonlocal evaluations
        key = tuple(indices)
        if key in seen:
            return
        seen.add(key)
        if proof['valid']:
            assess(req, proof)
            if not expand_valid:
                return
        if depth_limit is not None and len(indices) >= depth_limit:
            return
        used = {family(c) for c in req['additional_constraints']}
        new_count = len(used - set(old_numeric) - {family(c) for c in base['additional_constraints']})
        if best is not None and best[:2] == (0, 0) and new_count >= best[2]:
            return
        for index in range(indices[-1] + 1 if indices else 0, len(valid_options)):
            bundle = valid_options[index]
            if family(bundle[0]) in used:
                continue
            candidate = deepcopy(req)
            candidate['additional_constraints'] += bundle
            key = tuple([*indices, index])
            checked = proof_cache.get(key)
            if checked is None:
                checked = evaluate(candidate)
                evaluations += 1
                proof_cache[key] = checked
            if all(r['status'] == 'feasible' for r in checked['candidate_results'] if r['place_id'] in desired):
                visit([*indices, index], candidate, checked, depth_limit)
    proof_cache = {(i,): p for i, p in enumerate(option_proofs)}
    # Establish a bound from already computed proofs without changing the
    # objective or excluding any tied best combination.
    if needs_domain:
        for bundle, proof in zip(valid_options, option_proofs):
            if proof['valid']:
                req = deepcopy(base)
                req['additional_constraints'] += bundle
                assess(req, proof)
        if best is None:
            for i, first in enumerate(valid_options):
                for j in range(i + 1, len(valid_options)):
                    second = valid_options[j]
                    if family(first[0]) == family(second[0]):
                        continue
                    req = deepcopy(base)
                    req['additional_constraints'] += first + second
                    proof = evaluate(req)
                    evaluations += 1
                    proof_cache[(i, j)] = proof
                    if proof['valid']:
                        assess(req, proof)
    log.info('C1 %d target-preserving bundles, initial best score %s', len(valid_options), best)
    if not old_numeric and not initial['valid']:
        # With no original numeric families the leading objective terms are
        # fixed at zero. Complete each family-count level before deeper levels.
        # The one/two-family bounds above are exhaustive and cached already.
        for limit in range(1, len({family(b[0]) for b in valid_options}) + 1):
            seen.clear()
            visit([], base, initial, limit)
            log.info('C1 completed depth %d: %d evaluations, best %s', limit, evaluations, best)
            if best is not None:
                break
    else:
        visit([], base, initial)
    if not solutions:
        return {'status': 'evidence_unresolved' if initial['unresolved_place_ids'] else 'no_solution_in_generated_domain',
                'evaluated_combinations': evaluations, 'generated_bundle_count': len(domain), 'proof': initial}
    c1, proof = rng.choice([solutions[key] for key in sorted(solutions)])
    return {'status': 'success', 'target_c1': c1, 'c0': deepcopy(c0),
            'distractor_place_ids': list(distractor_ids), 'target_place_id': p1_id,
            'proof': proof, 'changes': requirement_diff(c0, c1),
            'selection_score': list(best), 'equivalent_best_combinations': len(solutions),
            'evaluated_combinations': evaluations, 'generated_bundle_count': len(domain),
            'comparison_universe_count': len(places)}
