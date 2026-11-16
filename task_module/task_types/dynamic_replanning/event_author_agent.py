"""One construction-side Agent call for a complete Dynamic public event chain."""

from __future__ import annotations

from copy import deepcopy
from datetime import datetime
import base64
import hashlib
import json
import time
from typing import Any

from shared.llm_client import OpenAICompatibleChatClient
from .event_contracts import EFFECT_OWNERS, event_domain
from .region_author_input import REGION_AUTHOR_GUIDANCE


EVENT_AUTHOR_TASK = """You construct follow-up events for an existing geographic decision task.
Use this task's instructions, original request and real supplied facts to write
a natural, plausible and causally coherent complete event chain that achieves
the specified outcome. Choose the event mechanisms, Apps, number, combination
and occurrence order from the scenario and facts.
"""

EVENT_AUTHOR_LEGACY_TASK = """You are the private construction-side Dynamic event Agent.
The P1 target is already fixed. In ONE JSON response, propose the COMPLETE causal event chain
that could make that target correct while preserving unchanged requirements and frozen facts.
"""

EVENT_APP_GUIDANCE = """
App functions, effect meanings and public-message voice
An App is the channel through which the Agent encounters event information.
Choose the App and effect field according to what the event actually changes.
You may combine the supported effects independently of the static source type.

MessagingApp: personal communication and requirement updates.
It presents user/participant messages and supported contact-information updates
about people's intentions, needs or arrangements.
- user.constraint_update updates explicitly identified requirements of the current
  request, using the supplied editable references and fixed target requirements.
- user.time_budget_min updates the request's total journey time budget in minutes;
  it is not activity dwell time or the duration of one route leg.
- participant.dietary updates the dietary requirement of the specified participant,
  rather than a shared requirement for everyone.
Voice: a natural personal message in the ongoing conversation. Express the person's
thoughts, needs or arrangements in everyday language appropriate to the situation,
so the recipient understands the change and what to do. Do not recite unchanged
requirements or write instructions for editing a search filter or a program.

LocalServiceApp: merchant and venue service information.
It presents notices from merchants or venue operators about services, operation
and availability.
- service.open_status updates a specified venue's opening/service availability
  during the relevant period, including temporary closure, suspended admission
  or temporary opening.
Voice: a clear, concise and natural merchant/operator notice. State which venue
changes, what changes, when it takes effect, how long it lasts and the consequence
for visits or service use. Describe the operator's change, not a user's preference.

CityNewsApp: city information, transport and public-risk notices.
It presents information from news sources, public authorities or transport operators.
- traffic.delay_minutes specifies additional journey delay in minutes for the
  applicable travel mode when crossing the affected road section.
- transit.operation_status changes operational availability within the specified
  transport scope, such as suspended service or unavailable passage.
- city_news.risk_status describes public-risk status and changes within a specified
  scope. Affected objects, times and effects follow the structured event declaration.
Voice: a natural news report, transport notice or public announcement appropriate
to its issuer. Explain what happened, the public location/road section involved,
when it applies and the impact on travel or activities. Road notices describe the
actual affected road section.

WeatherApp: weather alerts and weather-impact information.
It presents weather-service alerts and information about their consequences.
- weather.alert_status describes weather-alert status and changes within the
  specified time and area. Actual impacts follow the structured event declaration.
Voice: a natural weather alert or advisory from a weather service. Explain the
weather conditions, affected area, effective period and actual impact relevant
to local travel or activities.

Write each public message from its actual issuer's perspective, in a natural voice
appropriate to the App, issuer and situation. Make the change clear to the reader.
Public prose and structured effects must convey the same substantive meaning,
without matching wording or a field-by-field restatement. Internal effect-field
names belong in structured output, not in public messages.
"""


EVENT_AUTHOR_RULES = """An input object {"input_ref":"#/..."} points to an identical object elsewhere in
this input using a JSON Pointer. Resolve it before using the facts; never copy an
input_ref object into the output. frozen_route_records is the single route catalog.
source_backed_service_evidence contains verbatim frozen excerpts and source references
for that POI. Read the excerpts in context; a keyword hit alone is not a service fact.
Dense geometry remains with the script and the private map. Route step_index,
has_frozen_geometry and navigation facts identify usable frozen segments; do not
invent coordinates or interpret omitted encoded geometry as unavailable geometry.
""" + EVENT_APP_GUIDANCE + """
Do not invent map geometry, places, routes, people or money.
Return {"events":[...]}; each event has app, event_type, state_field, state_patch,
scope {type,id}, public_scope, activation_time, end_time if temporary,
public_message, causal_role, and causal_parents as zero-based indices of earlier events.
Events are ordered by OCCURRENCE time, not by expiry. A message must sound natural for
its App and disclose all facts needed to infer the private change. Never put internal IDs,
source refs, candidate roles, P0/P1, the answer or proof reasoning in public_message.
When initial_key_constraints is supplied, it contains the selected C actually
provided to the static Writer, with replay bindings. Use that selected C rather
than promoting internal DAG fields or unused candidate facts into requirements.
Use the selected P1's factual differences to construct events; change an explicit
requirement only through a public message with its structured effect. Do not
invent a permission event merely to change an internally computed clock.
Choose plausible impact durations from the scenario and the effective-C changes
needed for fixed P1. Do not add short, unrelated events that expire without any
causal contribution to that target. Distinguish message occurrence from the
activity/time scope described in its public content and private effect.
Use private scope IDs only from the supplied evidence. Do not alter the initial request.
If no valid chain can be proposed, return {"cannot_construct":true,"reason":"..."}.
If construction_feedback reports a prior protected footprint, avoid that
footprint while keeping the fixed P1 and requirements not explicitly updated
by an event. Never claim that a
different state field makes a simultaneous spatial overlap safe.
The attached map combines this task's POIs, relevant routes and navigation sections
with uniform historical coloring P1, P2, etc. Avoid every colored range throughout
the supplied generation window, even if an old record is active for only part of it.
No historical stories or state compatibility reasoning are needed. Coloring labels
are private and must not appear in public_message. The image is a spatial aid;
exact frozen geometry is independently checked after the complete chain is authored.
Person messages are events in this same chain, not a separate authoring step.
Their scope identifies the person or original request, not that person's coordinates.
Only spatial effects and spatial protection belong in the map.
Choose mechanisms and event count from the facts and target; no venue closure,
particular event combination, or fixed order of event kinds is mandatory.
Each retained event needs a causal role, but need not independently change GT.
On a repair turn, use the appended script diagnostics to revise your previous
proposal. Return the COMPLETE event chain, never a patch. Keep fixed P1, frozen
facts and the supplied planning window unchanged. Prefer fixing identified
events, but revise related events when causality requires it. Checks marked
not_run are not evidence of success or failure. Do not invent diagnostic facts.
For participant.dietary, state_patch.participant_updates contains one object
with character_id equal to scope.id and dietary holding the new requirement.
It replaces only that person's dietary requirement; other requirements persist.
Use frozen dietary_options as explicit support when supplied; never invent support.
Exact existing effect structures (these specify fields, not a mandatory story):
- user.constraint_update: scope.type=user_request and scope.id identifies the
  original request. state_patch.constraint_updates is a nonempty list of
  {constraint_ref,value}. Choose refs ONLY from editable_constraints supplied
  for this source. Each ref names the exact C being changed; obey its value
  type, units and bounds. These are user requirements: changing a required place
  type or service does not change any frozen POI property. Do not invent refs,
  modify GT/frozen facts, or treat meeting
  duration as total travel time. Public prose must naturally disclose the same
  changed requirement and value, without private constraint_ref strings.
- user.time_budget_min: scope.type=user_request, scope.id identifies the original
  request; state_patch.time_budget_min is a nonnegative integer in minutes.
- participant.dietary: scope.type=participant, scope.id is the character_id.
- service.open_status: scope.type=service and scope.id is the supplied POI's
  place_id (not service_id); state_patch.open_status=closed and
  state_patch.availability=unavailable for closure. Temporary opening uses
  state_patch.open_status=open and state_patch.availability=available, with
  absolute activation_time and end_time covering the intended service use.
  These fields define the actual temporary opening interval, not an earlier
  announcement time. The notice's stated opening start and end must match them.
  It adds temporary opening without changing regular hours or clearing hazards;
  expiry restores the underlying state. Describe it naturally as a merchant notice.
  public_scope is {type:service,name,
  location:{lat,lng}}, copied from that frozen service.
- traffic.delay_minutes and transit.operation_status: scope.type=route_operation;
  scope.id is the supplied frozen route_id, not a new event or corridor ID.
  additionally provide route_scope:{origin_place_id,dest_place_id,mode}, copied
  exactly from one supplied frozen route. For delay, state_patch.delay_minutes
  is a nonnegative integer; for suspension, state_patch.operational_status=unavailable.
  public_scope describes the corridor with public origin_name,dest_name,mode.
  These endpoint fields identify the reference journey, NOT the impact extent.
Never substitute request for user_request or omit route_scope for route effects.
For an area WeatherApp/CityNewsApp notice, declare effects:[{kind:unavailable,
where:[{field:an exact supplied POI fact key,equals:its value}]}] and an explicit
end_time. Empty where means unconditional within the declared place scope.
Use scope.type=district with a frozen area id, or scope.type=poi_circle with
spatial_scope:{kind:poi_circle,center_ref,radius_m,reason} referencing a supplied
frozen POI. Do not claim affected candidate IDs. The script derives membership.
State the effect, conditions, approximate area if simulated, and duration
naturally in the public notice. A place-area effect is NOT a road closure.
Every route_operation event MUST select its actual road extent using
spatial_scope:{kind:route_segment,step_indices:[...]}. scope.id identifies the
supplied frozen route; do not repeat route_id inside spatial_scope. Select one
zero-based navigation step, or consecutive steps in increasing order on that
same route, all with has_frozen_geometry=true. Navigation steps are the minimum
spatial unit. Endpoints alone cannot define an event footprint. Base the public
notice's road extent on these selected navigation facts; distinguish that extent
from the extra journey time experienced by travellers crossing it.
Provide end_time and nonempty
effects using kind:unavailable or kind:delay; each effect includes where:[], or
where:[{field:an exact supplied route fact key,equals:its value}]. An empty list
means unconditional within the selected road extent. A delay also supplies positive
delay_minutes and transportation_mode matching route_scope.mode. For
traffic.delay_minutes, use one delay effect with the same amount as
state_patch.delay_minutes; for transit.operation_status, use an unavailable
effect consistent with state_patch.operational_status=unavailable.
The event's delay applies once to each exposed journey, not once per selected
step. Conditions use exact supplied route
facts. The script computes actual exposure; do not supply affected route IDs.
JSON only."""

EVENT_AUTHOR_SYSTEM = EVENT_AUTHOR_LEGACY_TASK + EVENT_AUTHOR_RULES

PROTECTION_DECLARATION_INSTRUCTIONS = """
When protection_requirements is supplied, also return gt_protection: {uses:[...]}.
These are pre-event previews. If replay diagnostics supply effective_protection_requirements,
use those script-verified post-event requirements instead of the initial preview.
Cover each supplied use_ref exactly once; do not add unrelated resources.
Copy that use's task_time or active_window. For a route use return route_ref
equal to its source_ref. For a place use return place_scope with kind:poi_circle,
center_ref equal to its source_ref, a positive finite radius_m, and a natural
scenario-based reason for that radius. Never supply invented coordinates or
geometry. These private declarations are checked only after event replay proves
the fixed GT; they do not reserve the initial P0 while events are being authored.
Do not place declaration fields or protection explanations in public messages.
"""


ITINERARY_AUTHOR_GUIDANCE = """
For Itinerary, author messages after request_time and before their affected
unexecuted DAG nodes. A verified delay or suspension on a slot's incoming/outgoing
frozen transit can explain replacing that POI when the original transit no longer
fits its DAG window. No extra service closure or person message is required.
The fixed replacement must still pass route/time checks; completed nodes stay locked.
Distinguish explicit user requirements from the transit modes and clock allocations
computed for P0. The latter are a reference plan, not C0.
For an Itinerary person request about selected slots, put requirement_application in
state_patch: {slot_ids: [existing DAG node IDs], start_time: absolute ISO time,
end_time: absolute ISO time}. These are the uses to which the request applies,
not the time the message was sent. State the same limited activity/date scope
naturally in the public message. Never turn a lunch request into a permanent
person preference or apply it to unrelated or already executed slots.
When target_constraint_changes is present, the script has already constructed
the distinguishing C1 around fixed P1. Generate natural, slot-scoped messages
that realize these changes, not merely a broad category change. To replace a
slot's predicate composition, use its supplied constraint_ref with the complete
target_requirement as the value in constraint_updates. Do not announce the
private target identity or proof; explain the user's changed requirements.
For this Itinerary source, itinerary_planning_context includes the fixed target
and retained activities. Keep their remaining dependencies in view; do not treat
each changed POI as an isolated visit. reference_arrangement records P0, not
mandatory P1 travel modes or clock limits. Available modes and true durations
are in frozen_route_records. Describe the affected activity naturally by day
and purpose; do not copy its private reference clocks into the message as new
user requirements. Do not publish the preselected destination as the answer in
a user message.
"""


PRE_EXECUTION_GUIDANCE = """
Author messages after request_time and before planning_window.activity_anchor_time
(instruction_time if no separate activity anchor). This is a pre-execution planning
task, not in-transit replanning.
"""

UNIQUE_TARGET_GUIDANCE = """
Construct changes so the effective selected C identifies the fixed target, not
merely a target that happens to satisfy it alongside indistinguishable alternatives.
"""

MULTI_ENTITY_AUTHOR_GUIDANCE = """
For Multi-entity, fixed P1 must satisfy the effective requirements; you need not
make P0 infeasible or eliminate every other feasible venue.
"""

SAFETY_AUTHOR_GUIDANCE = """
For a recovery of an initial Safety risk, select source_risk_ref from
initial_safety_risks; copy its app, scope and public_scope. Return source_risk_ref
as a PRIVATE top-level event field. Use weather.alert_status with condition:clear
for WeatherApp, or city_news.risk_status with risk_status:clear for CityNewsApp.
Only that original risk is lifted while this update is effective; unrelated
risks persist. Do not put the reference in the public message or state_patch.
Describe the specific recovery and affected area naturally. This is optional,
not a mandatory event or a global reset of initial Safety conditions.
"""


def author_system_prompt(wire):
    kind = wire.get('static_source_type')
    if kind == 'region_aware' and wire.get('fixed_target_group'):
        from .region_event_input import REGION_C1_AUTHOR_GUIDANCE
        return (EVENT_AUTHOR_TASK + REGION_C1_AUTHOR_GUIDANCE + EVENT_AUTHOR_RULES + PRE_EXECUTION_GUIDANCE
                + (PROTECTION_DECLARATION_INSTRUCTIONS if 'protection_requirements' in wire else ''))
    if kind == 'safety_planning' and wire.get('target_constraint_changes'):
        from .safety_author_input import SAFETY_C1_AUTHOR_GUIDANCE
        return (EVENT_AUTHOR_TASK + SAFETY_C1_AUTHOR_GUIDANCE + EVENT_AUTHOR_RULES
                + SAFETY_AUTHOR_GUIDANCE + PRE_EXECUTION_GUIDANCE
                + (PROTECTION_DECLARATION_INSTRUCTIONS if 'protection_requirements' in wire else ''))
    if kind == 'multi_entity' and wire.get('target_constraint_changes'):
        from .multi_entity_author_input import MULTI_ENTITY_AUTHOR_GUIDANCE as guide
        return (EVENT_AUTHOR_TASK + guide + EVENT_AUTHOR_RULES + PRE_EXECUTION_GUIDANCE
                + (PROTECTION_DECLARATION_INSTRUCTIONS if 'protection_requirements' in wire else ''))
    specific = {'itinerary': ITINERARY_AUTHOR_GUIDANCE,
                'region_aware': REGION_AUTHOR_GUIDANCE,
                'safety_planning': SAFETY_AUTHOR_GUIDANCE,
                'multi_entity': MULTI_ENTITY_AUTHOR_GUIDANCE}.get(kind, '')
    return (EVENT_AUTHOR_SYSTEM + specific
            + ('' if kind == 'itinerary' else PRE_EXECUTION_GUIDANCE)
            + ('' if kind == 'multi_entity' else UNIQUE_TARGET_GUIDANCE)
            + (PROTECTION_DECLARATION_INSTRUCTIONS if 'protection_requirements' in wire else ''))


class DynamicEventAuthorAgent:
    def __init__(self, client: OpenAICompatibleChatClient | None):
        self.client = client
        self.calls: list[dict[str, Any]] = []
        self.audit_sink = None
        # Set by the Dynamic builder for every call.  This is audit metadata only;
        # it is never included in the model payload.
        self.audit_context: dict[str, Any] = {}
        self._messages = []
        self._context_key = None
        self._session_number = 0

    def propose(self, payload: dict[str, Any]) -> dict[str, Any] | None:
        if self.client is None:
            raise RuntimeError("dynamic_event_agent_client_unavailable")
        wire = deepcopy(payload)
        feedback = wire.pop("construction_feedback", [])
        context_key = hashlib.sha256(json.dumps(wire, sort_keys=True).encode()).hexdigest()
        if self._context_key is not None and self._context_key != context_key:
            feedback = []
        from .identity_dependencies import spatial_records
        protected = spatial_records(wire.pop("_private_coloring_records", []))
        map_facts = wire.pop("_private_map_facts", None)
        target_c_audit = wire.pop('_private_target_constraint_audit', None)
        wire.pop("relevant_prior_events", None)
        wire.pop("prior_protected_footprints", None)
        wire["coloring"] = [{"label": f"P{index + 1}"} for index in range(len(protected))]
        # Feedback exposes the current failed scope and map labels, not a prior
        # task's identity, story or per-record active interval.
        wire["construction_feedback"] = [
            {"reason": row.get("reason"), "conflict": {
                key: value for key, value in (row.get("conflict") or {}).items()
                if key in {"coloring_labels", "current_scope", "current_geometry", "event_index",
                           "event_ref", "intersection_geometry", "relation", "activation_time", "end_time", "avoidance_rule"}
            }, "issues": deepcopy(row.get("issues") or []), "stage": row.get("stage")}
            for row in feedback
        ]
        from .prompt_inputs import event_input, feedback_input, input_metrics
        wire['construction_feedback'] = feedback_input(wire['construction_feedback'])
        projection_source = deepcopy(wire)
        wire = event_input(wire)
        content: Any = json.dumps(wire, ensure_ascii=False, separators=(",", ":"))
        if protected or map_facts:
            from .history_coloring import render_route_history_coloring
            facts = map_facts or payload.get("initial_constraints_and_facts") or {}
            graph = facts.get("dynamic_route_graph") or {}
            routes = (graph.get("world_route_records") or graph.get("route_records") or
                      facts.get("all_routes_in_task") or [])
            raw, legend = render_route_history_coloring(routes, protected, facts=facts)
            content = [
                {"type": "text", "text": content},
                {"type": "text", "text": json.dumps({
                    "private_coloring_map": "route_history_1", "legend": legend,
                }, ensure_ascii=False)},
                {"type": "image_url", "image_url": {
                    "url": "data:image/png;base64," + base64.b64encode(raw).decode("ascii"),
                    "detail": "high",
                }},
            ]
        messages = [
            {"role": "system", "content": author_system_prompt(wire)},
            {"role": "user", "content": content},
        ]
        if feedback and self._context_key == context_key and self._messages:
            messages = deepcopy(self._messages) + [{"role": "user", "content": json.dumps({
                "type": "event_proposal_diagnostics",
                "feedback": wire["construction_feedback"][-1],
                "instruction": "Repair the previous proposal and return the complete event chain."
            }, ensure_ascii=False)}]
        else:
            self._session_number += 1
        self._context_key = context_key
        audit = {"call_index": len(self.calls) + 1, "stage": "event_author", "status": "running",
                 "started_at": datetime.now().astimezone().isoformat(),
                 "messages": deepcopy(messages), "private_coloring_records": deepcopy(protected),
                 "payload_sha256": hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest(),
                 "input_projection": input_metrics(projection_source, wire),
                 "full_diagnostics": deepcopy(feedback),
                 "construction_context": deepcopy(self.audit_context)}
        audit.update(session_id=self._session_number, turn_number=(len(messages) // 2))
        if target_c_audit is not None:
            audit['target_constraint_construction'] = deepcopy(target_c_audit)
        if protected or map_facts:
            audit["image_sha256"] = hashlib.sha256(raw).hexdigest()
        self.calls.append(audit)
        if self.audit_sink:
            self.audit_sink(self.calls)
        started = time.monotonic()
        try:
            raw_response = self.client.call_chat(messages,
                        extra={"temperature": 0.4, "response_format": {"type": "json_object"}})
        except BaseException as exc:
            audit.update(status="error" if isinstance(exc, Exception) else "interrupted",
                         error_type=type(exc).__name__, error=str(exc), failure_stage="model_call")
            raise
        else:
            audit.update(status="returned", response=deepcopy(raw_response),
                         usage=deepcopy(raw_response.get("usage") or {}))
        finally:
            audit.update(finished_at=datetime.now().astimezone().isoformat(),
                         duration_s=time.monotonic() - started)
            if self.audit_sink:
                self.audit_sink(self.calls)
        audit["response"] = deepcopy(raw_response)
        response_text = ((raw_response.get("choices") or [{}])[0].get("message") or {}).get("content", "")
        self._messages = deepcopy(messages) + [{"role": "assistant", "content": response_text or ""}]
        try:
            result = json.loads(response_text)
            audit["parse_status"] = "object" if isinstance(result, dict) else "not_object"
            return result if isinstance(result, dict) else None
        except (json.JSONDecodeError, TypeError) as exc:
            audit.update(parse_status="error", failure_stage="response_parse",
                         error_type=type(exc).__name__, error=str(exc))
            return None
        finally:
            if self.audit_sink:
                self.audit_sink(self.calls)


class ProposalValidationError(ValueError):
    def __init__(self, reason, index, field="", *, actual=None, expected=None):
        super().__init__(reason)
        self.issues = [{"level": "event", "event_index": index, "code": reason,
            "field_path": f"events[{index}]" + (f".{field}" if field else ""),
            "actual": deepcopy(actual), "expected": expected,
            "not_run": ["effect_replay", "final_gt", "history_commit"]}]


def materialize_authored_chain(raw: dict[str, Any], *, family_id: str,
                              require_route_segments: bool = False) -> list[dict[str, Any]]:
    """Validate the Agent envelope and add deterministic runtime identifiers."""
    if raw.get("cannot_construct") is True:
        raise ValueError("event_agent_cannot_construct")
    proposals = raw.get("events")
    if not isinstance(proposals, list) or not proposals:
        raise ValueError("event_agent_chain_empty")
    events: list[dict[str, Any]] = []
    previous_time: datetime | None = None
    for index, item in enumerate(proposals):
        if not isinstance(item, dict):
            raise ProposalValidationError("event_agent_event_not_object", index, actual=item, expected="object")
        field = str(item.get("state_field") or "")
        owner = EFFECT_OWNERS.get(field)
        if owner is None:
            raise ProposalValidationError(f"unsupported_dynamic_effect:{field}", index, "state_field",
                                          actual=field, expected=list(EFFECT_OWNERS))
        app, tool = owner
        if item.get("app") != app:
            raise ProposalValidationError("event_agent_effect_owner_mismatch", index, "app",
                                          actual=item.get("app"), expected=app)
        scope = item.get("scope")
        patch = item.get("state_patch")
        message = str(item.get("public_message") or "").strip()
        if 'safety_choice#/' in message:
            raise ProposalValidationError('event_agent_private_risk_reference_in_public_message',
                index, 'public_message', expected='Natural public notice without private source references')
        if (not isinstance(scope, dict) or not scope.get("type") or not scope.get("id")
                or not isinstance(patch, dict) or not message
                or not str(item.get("causal_role") or "").strip()):
            missing = [key for key, ok in {
                "scope.type": isinstance(scope, dict) and bool(scope.get("type")),
                "scope.id": isinstance(scope, dict) and bool(scope.get("id")),
                "state_patch": isinstance(patch, dict), "public_message": bool(message),
                "causal_role": bool(str(item.get("causal_role") or "").strip())}.items() if not ok]
            raise ProposalValidationError("event_agent_effect_incomplete", index,
                                          expected={"required_fields": missing})
        try:
            event_domain(item)
        except ValueError as exc:
            raise ProposalValidationError(str(exc), index, "scope", actual=scope) from exc
        from .person_effects import requirement_application
        if require_route_segments and (scope.get('type') == 'route_operation'
                or field in {'traffic.delay_minutes', 'transit.operation_status'}):
            from .route_segment_contract import validate_new_route_event
            try:
                validate_new_route_event(item)
            except ValueError as exc:
                reason = str(exc)
                error_field = ('effects' if 'effect' in reason else 'route_scope' if 'identity' in reason
                    else 'end_time' if 'end_time' in reason else 'scope' if 'scope_type' in reason else 'spatial_scope')
                raise ProposalValidationError(reason, index, error_field,
                    actual=item.get(error_field),
                    expected='Frozen scope.id, consecutive step_indices, matching route_scope and explicit effects') from exc
        requirement_application(item)
        public_scope = item.get("public_scope") or {}
        if app == "LocalServiceApp":
            location = public_scope.get("location") if isinstance(public_scope, dict) else None
            if (not isinstance(public_scope, dict) or public_scope.get("type") != "service"
                    or not public_scope.get("name") or not isinstance(location, dict)
                    or not isinstance(location.get("lat"), (int, float))
                    or not isinstance(location.get("lng"), (int, float))):
                raise ProposalValidationError("event_agent_service_public_identity_missing", index, "public_scope",
                                              actual=public_scope, expected="service name and numeric location.lat/lng")
        try:
            instant = datetime.fromisoformat(str(item.get("activation_time") or "").replace("Z", "+00:00"))
            if instant.tzinfo is None or instant.utcoffset() is None:
                raise ValueError("naive time")
        except (TypeError, ValueError):
            raise ProposalValidationError("event_agent_activation_time_invalid", index, "activation_time",
                                          actual=item.get("activation_time"), expected="timezone-aware ISO timestamp") from None
        if previous_time is not None and instant < previous_time:
            raise ProposalValidationError("event_agent_chain_not_in_occurrence_order", index, "activation_time",
                                          actual=instant.isoformat(), expected=f">= {previous_time.isoformat()}")
        previous_time = instant
        parents = item.get("causal_parents") or []
        if not isinstance(parents, list) or any(type(parent) is not int or parent < 0 or parent >= index
                                                 for parent in parents):
            raise ProposalValidationError("event_agent_causal_parent_invalid", index, "causal_parents",
                                          actual=parents, expected=f"integer indices in [0, {index})")
        if item.get("end_time"):
            try:
                end = datetime.fromisoformat(str(item["end_time"]).replace("Z", "+00:00"))
                if end.tzinfo is None or end <= instant:
                    raise ValueError("invalid end")
            except (TypeError, ValueError):
                raise ProposalValidationError("event_agent_end_time_invalid", index, "end_time",
                                              actual=item.get("end_time"), expected=f"> {instant.isoformat()}") from None
        event_id = f"{family_id}_authored_{index + 1:03d}"
        patch = deepcopy(patch)
        if app == "MessagingApp":
            patch["content"] = message
        elif app in {"CityNewsApp", "WeatherApp"}:
            patch["description"] = message
        events.append({
            "proposal_index": index,
            "event_id": event_id, "event_type": ("user_constraint_update" if field in {
                "user.constraint_update", "user.time_budget_min"} else str(item.get("event_type") or "state_update")),
            "app": app, "scope": deepcopy(scope),
            "public_scope": deepcopy(public_scope),
            "state_field": field, "state_patch": patch,
            "activation": {"mode": "absolute", "time": instant.isoformat()},
            "activation_time": instant.isoformat(), "end_time": str(item.get("end_time") or ""),
            "observability": {"mode": "pull", "notify": False,
                              "public_observation_path": {"app": app, "tool": tool}},
            "causal_parents": [f"{family_id}_authored_{parent + 1:03d}" for parent in parents],
            "causal_role": str(item.get("causal_role") or ""),
            "public_message": message,
            **({"source_risk_ref": item["source_risk_ref"]} if "source_risk_ref" in item else {}),
            **({"route_scope": deepcopy(item["route_scope"])} if isinstance(item.get("route_scope"), dict) else {}),
            **({"effects": deepcopy(item["effects"])} if "effects" in item else {}),
            **({"spatial_scope": deepcopy(item["spatial_scope"])} if "spatial_scope" in item else {}),
        })
    return events
