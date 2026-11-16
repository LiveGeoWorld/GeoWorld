"""Noise generator — deterministic, rule-based env_events for dynamic_replanning.

Frequency levels: low(20%)→1 event, medium(50%)→2-3 events, high(30%)→4-5 events.
Event types: weather, transit, service, actor_condition.
Each event has: trigger_step, category, target, effects, visibility.
"""

from __future__ import annotations

import random
from typing import Any

# simple state effect builder
def _effect(target_type: str, target_id: str, field: str, op: str, value: Any) -> dict:
    return {"target_type": target_type, "target_id": target_id, "field": field, "op": op, "value": value}


EVENT_TEMPLATES = {
    "weather_storm": {
        "category": "weather",
        "severity": "high",
        "visibility": "visible",
        "build_effects": lambda target: [
            _effect("service", target, "state_model.weather_suitability", "set", "poor"),
            _effect("service", target, "state_model.outdoor_available", "set", False),
        ],
    },
    "transit_delay": {
        "category": "transit",
        "severity": "medium",
        "visibility": "visible",
        "build_effects": lambda target: [
            _effect("corridor", target, "base_mobility_model.route_duration_s", "multiply", 1.5),
        ],
    },
    "service_closed": {
        "category": "service",
        "severity": "high",
        "visibility": "visible",
        "build_effects": lambda target: [
            _effect("service", target, "state_model.open_status", "set", "closed"),
        ],
    },
    "service_crowded": {
        "category": "service",
        "severity": "medium",
        "visibility": "hidden",
        "build_effects": lambda target: [
            _effect("service", target, "state_model.crowding_level", "set", "high"),
            _effect("service", target, "state_model.queue_time_min", "multiply", 3),
        ],
    },
    "actor_late": {
        "category": "actor_condition",
        "severity": "medium",
        "visibility": "delayed",
        "build_effects": lambda target: [
            _effect("actor", target, "availability.must_leave_by", "set", "shifted"),
        ],
    },
    "actor_sick": {
        "category": "actor_condition",
        "severity": "high",
        "visibility": "delayed",
        "build_effects": lambda target: [
            _effect("actor", target, "availability.available", "set", False),
        ],
    },
}


class NoiseGenerator:
    """Generate deterministic rule-based env_events for dynamic_replanning tasks."""

    def __init__(self, rng: random.Random | None = None):
        self.rng = rng or random.Random()

    def generate(self, freq: str, base_task: dict, seed: int = 0) -> list[dict]:
        """Generate env_events for a given frequency level.

        Returns list of env_event dicts compatible with EnvEventNode schema.
        """
        srng = random.Random(seed)
        if freq == "low":
            n = 1
        elif freq == "high":
            n = srng.randint(4, 5)
        else:  # medium
            n = srng.randint(2, 3)

        # collect potential targets from the base task
        gt = base_task.get("gt", {})

        # extract service/place IDs from the GT
        targets_services: list[str] = []
        targets_actors: list[str] = []
        targets_corridors: list[str] = []

        # services from core_places/candidate_services
        for key in ("core_places", "candidate_places", "candidate_restaurants", "main_pois", "all_pois", "alternatives"):
            items = gt.get(key, [])
            if isinstance(items, list):
                for item in items:
                    sid = item.get("service_id", item.get("place_id", ""))
                    if sid:
                        targets_services.append(sid)

        # actors from participants
        for key in ("participants", "character"):
            items = gt.get(key, [])
            if isinstance(items, dict):
                items = [items]
            if isinstance(items, list):
                for item in items:
                    aid = item.get("character_id", "")
                    if aid:
                        targets_actors.append(aid)

        # corridors from route_data if any
        route_data = gt.get("route_data", {})
        for key in route_data:
            targets_corridors.append(key)

        # ensure we have some targets even if extraction didn't find any
        if not targets_services:
            targets_services = ["__any_service__"]
        if not targets_actors:
            targets_actors = ["__any_actor__"]

        template_names = list(EVENT_TEMPLATES.keys())
        events = []
        for _ in range(n):
            tname = srng.choice(template_names)
            tmpl = EVENT_TEMPLATES[tname]

            # pick a target based on event type
            cat = tmpl["category"]
            if cat == "transit" and targets_corridors:
                target = srng.choice(targets_corridors)
                target_type = "corridor"
            elif cat == "actor_condition" and targets_actors:
                target = srng.choice(targets_actors)
                target_type = "actor"
            elif targets_services:
                target = srng.choice(targets_services)
                target_type = "service"
            elif targets_corridors:
                target = srng.choice(targets_corridors)
                target_type = "corridor"
            else:
                target = "__default__"
                target_type = "service"

            effects = tmpl["build_effects"](target)

            # compute trigger step deterministically from seed+idx
            trigger_step = 2 + (seed + len(events)) % 6  # steps 2-7

            events.append({
                "event_type": tname,
                "category": tmpl["category"],
                "severity": tmpl["severity"],
                "visibility": tmpl["visibility"],
                "scope_type": target_type,
                "scope_id": f"__scope_{target_type}_{len(events)}",
                "target_id": target,
                "effects": effects,
                "trigger_mode": "step_based",
                "trigger_step": trigger_step,
                "trigger_probability": 1.0,
                "description_zh": _zh_desc(tname, target),
            })

        return events

    def pick_frequency(self) -> str:
        return self.rng.choices(["low", "medium", "high"], weights=[0.2, 0.5, 0.3])[0]


def _zh_desc(tname: str, target: str) -> str:
    m = {
        "weather_storm": f"突发恶劣天气影响 {target[:20]}",
        "transit_delay": f"交通延误，{target[:20]} 通行时间增加",
        "service_closed": f"{target[:20]} 临时关闭",
        "service_crowded": f"{target[:20]} 极度拥挤，排队时间×3",
        "actor_late": f"参与者 {target[:20]} 需要提前离开",
        "actor_sick": f"参与者 {target[:20]} 临时无法参加",
    }
    return m.get(tname, f"环境变化: {tname}")
