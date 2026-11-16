"""Compile private Agent declarations against script-verified resource uses.

The evidence input belongs to the replay/solver adapter, never to the Agent.
No declaration is allowed to add a resource, choose a clock or supply geometry.
Static Safety is reused read-only for deterministic POI-centred circles.
"""

from copy import deepcopy

from .date_validation import _window
from task_module.task_types.safety_planning.event_bundle import circle_anchor
from task_module.task_types.safety_planning.occupancy import geometry


def compile_declaration(declaration, *, verified_uses, world_binding, owner_task_id):
    """Return occupancy rows; this function never writes a shared ledger.

    verified_uses is a list of script-owned records with a unique use_ref,
    dependency_kind, source_ref, task_time OR active_window. Places contain a
    frozen location; routes contain source-backed geometry. Repeated POIs in
    different itinerary slots have different use_refs and retain slot_id.
    """
    if not world_binding or not owner_task_id:
        raise ValueError("protection_evidence_binding_missing")
    if not isinstance(verified_uses, list):
        raise ValueError("protection_verified_uses_unavailable")
    evidence = {}
    for use in verified_uses:
        if not isinstance(use, dict) or not use.get("use_ref") or use["use_ref"] in evidence:
            raise ValueError("protection_evidence_use_identity_invalid")
        if use.get("dependency_kind") not in {"place", "route"} or not use.get("source_ref"):
            raise ValueError("protection_evidence_source_invalid")
        if use.get("world_binding") != world_binding:
            raise ValueError("protection_evidence_world_mismatch")
        _window(use)
        evidence[use["use_ref"]] = use
    if not isinstance(declaration, dict) or set(declaration) != {"uses"}:
        raise ValueError("gt_protection_requires_uses")
    proposals = declaration["uses"]
    if not isinstance(proposals, list) or any(not isinstance(row, dict) for row in proposals):
        raise ValueError("gt_protection_uses_invalid")
    ids = [row.get("use_ref") for row in proposals]
    if any(not isinstance(ref, str) for ref in ids) or len(set(ids)) != len(ids) or set(ids) != set(evidence):
        raise ValueError("gt_protection_must_cover_exact_verified_uses")
    result = []
    for proposal in proposals:
        use = evidence[proposal["use_ref"]]
        clock = "task_time" if use.get("task_time") else "active_window"
        scope_key = "place_scope" if use["dependency_kind"] == "place" else "route_ref"
        if set(proposal) != {"use_ref", clock, scope_key}:
            raise ValueError("gt_protection_declaration_fields_invalid")
        if _window(proposal) != _window(use):
            raise ValueError("gt_protection_use_time_mismatch")
        row = {"ref": use["use_ref"], "owner_task_id": owner_task_id,
               "world_binding": world_binding, "dependency_kind": use["dependency_kind"],
               "source_refs": [use["source_ref"]], clock: deepcopy(use[clock])}
        for key in ("slot_id", "decision_phase", "locked"):
            if key in use:
                row[key] = deepcopy(use[key])
        if scope_key == "place_scope":
            scope = proposal[scope_key]
            if not isinstance(scope, dict) or scope.get("center_ref") != use["source_ref"]:
                raise ValueError("gt_protection_place_source_mismatch")
            location = use.get("location") or {}
            # Validate geographic coordinates with the same geometry reader
            # before passing them to Safety's geodesic circle implementation.
            geometry({"type": "Point", "coordinates": [location.get("lng"), location.get("lat")]})
            anchor = circle_anchor(scope, use["use_ref"], {
                "place_evidence": [{"source_refs": [use["source_ref"]], "location": location}]
            }, {use["source_ref"]: {"public_scope": {"location": deepcopy(location)}}})
            row["geometry"] = anchor["geometry"]
            row["simulation"] = anchor["simulation"]
        else:
            if proposal[scope_key] != use["source_ref"]:
                raise ValueError("gt_protection_route_source_mismatch")
            geometry(use.get("geometry"))
            row["geometry"] = deepcopy(use["geometry"])
        result.append(row)
    return result


def verify_after_replay(transition, declaration, *, verified_uses, world_binding, owner_task_id):
    """A failed GT never triggers protection compilation or gains reservations."""
    if not transition.get("valid"):
        return deepcopy(transition)
    if not (transition.get("forward_verification") or {}).get("matches_fixed_p1"):
        raise ValueError("protection_requires_verified_fixed_gt")
    rows = compile_declaration(declaration, verified_uses=verified_uses,
                               world_binding=world_binding, owner_task_id=owner_task_id)
    return {**deepcopy(transition), "gt_protection": deepcopy(declaration),
            "compiled_gt_protection": rows}
