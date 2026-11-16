"""Temporary merchant opening, projected without changing frozen facts."""
from datetime import datetime, timedelta

from shared.event_time import event_active_at


def is_opening(event):
    return (event.get('app') == 'LocalServiceApp'
            and event.get('state_field') == 'service.open_status'
            and (event.get('state_patch') or {}).get('open_status') == 'open')


def validate_opening(event):
    patch, scope = event.get('state_patch') or {}, event.get('scope') or {}
    if (not is_opening(event) or patch.get('availability') != 'available'
            or scope.get('type') != 'service' or not scope.get('id')
            or not event.get('activation_time') or not event.get('end_time')):
        raise ValueError('temporary_opening_requires_service_available_and_absolute_start_end')
    start = datetime.fromisoformat(event['activation_time'].replace('Z', '+00:00'))
    end = datetime.fromisoformat(event['end_time'].replace('Z', '+00:00'))
    if start.tzinfo is None or end.tzinfo is None or end <= start:
        raise ValueError('temporary_opening_invalid_window')
    return start, end


def open_at(place, events, when, baseline):
    for event in events:
        if is_opening(event):
            validate_opening(event)
            if (event['scope']['id'] == place.get('place_id')
                    and event_active_at(event, when)):
                return True
    return baseline


def opening_windows(place_id, windows, events, day_zero):
    """Union additional opening with baseline; other hazards remain independent."""
    result = list(windows)
    for event in events:
        if not is_opening(event):
            continue
        start, end = validate_opening(event)
        if event['scope']['id'] != place_id:
            continue
        a = max(0, (start - day_zero).total_seconds())
        b = min(86400, (end - day_zero).total_seconds())
        if a < b:
            result.append((a, b))
    merged = []
    for start, end in sorted(result):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return merged
