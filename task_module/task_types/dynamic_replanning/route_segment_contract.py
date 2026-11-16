"""New author output checks only; stored legacy events keep their reader contract."""


def validate_new_route_event(event):
    if (event.get('scope') or {}).get('type') != 'route_operation':
        raise ValueError('dynamic_route_segment_scope_type_required')
    definition = event.get('spatial_scope') or {}
    indices = definition.get('step_indices')
    if (definition.get('kind') != 'route_segment' or 'route_id' in definition
            or 'step_index' in definition or not isinstance(indices, list) or not indices
            or any(type(i) is not int or i < 0 for i in indices)):
        raise ValueError('dynamic_route_segment_indices_required')
    if indices != list(range(indices[0], indices[0] + len(indices))):
        raise ValueError('dynamic_route_segment_indices_not_consecutive')
    route_scope = event.get('route_scope') or {}
    if not all(route_scope.get(k) for k in ('origin_place_id', 'dest_place_id', 'mode')):
        raise ValueError('dynamic_route_segment_route_identity_missing')
    if not event.get('end_time'):
        raise ValueError('dynamic_route_segment_end_time_missing')
    effects = event.get('effects')
    if not isinstance(effects, list) or not effects:
        raise ValueError('dynamic_route_segment_effects_missing')
    if any(not isinstance(effect, dict) for effect in effects):
        raise ValueError('dynamic_route_segment_effect_invalid')
    for effect in effects:
        where = effect.get('where')
        if not isinstance(where, list) or any(not isinstance(c, dict)
                or set(c) != {'field', 'equals'} or not isinstance(c['field'], str)
                or not c['field'].strip() for c in where):
            raise ValueError('dynamic_explicit_effect_conditions_invalid:effects[].where must be a list of {field,equals}')
        if effect.get('kind') == 'delay' and effect.get('transportation_mode') != route_scope['mode']:
            raise ValueError('dynamic_route_segment_delay_effect_mismatch')
    patch = event.get('state_patch') or {}
    field = event.get('state_field')
    if field == 'traffic.delay_minutes':
        amount = patch.get('delay_minutes')
        if (type(amount) is not int or amount <= 0 or len(effects) != 1
                or effects[0].get('kind') != 'delay'
                or effects[0].get('delay_minutes') != amount
                or effects[0].get('transportation_mode') != route_scope['mode']):
            raise ValueError('dynamic_route_segment_delay_effect_mismatch')
    if field == 'transit.operation_status' and (
            patch.get('operational_status') != 'unavailable'
            or len(effects) != 1 or effects[0].get('kind') != 'unavailable'):
        raise ValueError('dynamic_route_segment_unavailable_effect_mismatch')
