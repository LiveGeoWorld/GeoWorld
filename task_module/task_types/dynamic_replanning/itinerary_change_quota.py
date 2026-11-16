"""Confirmed activity replacement proportions; integer half-up rounding."""

PERCENTAGES = {'low': 40, 'medium': 60, 'high': 80}


def activity_change_quota(slot_ids, complexity):
    ids = list(dict.fromkeys(slot_ids))
    percentage = PERCENTAGES[complexity]
    count = max(1, (len(ids) * percentage + 50) // 100) if ids else 0
    return {'eligible_activity_count': len(ids), 'replacement_percentage': percentage,
            'required_changed_activity_count': count, 'rounding': 'nearest_half_up'}


def selection_errors(value, slot_ids, quota):
    rows = value.get('slot_changes') if isinstance(value, dict) else None
    if not isinstance(rows, list):
        return ['slot_changes must be an array']
    ids = [r.get('slot_id') if isinstance(r, dict) else None for r in rows]
    allowed = set(slot_ids)
    if any(not isinstance(s, str) or s not in allowed for s in ids):
        return ['Use only supplied activity slot ids']
    if len(set(ids)) != len(ids):
        return ['Each activity slot may appear only once']
    expected = quota['required_changed_activity_count']
    return [] if len(ids) == expected else [f'Select exactly {expected} distinct activities; received {len(ids)}']
