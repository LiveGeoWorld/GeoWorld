"""Dynamic-only risk removal, grounded in the original observation scope."""

from copy import deepcopy


def remaining_risks(gt, events):
    """Remove only matching owned risks; never mutate frozen evidence.

    Scope IDs here identify the same source-bound observation, not a claim
    that differently named spatial areas are disjoint. Cross-scope coverage
    needs separate geometry evidence and is deliberately not guessed.
    """
    remaining = deepcopy(gt.get("risk_evidence") or [])
    case = gt.get("safety_risk_case") or {}
    for event in events:
        if "effects" in event:
            continue  # Explicit spatial effects are projected separately, not risk-clear patches.
        field = event.get("state_field")
        if field not in {"weather.alert_status", "city_news.risk_status"}:
            continue
        owner, clear_field = (("WeatherApp", "condition") if field == "weather.alert_status"
                              else ("CityNewsApp", "risk_status"))
        patch = event.get("state_patch") or {}
        if event.get("app") != owner or patch.get(clear_field) != "clear":
            raise ValueError("invalid_risk_clear_effect")
        scope = event.get("scope") or {}
        if not scope.get("type") or not scope.get("id"):
            raise ValueError("safety_risk_clear_scope_unresolved")
        matches = []
        for index, card in enumerate(remaining):
            contract = card.get("observation_contract") or {}
            app = (card.get("observable_via") or {}).get("app") or contract.get("app")
            if not app:
                raise ValueError("safety_risk_evidence_owner_unresolved")
            if app != owner:
                continue
            same_case = (case.get("app") == app and
                         (not card.get("risk_case_id") or card["risk_case_id"] == case.get("risk_case_id")))
            arguments = contract.get("arguments") or {}
            bound_scope = card.get("scope")
            if not bound_scope:
                for key, kind in (("district_id", "district"), ("place_id", "place"),
                                  ("service_id", "service")):
                    if arguments.get(key):
                        bound_scope = {"type": kind, "id": arguments[key]}
                        break
            if not bound_scope and same_case:
                # Older snapshots have one risk case and retain this binding
                # on its observation contract/fact anchors rather than cards.
                args = (case.get("observation_contract") or {}).get("arguments") or {}
                district = args.get("district_id") or (case.get("fact_anchors") or {}).get("district_id")
                if district:
                    bound_scope = {"type": "district", "id": district}
            if not bound_scope or not bound_scope.get("id"):
                raise ValueError("safety_risk_evidence_scope_unresolved")
            if scope["type"] != bound_scope.get("type"):
                raise ValueError("safety_risk_clear_cross_scope_unresolved")
            if scope["id"] != bound_scope["id"]:
                continue
            variant = (contract.get("response_match") or {}).get("value") or card.get("value")
            if patch.get("risk_variant") and patch["risk_variant"] != variant:
                continue
            matches.append((index, variant))
        if not patch.get("risk_variant") and len({str(value) for _, value in matches}) > 1:
            raise ValueError("safety_risk_clear_variant_unresolved")
        removed = {index for index, _ in matches}
        remaining = [card for index, card in enumerate(remaining) if index not in removed]
    return remaining


def effective_safety_state(gt, events):
    """Keep original hazards and append only proven target-unavailability facts."""
    from .transition_builder import _replay_service_unavailability
    evidence = remaining_risks(gt, events)
    unavailable = []
    target_id = (gt.get("risky_target") or {}).get("place_id")
    for event in events:
        if event.get("state_field") != "service.open_status" and "effects" not in event:
            continue
        affected = _replay_service_unavailability([event])
        for place_id in affected:
            if place_id not in unavailable:
                unavailable.append(place_id)
        if target_id in affected:
            evidence.append({"field": "availability", "value": "unavailable",
                "scope": {"type": "service", "id": target_id},
                "source_event_id": event.get("event_id"),
                "observable_via": deepcopy((event.get("observability") or {}).get("public_observation_path") or {})})
    return evidence, unavailable
