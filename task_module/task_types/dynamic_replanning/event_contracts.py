"""App ownership and identity/spatial classification shared by all sources."""


EFFECT_OWNERS = {
    "user.constraint_update": ("MessagingApp", "get_user_messages"),
    "user.time_budget_min": ("MessagingApp", "get_user_messages"),
    "participant.dietary": ("MessagingApp", "get_contact"),
    "service.open_status": ("LocalServiceApp", "get_service_detail"),
    "traffic.delay_minutes": ("CityNewsApp", "get_info"),
    "transit.operation_status": ("CityNewsApp", "get_info"),
    "weather.alert_status": ("WeatherApp", "get_alerts"),
    "city_news.risk_status": ("CityNewsApp", "get_info"),
}

IDENTITY_EFFECT_SCOPES = {
    "user.constraint_update": "user_request",
    "user.time_budget_min": "user_request",
    "participant.dietary": "participant",
}


def event_domain(event):
    """Validate ownership/scope before dispatch, never inspect task_type.

    Spatial geometry grounding is a later check; a spatial label is not a
    claim that geometry exists or that a candidate is affected.
    """
    field = event.get("state_field")
    owner = EFFECT_OWNERS.get(field)
    if owner is None:
        raise ValueError(f"unsupported_dynamic_effect:{field}")
    if event.get("app") != owner[0]:
        raise ValueError("event_agent_effect_owner_mismatch")
    scope = event.get("scope")
    if not isinstance(scope, dict) or not scope.get("id") or not scope.get("type"):
        raise ValueError("dynamic_event_scope_missing")
    identity_type = IDENTITY_EFFECT_SCOPES.get(field)
    if identity_type:
        if scope["type"] != identity_type:
            raise ValueError(f"dynamic_identity_effect_scope_mismatch:scope.type must be {identity_type}")
        return "identity"
    if scope["type"] in {"participant", "user_request"}:
        raise ValueError("dynamic_spatial_effect_scope_mismatch")
    return "spatial"
