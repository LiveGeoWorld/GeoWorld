"""Field diagnostics for rejected Region updates; does not decide validity."""
from copy import deepcopy
from decimal import Decimal, InvalidOperation


def requirement_issues(value, gt, *, event, update_index):
    from .constraint_effects import PREDICATE_FIELDS
    from .region_author_input import initial_requirement
    from .region_distance_preference import TYPE
    base = f'state_patch.constraint_updates[{update_index}].value'
    issues = []

    def add(path, code, actual, expected):
        issues.append({'level': 'event', 'event_ref': event.get('event_id'),
            'constraint_ref': 'region_effective_requirement',
            'field_path': base + path, 'code': code, 'actual': deepcopy(actual),
            'expected': expected, 'stage': 'constraint_replay',
            'message': 'Repair the identified field; this schema error does not require a different condition or event story. Return the complete chain.',
            'not_run': ['final_gt', 'history_commit']})

    def keys(obj, required, allowed, path):
        for k in sorted(required - set(obj)):
            add(path + '.' + k, 'missing_field', None, f'Required field: {k}')
        for k in sorted(set(obj) - allowed):
            add(path + '.' + k, 'unexpected_field', obj[k], 'Allowed fields: ' + ', '.join(sorted(allowed)))

    def number(v):
        try:
            return type(v) in (str, int, float) and Decimal(str(v)).is_finite() and Decimal(str(v)) >= 0
        except InvalidOperation:
            return False

    if not isinstance(value, dict):
        add('', 'invalid_type', value, 'Object containing activity_intent and ordinary_constraints')
        return issues
    keys(value, {'activity_intent', 'ordinary_constraints'},
         {'activity_intent', 'ordinary_constraints', 'regional_applicability'}, '')
    from .region_author_input import applicability_errors
    for path, code, actual, expected in applicability_errors(value, gt):
        add('.' + path, code, actual, expected)
    original = initial_requirement(gt)
    intent = value.get('activity_intent')
    if not isinstance(intent, dict):
        add('.activity_intent', 'invalid_type', intent, 'Activity requirement object')
    elif original:
        field = 'source_backed_place_requirements'
        for k in sorted((set(intent) | set(original['activity_intent'])) - {field}):
            expected = original['activity_intent'].get(k)
            if (k in intent) != (k in original['activity_intent']) or intent.get(k) != expected:
                add('.activity_intent.' + k, 'frozen_field_changed', intent.get(k), expected)
        phrases = intent.get(field)
        if not isinstance(phrases, list) or not all(isinstance(p, str) and p for p in phrases):
            add('.activity_intent.' + field, 'invalid_value', phrases, 'List of nonempty source-backed strings; empty when withdrawn')
    rows = value.get('ordinary_constraints')
    if not isinstance(rows, list):
        add('.ordinary_constraints', 'invalid_type', rows, 'List of constraint objects')
        return issues
    standard = {'constraint_id', 'type', 'operator', 'value', 'unit', 'minimum', 'maximum',
                'actual_value', 'transportation_mode', 'origin_relation', 'enabled', 'duration_basis'}
    for i, row in enumerate(rows):
        path = f'.ordinary_constraints[{i}]'
        if not isinstance(row, dict):
            add(path, 'invalid_type', row, 'Constraint object')
            continue
        kind = row.get('type')
        if kind == TYPE:
            required = {'type', 'operator', 'target', 'unit', 'transportation_mode', 'origin_relation'}
            allowed = required | {'constraint_id', 'enabled', 'minimum', 'maximum', 'minimum_inclusive', 'maximum_inclusive'}
            keys(row, required, allowed, path)
            if 'value' in row and 'target' not in row:
                for issue in issues:
                    if issue['field_path'] in {base + path + '.value', base + path + '.target'}:
                        issue['expected'] = 'Use numeric target (meters) for walking_distance_preference, not value; the outer constraint update still uses value for the complete requirement.'
            for k, expected in {'operator': 'closest_to', 'unit': 'meter', 'transportation_mode': 'WALK',
                                'origin_relation': 'starting_place_to_target'}.items():
                if k in row and row[k] != expected:
                    add(path + '.' + k, 'invalid_enum', row[k], expected)
            for k in ('target', 'minimum', 'maximum'):
                if k in row and (type(row[k]) not in (int, float) or not number(row[k])):
                    add(path + '.' + k, 'invalid_value', row[k], 'Finite nonnegative JSON number in meters')
            for k in ('minimum', 'maximum'):
                flag = k + '_inclusive'
                if (k in row) != (flag in row):
                    missing = flag if k in row else k
                    add(path + '.' + missing, 'missing_paired_field', None, f'{k} and {flag} must appear together; omit both if not requested')
            for k in ('minimum_inclusive', 'maximum_inclusive', 'enabled'):
                if k in row and type(row[k]) is not bool:
                    add(path + '.' + k, 'invalid_type', row[k], 'JSON boolean')
        else:
            keys(row, {'type'}, standard, path)
            if kind not in PREDICATE_FIELDS:
                add(path + '.type', 'unsupported_type', kind, sorted([*PREDICATE_FIELDS, TYPE]))
                continue
            for k, value_type in PREDICATE_FIELDS[kind].items():
                if k not in row:
                    add(path + '.' + k, 'missing_field', None, value_type)
                elif (kind == 'route_duration_range' and row.get('duration_basis') == 'exact_seconds'
                      and k in {'minimum', 'maximum'} and row[k] is None):
                    continue
                elif not (isinstance(row[k], str) and row[k].strip() if value_type == 'string' else number(row[k])):
                    add(path + '.' + k, 'invalid_value', row[k], value_type)
        if all(k in row and number(row[k]) for k in ('minimum', 'maximum')):
            if Decimal(str(row['minimum'])) > Decimal(str(row['maximum'])):
                add(path, 'inverted_range', {k: row[k] for k in ('minimum', 'maximum')}, 'minimum <= maximum')
    if not issues:
        add('', 'requirement_validation_failed', value,
            'The complete Region requirement failed existing validation; no more specific field cause was established')
    return issues
