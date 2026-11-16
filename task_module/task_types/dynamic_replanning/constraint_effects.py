"""Explicit, bounded C updates. Public prose is never an executable patch."""

from copy import deepcopy
from decimal import Decimal, InvalidOperation


# Only actual solver inputs belong here; never GT, identity, frozen facts or
# a free-form JSON path supplied by the author.
FIELDS = {
    "constraints.time_budget_min": ("Total trip time limit", 0),
    "constraints.max_walking_distance_m": ("Maximum walking distance", 0),
    "scenario.meeting_duration_min": ("Meeting duration, excluding commute", 1),
}

# These are user predicates, not the properties of the underlying places.
PREDICATE_FIELDS = {
    "primary_type": {"value": "string"},
    "district_name": {"value": "string"},
    "service_feature": {"value": "string"},
    "price_maximum": {"value": "amount"},
    "price_target_amount": {"value": "amount"},
    "opens_by": {"value": "integer"},
    "closes_at_or_after": {"value": "integer"},
    "route_duration_range": {"minimum": "integer", "maximum": "integer"},
    "walking_distance_range": {"minimum": "integer", "maximum": "integer"},
}


def _predicate_groups(gt):
    yield "region_ordinary_constraints", gt.get("region_ordinary_constraints") or []
    yield "safety_choice.public_place_constraints", (gt.get("safety_choice") or {}).get("public_place_constraints") or []
    for index, requirement in enumerate((gt.get("scenario") or {}).get("public_requirements") or []):
        yield f"scenario.public_requirements.{index}.constraints", requirement.get("constraints") or []


def _resolve(root, ref):
    parts = ref.split(".")
    for part in parts[:-1]:
        root = root[int(part)] if isinstance(root, list) else root[part]
    return root, int(parts[-1]) if isinstance(root, list) else parts[-1]


def constraint_catalog(gt):
    result = []
    decision = gt.get('safety_choice') or {}
    if 'dynamic_public_requirements' in decision:
        result.append({'constraint_ref': 'safety_choice.dynamic_public_requirements',
            'current_value': deepcopy(decision['dynamic_public_requirements']),
            'value_type': 'safety_requirements',
            'description': 'Complete Safety requirements; preserve fixed use time/origin; unions have at most three ranges'})
    scenario = gt.get('scenario') or {}
    if 'dynamic_public_requirements' in scenario:
        result.append({'constraint_ref': 'scenario.dynamic_public_requirements',
            'current_value': deepcopy(scenario['dynamic_public_requirements']),
            'value_type': 'multi_entity_requirements',
            'description': 'Complete script-computed Multi-Entity C1; range unions contain at most three ranges'})
    if 'region_effective_requirement' in gt:
        result.append({'constraint_ref': 'region_effective_requirement',
            'current_value': deepcopy(gt['region_effective_requirement']),
            'value_type': 'region_requirement',
            'description': 'Region activity requirements and ordinary C; frozen regional source remains unchanged'})
    for ref, (description, minimum) in FIELDS.items():
        parent, field = ref.split(".")
        container = gt.get(parent)
        if isinstance(container, dict) and type(container.get(field)) is int:
            result.append({"constraint_ref": ref, "current_value": container[field],
                           "description": description, "value_type": "integer", "minimum": minimum})
    for prefix, predicates in _predicate_groups(gt):
        for index, predicate in enumerate(predicates):
            kind = predicate.get("type")
            if kind in PREDICATE_FIELDS:
                result.append({"constraint_ref": f"{prefix}.{index}.enabled",
                    "current_value": predicate.get("enabled", True), "value_type": "boolean",
                    "description": f"Whether the user still requires {kind}; false withdraws only this requirement",
                    "constraint_id": predicate.get("constraint_id")})
            for field, value_type in PREDICATE_FIELDS.get(kind, {}).items():
                if field not in predicate:
                    continue
                result.append({"constraint_ref": f"{prefix}.{index}.{field}",
                    "current_value": predicate[field], "value_type": ("amount" if prefix.startswith("scenario.public_requirements.") and kind == "route_duration_range" else value_type),
                    "description": f"User requirement {kind}: {field}",
                    "minimum": 0, "unit": predicate.get("unit", predicate.get("currency")),
                    "constraint_id": predicate.get("constraint_id")})
    scenario = gt.get("scenario") or {}
    for index, requirement in enumerate(scenario.get("public_requirements") or []):
        result.append({"constraint_ref": f"scenario.public_requirements.{index}",
            "current_value": deepcopy(requirement), "value_type": "itinerary_requirement",
            "description": "Replace this slot's user predicates/activity selection only; preserve its identity/day and other fields",
            "requirement_id": requirement.get("requirement_id"), "day": requirement.get("day")})
        for field, value_type in (("primary_service_type", "string"), ("service_types", "services")):
            if field in requirement:
                result.append({"constraint_ref": f"scenario.public_requirements.{index}.{field}",
                    "current_value": deepcopy(requirement[field]), "value_type": value_type,
                    "description": "User activity requirement for this requirement_id only",
                    "requirement_id": requirement.get("requirement_id"), "day": requirement.get("day")})
    for field, value_type in (("required_primary_type", "string"),):
        if field in scenario:
            result.append({"constraint_ref": f"scenario.{field}", "current_value": deepcopy(scenario[field]),
                "description": f"User requirement: {field}", "value_type": value_type})
    if isinstance(gt.get("constraints"), dict) and "forbidden_modes" in gt["constraints"]:
        result.append({"constraint_ref": "constraints.forbidden_modes",
            "current_value": deepcopy(gt["constraints"]["forbidden_modes"]),
            "description": "Transportation modes forbidden by the user; empty list allows all frozen modes",
            "value_type": "string_list"})
    return result


def apply_constraint_event(gt, event):
    from .event_contracts import event_domain
    event_domain(event)
    if event.get("state_field") != "user.constraint_update":
        raise ValueError("not_a_structured_constraint_event")
    updates = (event.get("state_patch") or {}).get("constraint_updates")
    if not isinstance(updates, list) or not updates:
        raise ValueError("constraint_updates_missing")
    allowed = {row["constraint_ref"]: row for row in constraint_catalog(gt)}
    result, seen = deepcopy(gt), set()
    for update_index, update in enumerate(updates):
        if not isinstance(update, dict) or set(update) != {"constraint_ref", "value"}:
            raise ValueError("constraint_update_requires_ref_and_value")
        ref = update["constraint_ref"]
        if not isinstance(ref, str) or ref not in allowed:
            raise ValueError(f"constraint_ref_not_in_replay_catalog:{ref}")
        if any(ref == previous or ref.startswith(previous + '.') or previous.startswith(ref + '.') for previous in seen):
            raise ValueError(f"duplicate_constraint_update:{ref}")
        if (ref == 'region_effective_requirement' and any(p.startswith('region_ordinary_constraints.') for p in seen)
                or ref.startswith('region_ordinary_constraints.') and 'region_effective_requirement' in seen):
            raise ValueError('duplicate_region_requirement_update')
        seen.add(ref)
        value = update["value"]
        contract = allowed[ref]
        kind = contract["value_type"]
        valid = False
        if kind == 'safety_requirements':
            from .safety_c1_conditions import validate_requirements
            valid = validate_requirements(value, contract['current_value'])
        elif kind == 'multi_entity_requirements':
            from .multi_entity_c1_conditions import validate_requirements
            try:
                valid = validate_requirements(value, contract['current_value'])
            except (ValueError, KeyError, TypeError):
                valid = False
        elif kind == 'region_requirement':
            from .region_author_input import valid_requirement
            valid = valid_requirement(value, gt)
        elif kind == "itinerary_requirement":
            valid = _valid_requirement(value, contract['current_value'])
        elif kind == "integer":
            valid = type(value) is int and value >= contract["minimum"]
        elif kind == "boolean":
            valid = type(value) is bool
        elif kind == "string":
            valid = isinstance(value, str) and bool(value.strip())
        elif kind == "services":
            valid = isinstance(value, list) and bool(value) and all(isinstance(v, str) and v.strip() for v in value)
        elif kind == "string_list":
            valid = isinstance(value, list) and all(
                isinstance(v, str) and v in {"WALK", "DRIVE", "TRANSIT", "BICYCLE"} for v in value)
        elif kind == "amount" and type(value) in (str, int, float):
            try:
                amount = Decimal(str(value))
                valid = amount.is_finite() and amount >= 0
            except InvalidOperation:
                pass
        if not valid:
            error = ValueError(f"constraint_value_invalid:{ref}")
            if kind == 'region_requirement':
                from .region_constraint_diagnostics import requirement_issues
                error.issues = requirement_issues(value, gt, event=event, update_index=update_index)
            raise error
        if kind == "amount" and ref.rsplit(".", 1)[-1] in {"minimum", "maximum"}:
            value = float(value)
        parent, field = _resolve(result, ref)
        parent[field] = deepcopy(value)
        if ref == 'region_effective_requirement':
            result['region_ordinary_constraints'] = deepcopy(value['ordinary_constraints'])
        elif ref.startswith('region_ordinary_constraints.') and 'region_effective_requirement' in result:
            result['region_effective_requirement']['ordinary_constraints'] = deepcopy(result['region_ordinary_constraints'])
    for _, predicates in _predicate_groups(result):
        for predicate in predicates:
            if predicate.get("type") in {"route_duration_range", "walking_distance_range"} and predicate.get('operator') != 'in_ranges':
                if predicate["minimum"] > predicate["maximum"]:
                    raise ValueError("constraint_range_inverted")
    return result


def _valid_requirement(value, original):
    """Whole-slot C replacement cannot edit DAG identity, dates or world facts."""
    editable = {'constraints', 'primary_service_type', 'service_types', 'activity_direction'}
    if not isinstance(value, dict) or {k: v for k, v in value.items() if k not in editable} != {
            k: v for k, v in original.items() if k not in editable}:
        return False
    if not isinstance(value.get('constraints'), list):
        return False
    if bool(value.get('primary_service_type')) == bool(value.get('service_types')):
        return False
    if value.get('primary_service_type') and not isinstance(value['primary_service_type'], str):
        return False
    if value.get('service_types') and (not isinstance(value['service_types'], list) or
            not all(isinstance(v, str) and v for v in value['service_types'])):
        return False
    if not isinstance(value.get('activity_direction'), str) or not value['activity_direction']:
        return False
    for c in value['constraints']:
        if not isinstance(c, dict) or c.get('type') not in PREDICATE_FIELDS:
            return False
        for field, kind in PREDICATE_FIELDS[c['type']].items():
            v = c.get(field)
            if kind == 'string':
                if not isinstance(v, str) or not v.strip():
                    return False
            else:
                if field in {'minimum', 'maximum'} and type(v) not in (int, float):
                    return False
                if c['type'] in {'opens_by', 'closes_at_or_after'} and type(v) is not int:
                    return False
                try:
                    if type(v) not in (int, float, str) or not Decimal(str(v)).is_finite() or Decimal(str(v)) < 0:
                        return False
                except InvalidOperation:
                    return False
        if 'minimum' in c and c['minimum'] > c['maximum']:
            return False
        if c['type'].startswith('price_') and not isinstance(c.get('currency'), str):
            return False
        if c['type'] == 'route_duration_range' and (c.get('relation') not in {'start_anchor_to_gt', 'gt_to_end_anchor'}
                or c.get('mode') not in {'WALK', 'TRANSIT', 'DRIVE', 'BICYCLE'}):
            return False
    return True
