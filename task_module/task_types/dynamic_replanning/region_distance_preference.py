"""Region-only proximity preference with optional explicitly requested bounds."""
from decimal import Decimal, InvalidOperation

TYPE = 'walking_distance_preference'


def valid(row):
    required = {'type', 'operator', 'target', 'unit', 'transportation_mode', 'origin_relation'}
    optional = {'minimum', 'maximum', 'minimum_inclusive', 'maximum_inclusive',
                'constraint_id', 'enabled'}
    if not required.issubset(row) or set(row) - required - optional:
        return False
    if (row['operator'] != 'closest_to' or row['unit'] != 'meter'
            or row['transportation_mode'] != 'WALK'
            or row['origin_relation'] != 'starting_place_to_target'):
        return False
    for bound in ('minimum', 'maximum'):
        inclusive = bound + '_inclusive'
        if (bound in row) != (inclusive in row):
            return False
        if inclusive in row and type(row[inclusive]) is not bool:
            return False
    if 'enabled' in row and type(row['enabled']) is not bool:
        return False
    try:
        keys = [k for k in ('target', 'minimum', 'maximum') if k in row]
        if any(type(row[k]) not in (int, float) for k in keys):
            return False
        numbers = {k: Decimal(str(row[k])) for k in keys}
        return (all(n.is_finite() and n >= 0 for n in numbers.values())
                and (not {'minimum', 'maximum'}.issubset(numbers)
                     or numbers['minimum'] <= numbers['maximum']))
    except InvalidOperation:
        return False


def route_index_for(source):
    from task_module.task_types.region_aware.generator import _stage3_route_index
    from .source_route_effects import frozen_routes
    rows = source.get('_effective_route_rows')
    if rows is None:
        rows = frozen_routes(source)
    return _stage3_route_index({'cache': rows})


def distance(place, character, route_index):
    from task_module.task_types.region_aware.generator import _stage3_route_for
    entry = _stage3_route_for(route_index, character, place, 'WALK')
    route = (entry or {}).get('route') or {}
    value = route.get('distance_m')
    if route.get('available') is False or type(value) not in (int, float):
        return None
    number = Decimal(str(value))
    return number if number.is_finite() and number >= 0 else None


def within(value, row):
    if value is None:
        return False
    if 'minimum' in row:
        lower = Decimal(str(row['minimum']))
        if not (value >= lower if row['minimum_inclusive'] else value > lower):
            return False
    if 'maximum' in row:
        upper = Decimal(str(row['maximum']))
        if not (value <= upper if row['maximum_inclusive'] else value < upper):
            return False
    return True


def rank_places(source, places, *, route_index=None):
    """Call AFTER all hard C, activity, availability and reachability filters.

    No target identity enters this calculation. Equal scores remain tied and
    are reported to the existing fixed-P1 uniqueness check, never broken by ID.
    """
    gt = source.get('gt') or {}
    preferences = [c for c in gt.get('region_ordinary_constraints') or []
                   if c.get('enabled', True) and c.get('type') == TYPE]
    if not preferences:
        return list(places), None
    if len(preferences) != 1 or not valid(preferences[0]):
        raise ValueError('region_distance_preference_contract_invalid')
    row = preferences[0]
    if route_index is None:
        route_index = route_index_for(source)
    evidence, scored = [], []
    target = Decimal(str(row['target']))
    for place in places:
        value = distance(place, gt.get('character') or {}, route_index)
        eligible = within(value, row)
        score = abs(value - target) if eligible else None
        evidence.append({'place_id': place['place_id'],
                         'distance_m': float(value) if value is not None else None,
                         'within_bounds': eligible,
                         'difference_m': float(score) if score is not None else None})
        if score is not None:
            scored.append((score, place))
    best = min((score for score, _ in scored), default=None)
    winners = [p for score, p in scored if score == best]
    return winners, {'preference': dict(row), 'candidates': evidence,
                     'winning_place_ids': sorted(p['place_id'] for p in winners)}
