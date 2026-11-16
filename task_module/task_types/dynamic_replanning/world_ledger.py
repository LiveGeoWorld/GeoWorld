"""Persistent city event ledger for the Dynamic Replanning overlay.

The ledger is build-stage only.  It merges task-local event candidates into one
city timeline, reuses identical facts, rejects conflicting writes, and keeps a
causal DAG that can be replayed by the test runtime.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from pathlib import Path
from typing import Any

from shared.io import read_json, write_json


LEDGER_SCHEMA = "geoword.dynamic_ledger.v2"


class CityEventLedger:
    def __init__(self, path: str | Path, city_id: str):
        self.path = Path(path)
        self.city_id = city_id
        self.events: list[dict[str, Any]] = []
        self.protections: list[dict[str, Any]] = []
        self._load()

    def relevant_events(self, episode_start: str, scope_refs: set[tuple[str, str]],
                        horizon_min: int) -> list[dict[str, Any]]:
        """Return local events occurring in or still effective at the window."""
        start = _parse_time(episode_start)
        if start is None:
            return []
        end_ts = start.timestamp() + horizon_min * 60
        selected: dict[str, dict[str, Any]] = {}
        for event in self.events:
            scope = event.get("scope", {})
            ref = (str(scope.get("type", "")), str(scope.get("id", "")))
            if ref not in scope_refs:
                continue
            at = _parse_time(event.get("activation_time", ""))
            if at is None:
                raise ValueError("Ledger event lacks a valid absolute activation time")
            raw_end = (event.get("end_time") or event.get("deactivation_time")
                       or event.get("expires_at") or "")
            expires = _parse_time(raw_end) if raw_end else None
            if raw_end and (expires is None or expires <= at):
                raise ValueError("Ledger event has an invalid effective end time")
            # An earlier, still-active state is part of the next task's S0.
            # Absence of an end is open-ended until a later owned-state update;
            # the caller must replay such updates in occurrence order.
            if at.timestamp() > end_ts or (expires is not None and expires <= start):
                continue
            selected[event.get("event_id", "")] = dict(event)
        # A task that receives a causal child must also receive its parent even
        # when the parent's scope is outside the pretask's directly referenced
        # POIs (for example district weather -> one route delay).
        by_id = {event.get("event_id", ""): event for event in self.events}
        pending = [parent for event in selected.values() for parent in event.get("causal_parents", []) or []]
        while pending:
            parent_id = pending.pop()
            parent = by_id.get(parent_id)
            if not parent or parent_id in selected:
                continue
            selected[parent_id] = dict(parent)
            pending.extend(parent.get("causal_parents", []) or [])
        return sorted(selected.values(), key=lambda event: (event.get("activation_time", ""), event.get("event_id", "")))

    def register(self, event: dict[str, Any]) -> tuple[dict[str, Any], str]:
        """Register one event and return ``(event, new|reused|conflict)``."""
        event = dict(event)
        fingerprint = event_fingerprint(event)
        for existing in self.events:
            if existing.get("fingerprint") == fingerprint:
                return dict(existing), "reused"
        conflict_key = event_conflict_key(event)
        for existing in self.events:
            if event_conflict_key(existing) != conflict_key:
                continue
            if existing.get("state_patch", {}) == event.get("state_patch", {}):
                return dict(existing), "reused"
            if _patch_conflicts(existing, event):
                return dict(existing), "conflict"

        event["fingerprint"] = fingerprint
        known_ids = {item.get("event_id", "") for item in self.events}
        if not event.get("event_id") or event["event_id"] in known_ids:
            event["event_id"] = self._next_event_id()
        self.events.append(event)
        return dict(event), "new"

    def _next_event_id(self) -> str:
        existing = {item.get("event_id", "") for item in self.events}
        index = len(self.events) + 1
        while f"evt_{self.city_id}_{index:05d}" in existing:
            index += 1
        return f"evt_{self.city_id}_{index:05d}"

    def validate(self) -> dict[str, Any]:
        errors: list[str] = []
        from task_module.task_types.safety_planning.occupancy import geometry

        for index, row in enumerate(self.protections):
            window = row.get("active_window") or {}
            start = _parse_time(window.get("start")) if isinstance(window, dict) else None
            end = _parse_time(window.get("end")) if isinstance(window, dict) else None
            point = _parse_time(row.get("task_time")) if row.get("task_time") else None
            valid_time = ((point is not None and not row.get("active_window"))
                          or (point is None and start is not None and end is not None and end > start))
            if (not row.get("owner_task_id") or not row.get("ref")
                    or not row.get("world_binding") or not valid_time):
                errors.append(f"invalid_protection_record:{index}")
                continue
            try:
                if row.get("dependency_kind") == "identity":
                    scope = row.get("identity_scope") or {}
                    if scope.get("type") not in {"participant", "user_request"} or not scope.get("id") or row.get("geometry"):
                        raise ValueError("invalid non-spatial protection")
                else:
                    geometry(row.get("geometry"))
            except (TypeError, ValueError):
                errors.append(f"invalid_protection_geometry:{index}")
        ids = {event.get("event_id", "") for event in self.events if event.get("event_id")}
        graph: dict[str, set[str]] = {event_id: set() for event_id in ids}
        for event in self.events:
            event_id = event.get("event_id", "")
            for parent in event.get("causal_parents", []) or []:
                if parent not in ids:
                    errors.append(f"unknown_causal_parent:{parent}")
                    continue
                graph[parent].add(event_id)
                parent_time = _parse_time(next(
                    (item.get("activation_time", "") for item in self.events if item.get("event_id") == parent), ""
                ))
                event_time = _parse_time(event.get("activation_time", ""))
                if parent_time and event_time and parent_time > event_time:
                    errors.append(f"causal_time_reversal:{parent}->{event_id}")
        if _has_cycle(graph):
            errors.append("causal_cycle")
        return {"valid": not errors, "errors": sorted(set(errors)), "schema_version": LEDGER_SCHEMA}

    def save(self) -> None:
        validation = self.validate()
        if not validation["valid"]:
            raise ValueError(f"Invalid city event ledger: {validation['errors']}")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        write_json(self.path, {
            "schema_version": LEDGER_SCHEMA,
            "city_id": self.city_id,
            "events": self.events,
            "protections": self.protections,
            "validation": validation,
        })

    def _load(self) -> None:
        if not self.path.exists():
            return
        data = read_json(self.path)
        if data.get("city_id") not in ("", self.city_id):
            raise ValueError(f"Event ledger city mismatch: {data.get('city_id')} != {self.city_id}")
        self.events = [dict(event) for event in data.get("events", []) if isinstance(event, dict)]
        self.protections = [dict(row) for row in data.get("protections", []) if isinstance(row, dict)]


def event_fingerprint(event: dict[str, Any]) -> str:
    scope = event.get("scope", {})
    payload = {
        "event_type": event.get("event_type", ""),
        "app": event.get("app", ""),
        "scope": {"type": scope.get("type", ""), "id": scope.get("id", "")},
        # Route-operation events may share the same public segment label while
        # referring to different frozen corridors.  Their private route scope
        # is part of event identity even though it is never public.
        "route_scope": event.get("route_scope", {}),
        "activation_time": event.get("activation_time", ""),
        "state_patch": event.get("state_patch", {}),
        "causal_parents": sorted(event.get("causal_parents", []) or []),
    }
    if event.get("end_time"):
        payload["end_time"] = event["end_time"]
    if "effects" in event:
        payload.update(effects=event["effects"], spatial_scope=event.get("spatial_scope"),
                       world_binding=event.get("world_binding"), source_refs=event.get("source_refs"))
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def event_conflict_key(event: dict[str, Any]) -> tuple[str, str, str, str, str, str]:
    scope = event.get("scope", {})
    return (
        str(event.get("activation_time", "")), str(event.get("app", "")),
        str(scope.get("type", "")), str(scope.get("id", "")),
        str(event.get("state_field", "")),
        json.dumps(event.get("route_scope", {}), ensure_ascii=False, sort_keys=True,
                   separators=(",", ":")),
    )


def _patch_conflicts(left: dict[str, Any], right: dict[str, Any]) -> bool:
    a = left.get("state_patch", {})
    b = right.get("state_patch", {})
    return any(key in a and key in b and a[key] != b[key] for key in set(a) | set(b))


def _parse_time(value: str) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed if parsed.tzinfo is not None and parsed.utcoffset() is not None else None
    except (TypeError, ValueError):
        return None


def _has_cycle(graph: dict[str, set[str]]) -> bool:
    visiting: set[str] = set()
    visited: set[str] = set()

    def visit(node: str) -> bool:
        if node in visiting:
            return True
        if node in visited:
            return False
        visiting.add(node)
        cyclic = any(visit(child) for child in graph.get(node, set()))
        visiting.remove(node)
        visited.add(node)
        return cyclic

    return any(visit(node) for node in graph)
