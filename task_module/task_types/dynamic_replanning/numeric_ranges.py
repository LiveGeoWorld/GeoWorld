"""Finite, explicit unions of at most three ranges for dynamic requirements."""
from itertools import combinations, product
import math


def normalize_ranges(ranges):
    if not isinstance(ranges, list) or not ranges:
        raise ValueError('range_union_requires_nonempty_list')
    result = []
    for raw in ranges:
        if not isinstance(raw, dict) or set(raw) - {
                'minimum', 'maximum', 'minimum_inclusive', 'maximum_inclusive'}:
            raise ValueError('invalid_range_fields')
        low, high = raw.get('minimum'), raw.get('maximum')
        for value in (low, high):
            if value is not None and (type(value) not in (int, float) or not math.isfinite(value) or value < 0):
                raise ValueError('range_bound_must_be_finite_nonnegative')
        li, hi = raw.get('minimum_inclusive', True), raw.get('maximum_inclusive', True)
        if type(li) is not bool or type(hi) is not bool:
            raise ValueError('range_endpoint_requires_boolean')
        if low is not None and high is not None and (low > high or low == high and not (li and hi)):
            raise ValueError('empty_or_inverted_range')
        result.append({'minimum': low, 'maximum': high,
                       'minimum_inclusive': li, 'maximum_inclusive': hi})
    result.sort(key=lambda r: (float('-inf') if r['minimum'] is None else r['minimum'],
                               not r['minimum_inclusive']))
    merged = []
    for row in result:
        if merged:
            prev = merged[-1]
            high, low = prev['maximum'], row['minimum']
            overlap = high is None or low is None or low < high or (
                low == high and (prev['maximum_inclusive'] or row['minimum_inclusive']))
            if overlap:
                if high is None:
                    continue
                if row['maximum'] is None or row['maximum'] > high:
                    prev['maximum'] = row['maximum']
                    prev['maximum_inclusive'] = row['maximum_inclusive']
                elif row['maximum'] == high:
                    prev['maximum_inclusive'] |= row['maximum_inclusive']
                continue
        merged.append(dict(row))
    if len(merged) > 3:
        raise ValueError('at_most_three_disjoint_ranges')
    return merged


def contains(ranges, value):
    if type(value) not in (int, float) or not math.isfinite(value):
        return False
    return any((r['minimum'] is None or value > r['minimum'] or value == r['minimum'] and r['minimum_inclusive'])
               and (r['maximum'] is None or value < r['maximum'] or value == r['maximum'] and r['maximum_inclusive'])
               for r in normalize_ranges(ranges))


def factual_endpoints(ranges, target_values, observed_values):
    """Prefer target extrema over gap arithmetic only with equal pool membership."""
    current = normalize_ranges(ranges)
    tight = []
    for segment in current:
        values = [v for v in target_values if contains([segment], v)]
        if not values:
            return current
        tight.append({'minimum': min(values), 'maximum': max(values)})
    candidate = normalize_ranges(tight)
    if all(contains(candidate, v) == contains(current, v) for v in observed_values):
        return candidate
    return current


def range_options(target_values, observed_values, *, natural_minutes=False):
    """Fact-supported target partitions, tight and competitor-gap boundaries.

    Enumerate partitions into <=3 contiguous target-value groups. Adjacent
    observed values supply distinguishing gap bounds; absent outer neighbours
    use target extrema, so newly computed ranges always have finite bounds.
    Existing one-sided requirements are retained separately by the caller.
    No fabricated facts or arbitrary request-specific constants are used. The caller still jointly
    verifies every complete condition combination.
    """
    targets = sorted(set(target_values))
    observed = sorted(set(observed_values) | set(targets))
    if not targets or any(type(x) not in (int, float) or not math.isfinite(x) or x < 0 for x in observed):
        return []
    found = {}
    for count in range(1, min(3, len(targets)) + 1):
        for cuts in combinations(range(1, len(targets)), count - 1):
            bounds = (0, *cuts, len(targets))
            groups = []
            for a, b in zip(bounds, bounds[1:]):
                low, high = targets[a], targets[b - 1]
                below = [v for v in observed if v < low]
                above = [v for v in observed if v > high]
                if natural_minutes:
                    # Nearest half-minute boundaries outward from the target
                    # extrema, provided they keep the same candidate values.
                    lower = math.floor(low * 2) / 2
                    upper = math.ceil(high * 2) / 2
                    groups.append([{
                        'minimum': lower if not below or below[-1] < lower else low,
                        'maximum': upper if not above or upper < above[0] else high,
                    }])
                    continue
                # Tight endpoints and natural integer endpoints separating the
                # nearest observed competitor. Keep exact target coverage.
                gap_low = math.floor((below[-1] + low) / 2) + 1 if below else low
                gap_high = math.ceil((high + above[0]) / 2) - 1 if above else high
                if gap_low is not None and gap_low > low:
                    gap_low = (below[-1] + low) / 2
                if gap_high is not None and gap_high < high:
                    gap_high = (high + above[0]) / 2
                groups.append([{'minimum': low, 'maximum': high},
                               {'minimum': gap_low, 'maximum': gap_high}])
            for rows in product(*groups):
                union = normalize_ranges(list(rows)) if natural_minutes else factual_endpoints(list(rows), targets, observed)
                key = tuple(tuple(r.items()) for r in union)
                found[key] = union
    return list(found.values())
