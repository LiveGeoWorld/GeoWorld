"""Construction-side Agent contract for selecting P1 result directions.

The Agent only names result dimensions (and, for an itinerary, the slots that
should change).  It never selects a POI and never evaluates routes or events.
"""

from __future__ import annotations

import json
from copy import deepcopy
from datetime import datetime
import time
from typing import Any

from shared.llm_client import OpenAICompatibleChatClient


DIRECTION_CORE = """Choose factual place-attribute dimensions in which a later target should differ from the original answer, using the supplied original task, original answer attributes and complexity profile.

Terms:
- P0 is the original answer place, or the original places for an itinerary's activities.
- P1 is the later target place, or the target places for selected activities. It has not yet been selected; the script will select it after this direction step.
- C0 is the original task's saved set of selected requirements. It describes what the original answer P0 must satisfy.
- C1 is the set of requirements that will be computed for the later task.
- A change dimension is a factual place attribute used to filter candidates for the later target, not a concrete constraint update or an event type.

Do not choose a specific POI, route, time, budget, event or constraint. Use only the supplied dimension names. Return JSON only."""

SINGLE_PLACE_DIRECTION_OUTPUT = """Choose k, an integer from 0 to 3: the number of distractor POIs that should satisfy C1 alongside P1. A larger k leaves more competing choices for subsequent events to rule out, increasing the intended disambiguation difficulty. Choose k considering the task and complexity profile; k is not the number of events.

Output protocol:
Return one JSON object with these fields:
- change_dimensions: an array of selected dimension names from the names listed above.
- k: the chosen integer from 0 to 3."""

REGION_DIRECTION_OUTPUT = SINGLE_PLACE_DIRECTION_OUTPUT.split('\n\nOutput protocol:')[0] + """

Regional requirement decision:
R means the original regional selection requirement. The saved task-specific
requirements appear in c0.activity_intent; c0.regional_dependency.statement
provides their regional source context. Background examples in that source are
not automatically additional requirements. R is distinct from coarse_region,
which names a POI's district or region.
Choose change_regional_requirement as a JSON boolean:
- false: retain the original R for candidate retrieval, using the complete pool
  of places supporting that original regional requirement.
- true: change the original regional requirement, so retrieval is not restricted
  to its original matching pool and starts from the city's frozen POIs. This
  does not mean selecting only places that fail the original R.
Make this decision using the original request and complexity profile. Do not
choose the concrete replacement requirement or a particular POI here.

Output protocol:
Return one JSON object with these fields:
- change_dimensions: an array of selected dimension names from the names listed above.
- k: the chosen integer from 0 to 3.
- change_regional_requirement: the chosen JSON boolean."""

ITINERARY_DIRECTION_OUTPUT = """The supplied activity slots are available choices, not a checklist of required replacements. Use the task and complexity profile to choose which activities should change and give directions only for those slots; unselected activities retain their original places. Use only supplied slot ids and the dimension names listed above.

Replace 40% of eligible POI activities for low complexity, 60% for medium,
and 80% for high. Round to the nearest integer, rounding exact halves upward,
with at least one replacement. The supplied activity_change_quota gives the
script-computed count: select exactly required_changed_activity_count distinct
slots from p0. Fixed commitments, travel, waiting and personal activities are
not included. This count is not an event count; one event may affect multiple
activities. Choose activities coherently in the context of the complete trip.

Output protocol:
Return one JSON object with this field:
- slot_changes: an array of objects, each containing slot_id (a supplied activity slot id) and change_dimensions (an array of selected dimension names for that slot)."""


def direction_system_prompt(task_type: str) -> str:
    """Select one output protocol in code, never ask the model to select it."""
    from .prompt_inputs import DIMENSIONS
    dimensions = '\n'.join('- ' + name + ': ' + meaning for name, meaning in DIMENSIONS.items())
    output = (ITINERARY_DIRECTION_OUTPUT if task_type == "itinerary" else
              REGION_DIRECTION_OUTPUT if task_type == "region_aware" else SINGLE_PLACE_DIRECTION_OUTPUT)
    return DIRECTION_CORE + '\n\nDirection dimension names and meanings:\n' + dimensions + '\n\n' + output


def region_direction_errors(value):
    """Validate the Region-only contract without dropping dimensions or fields."""
    from .prompt_inputs import DIMENSIONS
    if not isinstance(value, dict):
        return ['Region direction must be a JSON object']
    errors = []
    required = {'change_dimensions', 'k', 'change_regional_requirement'}
    if set(value) != required:
        errors.append('Return exactly change_dimensions, k and change_regional_requirement')
    dims = value.get('change_dimensions')
    if not isinstance(dims, list) or any(not isinstance(d, str) or d not in DIMENSIONS for d in dims):
        errors.append('change_dimensions must contain only the supplied dimension names')
    if type(value.get('k')) is not int or not 0 <= value['k'] <= 3:
        errors.append('k must be an integer from 0 to 3')
    if type(value.get('change_regional_requirement')) is not bool:
        errors.append('change_regional_requirement must be a JSON boolean')
    return errors


class P1DirectionAgent:
    def __init__(self, client: OpenAICompatibleChatClient | None):
        self.client = client
        self.calls = []
        self.audit_sink = None
        self._messages = []
        self._input_signature = None

    def choose(self, payload: dict[str, Any], *, feedback=None) -> dict[str, Any] | None:
        if self.client is None:
            return None
        from .prompt_inputs import direction_input, input_metrics
        wire = direction_input(payload)
        signature = json.dumps(wire, ensure_ascii=False, sort_keys=True)
        messages = [
            {
                "role": "system",
                "content": direction_system_prompt(payload.get("task_type", "")),
            },
            {"role": "user", "content": json.dumps(wire, ensure_ascii=False)},
        ]
        if feedback is not None:
            if self._input_signature != signature or not self._messages:
                raise ValueError('Direction repair requires the same original input and previous response')
            messages = deepcopy(self._messages) + [{'role': 'user', 'content': json.dumps(
                {'script_feedback': feedback, 'instruction': 'Revise your direction selection using the same output protocol.'},
                ensure_ascii=False)}]
        audit = {"call_index": len(self.calls) + 1, "stage": "p1_direction", "status": "running",
                 "started_at": datetime.now().astimezone().isoformat(), "messages": deepcopy(messages),
                 "input_projection": input_metrics(payload, wire)}
        self.calls.append(audit)
        if self.audit_sink:
            self.audit_sink(self.calls)
        started = time.monotonic()
        try:
            raw = self.client.call_chat(
                messages,
                extra={"temperature": 0.4, "response_format": {"type": "json_object"}},
            )
            audit.update(status="returned", response=deepcopy(raw), usage=deepcopy(raw.get("usage") or {}))
            content = ((raw.get("choices") or [{}])[0].get("message") or {}).get("content", "")
            self._messages = deepcopy(messages) + [{'role': 'assistant', 'content': content}]
            self._input_signature = signature
            value = json.loads(content)
            audit["parse_status"] = "object" if isinstance(value, dict) else "not_object"
            if payload.get('task_type') == 'region_aware':
                errors = region_direction_errors(value)
                audit['output_validation'] = {'valid': not errors, 'issues': errors}
                if errors:
                    return None
            return value if isinstance(value, dict) else None
        except BaseException as exc:
            audit.update(status="error" if isinstance(exc, Exception) else "interrupted",
                         error_type=type(exc).__name__, error=str(exc),
                         failure_stage="response_parse" if "response" in audit else "model_call")
            if not isinstance(exc, Exception) or "response" not in audit:
                raise
            return None
        finally:
            audit.update(finished_at=datetime.now().astimezone().isoformat(), duration_s=time.monotonic() - started)
            if self.audit_sink:
                self.audit_sink(self.calls)
