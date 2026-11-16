"""Replay person-owned effects without changing frozen source facts."""

from copy import deepcopy
from datetime import datetime


def requirement_application(event):
    """Validate explicit task-use scope, distinct from message occurrence."""
    application = (event.get("state_patch") or {}).get("requirement_application")
    if application is None:
        return None
    if not isinstance(application, dict):
        raise ValueError("invalid_requirement_application")
    slots = application.get("slot_ids")
    if (not isinstance(slots, list) or not slots
            or any(not isinstance(slot, str) or not slot for slot in slots)
            or len(set(slots)) != len(slots)):
        raise ValueError("invalid_requirement_application_slots")
    try:
        start = datetime.fromisoformat(application["start_time"].replace("Z", "+00:00"))
        end = datetime.fromisoformat(application["end_time"].replace("Z", "+00:00"))
        if start.tzinfo is None or end.tzinfo is None or end <= start:
            raise ValueError()
    except (KeyError, TypeError, AttributeError, ValueError):
        raise ValueError("invalid_requirement_application_time") from None
    return deepcopy(application)


def people_for_use(people, events, *, slot_id, use_time):
    """Replay from the frozen person for one use, never carry slot state forward."""
    result = deepcopy(people)
    for event in sorted(events, key=lambda row: datetime.fromisoformat(
            row["activation_time"].replace("Z", "+00:00"))):
        application = requirement_application(event)
        if application is None:
            raise ValueError("person_requirement_application_missing")
        if slot_id not in application["slot_ids"]:
            continue
        start = datetime.fromisoformat(application["start_time"].replace("Z", "+00:00"))
        end = datetime.fromisoformat(application["end_time"].replace("Z", "+00:00"))
        if not start <= use_time < end:
            continue
        occurred = datetime.fromisoformat(event["activation_time"].replace("Z", "+00:00"))
        if occurred.tzinfo is None or occurred >= use_time:
            raise ValueError("person_requirement_not_before_use")
        local = deepcopy(event)
        local["state_patch"].pop("requirement_application")
        result = apply_person_event(result, local)
    return result


def apply_person_event(people, event):
    """Apply the existing dietary event contract, independent of task family."""
    if requirement_application(event) is not None:
        raise ValueError("scoped_person_requirement_needs_use_context")
    scope = event.get("scope") or {}
    updates = (event.get("state_patch") or {}).get("participant_updates")
    if (event.get("app") != "MessagingApp" or event.get("state_field") != "participant.dietary"
            or scope.get("type") != "participant" or not scope.get("id")
            or not isinstance(updates, list) or len(updates) != 1
            or not isinstance(updates[0], dict)
            or set(updates[0]) != {"character_id", "dietary"}
            or str(updates[0]["character_id"]) != str(scope["id"])
            or not isinstance(updates[0]["dietary"], str)):
        raise ValueError("invalid_participant_effect")
    result = deepcopy(people)
    matches = [person for person in result if str(person.get("character_id") or "") == str(scope["id"])]
    if not matches:
        raise ValueError("participant_effect_identity_not_in_source")
    for person in matches:
        person["dietary"] = updates[0]["dietary"]
    return result


def source_people(gt):
    people = list(gt.get("participants") or [])
    character = gt.get("character") or (gt.get('safety_choice') or {}).get('character')
    if isinstance(character, dict) and character.get("character_id"):
        people.append(character)
    return deepcopy(people)


def dietary_places(people, places):
    """Reuse the existing explicit dietary_options membership contract.

    Do not infer dietary support from a name, service category or missing
    field. Unknown frozen facts are not proof that a place fails a requirement.
    """
    required = {str(person.get("dietary") or "") for person in people} - {"", "none", "regular"}
    if not required:
        return deepcopy(places)
    result = []
    for place in places:
        options = place.get("dietary_options")
        if not isinstance(options, list):
            raise ValueError(f"dynamic_dietary_fact_unresolved:{place.get('place_id')}")
        if required <= {str(value) for value in options}:
            result.append(deepcopy(place))
    return result
