"""Script diagnostics for the current proposal; never disclose old stories."""

from copy import deepcopy


def conflict_feedback(new, old, events, coloring):
    from shapely.geometry import mapping
    from task_module.task_types.safety_planning.occupancy import geometry
    ref = new.get("event_id") or new.get("ref")
    index = next((i for i, event in enumerate(events) if event.get("event_id") == ref), None)
    result = {"event_index": index, "event_ref": ref,
        "current_scope": deepcopy(new.get("scope") or new.get("route_scope")),
        "activation_time": new.get("activation_time"), "end_time": new.get("end_time"),
        "coloring_labels": [f"P{i + 1}" for i, row in enumerate(coloring)
                            if row.get("ref") == old.get("ref") and row.get("owner_task_id") == old.get("owner_task_id")],
        "relation": "intersects", "avoidance_rule": "avoid_current_window_coloring"}
    if new.get("geometry") and old.get("geometry"):
        result.update(current_geometry=deepcopy(new["geometry"]),
                      intersection_geometry=mapping(geometry(new["geometry"]).intersection(geometry(old["geometry"]))))
    else:
        result["relation"] = "identity_time_overlap"
    return result


def chain_issue(reason, stage):
    return {"level": "chain", "code": reason, "stage": stage,
            "message": "The current chain failed this check; no single event is proven responsible."}


def solver_failure(reason, *, expected, actual, effective_inputs):
    """Report observed solver evidence without inferring a causal explanation."""
    return {"valid": False, "reason": reason, "failure_stage": "fixed_p1_verification",
        "issues": [{**chain_issue(reason, "fixed_p1_verification"),
            "expected": deepcopy(expected), "actual": deepcopy(actual),
            "effective_inputs": deepcopy(effective_inputs),
            "not_run": ["history_commit"]}]}


def protection_failure(error, uses, declaration):
    from .multi_entity_protection import public_declaration_requirements
    reason = f"dynamic_protection_declaration_invalid:{error}"
    return {"valid": False, "reason": reason, "issues": [{
        "level": "chain", "code": reason, "field_path": "gt_protection",
        "actual": deepcopy(declaration),
        **({"effective_protection_requirements": public_declaration_requirements(uses)} if uses is not None else {}),
        "message": ("These requirements were computed after replay; replace the pre-event preview with them."
                    if uses is not None else "Resource grounding failed; no replacement protection requirements were proven."),
        "not_run": ["history_commit"]}]}
