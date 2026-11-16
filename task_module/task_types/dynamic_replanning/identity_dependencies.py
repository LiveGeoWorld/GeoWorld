"""Identity collection shared by Dynamic sources; never a spatial projection."""


def source_identity_refs(source):
    """Collect frozen IDs without equating same-name people or guessing IDs."""
    gt = source.get("gt") or {}
    refs = set()
    if source.get("task_id"):
        refs.add(("user_request", str(source["task_id"])))
    people = list(gt.get("participants") or [])
    if isinstance((gt.get('safety_choice') or {}).get('character'), dict):
        people.append(gt['safety_choice']['character'])
    if isinstance(gt.get("character"), dict):
        people.append(gt["character"])
    for person in people:
        if isinstance(person, dict) and person.get("character_id"):
            refs.add(("participant", str(person["character_id"])))
    return refs


def identity_scope(record):
    """Return an event/protection's identity scope, independent of source type."""
    if record.get("state_field"):
        from .event_contracts import event_domain
        event_domain(record)
    scope = record.get("identity_scope") or record.get("scope") or {}
    if scope.get("type") not in {"participant", "user_request"}:
        return None
    if not scope.get("id"):
        raise ValueError("dynamic_history_identity_missing")
    return {"type": scope["type"], "id": str(scope["id"])}


def spatial_records(records):
    """Keep identity records out of both map rendering and its text legend."""
    return [row for row in records if identity_scope(row) is None]
