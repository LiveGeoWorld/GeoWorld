"""Isolated target-C search experiment; not connected to formal generation.

The caller supplies the retained requirement base and the finite atom domain.
This module does not decide which original requirements may be withdrawn or
invent numeric thresholds. Every combination is evaluated jointly.
"""
from copy import deepcopy
from itertools import combinations
import json

def requirement_diff(before, after, path=""):
    """Structural audit only: never infer or choose a requirement change."""
    if isinstance(before, dict) and isinstance(after, dict):
        changes = []
        for key in sorted(set(before) | set(after)):
            child = f"{path}.{key}" if path else key
            if key not in before:
                changes.append({"path": child, "kind": "added", "after": deepcopy(after[key])})
            elif key not in after:
                changes.append({"path": child, "kind": "removed", "before": deepcopy(before[key])})
            else:
                changes.extend(requirement_diff(before[key], after[key], child))
        return changes
    return [] if before == after else [{"path": path, "kind": "modified", "before": deepcopy(before), "after": deepcopy(after)}]


def joint_check(requirements, places, routes, target_id, **kwargs):
    from .multi_entity_c1_conditions import joint_check as check
    return check(requirements, places, routes, target_id, **kwargs)


def search_target_c1(*, c0, retained_base, places, routes, target_id,
                     mandatory_atoms, optional_atoms, rng):
    """Find minimum optional cores in an explicit, caller-provided domain.

    mandatory_atoms express direction requirements. No direction is silently
    discarded. No per-atom match-set intersection substitutes for joint_check.
    """
    if not any(p.get("place_id") == target_id for p in places):
        raise ValueError("Fixed P1 absent from comparison universe")
    def signature(value):
        return json.dumps(value, sort_keys=True, ensure_ascii=False)
    base = deepcopy(retained_base)
    fixed = list(base.get("additional_constraints", []))
    for atom in mandatory_atoms:
        if atom not in fixed:
            fixed.append(deepcopy(atom))
    options = {signature(a): deepcopy(a) for a in optional_atoms if a not in fixed}
    options = [options[key] for key in sorted(options)]
    evaluations = 0
    for size in range(len(options) + 1):
        solutions = []
        for selected in combinations(options, size):
            candidate = deepcopy(base)
            candidate["additional_constraints"] = fixed + list(selected)
            proof = joint_check(candidate, places, routes, target_id)
            evaluations += 1
            if proof["valid"]:
                solutions.append((candidate, proof))
        if solutions:
            c1, proof = rng.choice(solutions)
            return {"status": "success", "c0": deepcopy(c0), "target_c1": c1,
                    "mandatory_atoms": deepcopy(mandatory_atoms), "proof": proof,
                    "minimum_optional_count": size, "minimum_solution_count": len(solutions),
                    "evaluated_combinations": evaluations,
                    "changed": c0 != c1,
                    "changes": requirement_diff(c0, c1),
                    "event_authoring_ready": False}
    return {"status": "no_unique_solution_in_supplied_domain", "evaluated_combinations": evaluations,
            "target_id": target_id, "event_authoring_ready": False}
