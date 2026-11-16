"""Formal Dynamic episode construction from source-specific solver transitions."""

from __future__ import annotations

from copy import deepcopy
from collections import Counter
from datetime import datetime
from pathlib import Path
import traceback
from typing import Any

from shared.io import write_json
from task_module._shared.base_generator import make_folder_name
from task_module._shared.batch_state import next_task_index
from task_module.task_schema import BenchmarkTask, WorldSliceSummary
from task_module.task_types.dynamic_replanning.counterfactual_proof import build_proof_request
from task_module.task_types.dynamic_replanning.source_loader import SourceLoader
from task_module.task_types.dynamic_replanning.transition_builder import select_fixed_target
from task_module.task_types.dynamic_replanning.p1_direction_agent import P1DirectionAgent
from task_module.task_types.dynamic_replanning.event_author_agent import DynamicEventAuthorAgent
from task_module.task_types.dynamic_replanning.authored_transition import author_and_verify_transition
from task_module.task_types.dynamic_replanning.time_assignment import (
    DynamicTimeAssignmentError,
    assign_dynamic_time_context,
)
from task_module.task_types.dynamic_replanning.world_ledger import CityEventLedger, LEDGER_SCHEMA
from task_module.task_types.dynamic_replanning.date_validation import check_event_conflicts
from task_module.task_types.dynamic_replanning.route_occupancy import event_for_occupancy, route_boolean_dependencies, route_protection_dependencies, route_episode_protections
from task_module.task_types.dynamic_replanning.construction_retry import construct_at_time
from task_module.task_types.safety_planning.attempt_state import last_attempt, reserve_attempt
from .route_authoring import RouteAuthoring, acquisition_scope


def _release_source(loader: Any, source: dict[str, Any]) -> None:
    """Release a failed source when the loader supports reservation tracking.

    The production SourceLoader always exposes ``release_sample``.  Keeping
    this boundary tolerant also lets lightweight inventory/test loaders model
    sampling without accidentally turning a construction failure into a
    secondary AttributeError.
    """
    release = getattr(loader, "release_sample", None)
    if callable(release):
        release(source)


def generate_formal_families(generator: Any, family_count: int) -> list[BenchmarkTask]:
    """Write one S0 -> S1 episode per verified construction transition."""
    run_id = datetime.now().astimezone().strftime("%Y%m%d_%H%M%S_%f")
    audit_root = Path(generator.output_dir) / "generation_log" / "dynamic_runs" / run_id
    run_state = {"run_id": run_id, "formal_written": 0}
    def persist_audit(name, payload):
        payload = {"run_id": run_id, **payload}
        if name == "dynamic_run.json":
            run_state.update(payload)
            payload = dict(run_state)
        elif name == "dynamic_construction_attempts.json":
            for key in ("formal_written", "source_attempts", "event_calls", "current_stage", "source_task_id"):
                if key in payload:
                    run_state[key] = payload[key]
        write_json(audit_root / name, payload)
        write_json(Path(generator.output_dir) / name, payload)
    persist_audit("dynamic_run.json", {"status": "running", "requested": family_count,
        "world_id": generator.world_id, "city_id": generator.city_id, "city_version": generator.city_version,
        "started_at": datetime.now().astimezone().isoformat()})
    try:
        return _generate_formal_families(generator, family_count, persist_audit)
    except BaseException as exc:
        # Record early loading, date assignment and persistence failures as well
        # as model failures. Never swallow cancellation or change retry policy.
        persist_audit("dynamic_run.json", {
            "status": "interrupted" if isinstance(exc, (KeyboardInterrupt, SystemExit)) else "error",
            "error_type": type(exc).__name__, "reason": str(exc),
            "traceback": traceback.format_exc(),
            "finished_at": datetime.now().astimezone().isoformat(),
        })
        raise


def _generate_formal_families(generator, family_count, persist_audit):
    from .episode_commit import recover_city_commits, commit_episode
    from uuid import uuid4
    persist_audit("dynamic_run.json", {"current_stage": "commit_recovery"})
    recovered = recover_city_commits(Path(generator.output_dir).parent)
    persist_audit("dynamic_run.json", {"recovered_commits": recovered})
    persist_audit("dynamic_run.json", {"current_stage": "source_loading"})
    loader = SourceLoader(
        city_id=generator.city_id,
        admission_mode=generator.pretask_admission,
        require_time_context=generator.require_time_context,
        rng=generator.activate_task_attempt(1, 1),
        benchmark_root=generator.pretask_root,
        world_id=generator.world_id,
        city_version=generator.city_version,
        private_world=generator.world,
        private_characters=generator.characters,
        output_batch=generator.output_dir,
    )
    root = Path(generator.output_dir) / "tasks"
    plan = getattr(generator, 'derivation_plan', {})
    remaining = None
    if plan:
        remaining = {}
        for row in loader.inventory_rows():
            spec = plan.get(row['task_type'], {})
            if spec.get('batch') != row['batch']:
                raise ValueError('Static source batch changed; confirm derivation configuration again')
            target = spec.get('target')
            if isinstance(target, bool) or not isinstance(target, int) or target < 0:
                raise ValueError('Invalid per-type derivation target')
            amount = max(0, target - row['current'])
            if amount > row['available']:
                raise ValueError('Insufficient unused static sources for confirmed target')
            remaining[row['task_type']] = amount
        family_count = min(family_count, sum(remaining.values()))
    root.mkdir(parents=True, exist_ok=True)
    task_index = next_task_index(generator.output_dir)
    tasks: list[BenchmarkTask] = []
    failure_reasons: Counter[str] = Counter()
    ledger = CityEventLedger(Path(generator.output_dir).parent / "city_event_ledger.json", generator.city_id)
    persist_audit("dynamic_run.json", {"current_stage": "client_initialization"})
    construction_client = _build_direction_client(generator)
    direction_agent = P1DirectionAgent(construction_client)
    direction_agent.audit_sink = lambda calls: persist_audit("dynamic_direction_calls.json", {"calls": calls})
    event_agent = DynamicEventAuthorAgent(construction_client)
    attempts = 0
    slot_attempt = last_attempt(Path(generator.output_dir), task_index, [])
    route_authoring = RouteAuthoring(generator)
    route_authoring.audit_sink = lambda rows: persist_audit("dynamic_route_queries.json", {"queries": rows})
    max_attempts = max(family_count * 12, family_count)
    pending_source = None
    rejected_times: set[str] = set()
    construction_audit: list[dict[str, Any]] = []
    stage_audit: list[dict[str, Any]] = []
    def persist_stage_audit():
        payload = {"calls": deepcopy(stage_audit), "count": len(stage_audit)}
        persist_audit("dynamic_stage_calls.json", payload)
    def record_stage(stage, *, source_task_id, family_id=None, context=None,
                     p1_identity=None, input_value=None, output_value=None,
                     error=None):
        row = {
            "stage": stage,
            "source_task_id": source_task_id,
            "scenario_family_id": family_id,
            "p1_identity": deepcopy(p1_identity),
            "input": deepcopy(input_value),
            "output": deepcopy(output_value),
            "error": error,
            "recorded_at": datetime.now().astimezone().isoformat(),
        }
        if context is not None:
            row["time_context"] = deepcopy(context)
        stage_audit.append(row)
        persist_stage_audit()
    while len(tasks) < family_count and attempts < max_attempts:
        attempts += 1
        slot_attempt += 1
        persist_audit("dynamic_run.json", {"current_stage": "source_sampling", "source_attempts": attempts,
                                           "formal_written": len(tasks)})
        loader.rng = generator.activate_task_attempt(task_index, slot_attempt)
        reserve_attempt(Path(generator.output_dir), generator._active_seed_lineage)
        generator.set_cost_unit(f"slot_{task_index:04d}")
        if pending_source is not None:
            source = pending_source
            pending_source = None
        else:
            source = loader.sample(remaining) if remaining is not None else loader.sample()
            rejected_times = set()
        if not source:
            failure_reasons["no_eligible_unused_static_source"] += 1
            break
        record_stage("source_sampling", source_task_id=source.get("task_id"),
                     input_value={"remaining": remaining},
                     output_value={"task_type": source.get("task_type"),
                                   "task_id": source.get("task_id")})
        from .generation_contract import source_contract
        compatibility = source_contract(source)
        record_stage('source_pipeline_contract', source_task_id=source.get('task_id'),
                     input_value={'task_type': source.get('task_type')}, output_value=compatibility)
        if compatibility['status'] == 'blocked':
            failure_reasons[compatibility['reason']] += 1
            construction_audit.append({'task_id': source.get('task_id'),
                'stage': 'source_contract', 'status': 'blocked', 'pipeline_contract': compatibility})
            persist_audit('dynamic_construction_attempts.json', {'attempts': construction_audit})
            # Keep this source sampled for this run; do not repeatedly release it.
            continue
        persist_audit("dynamic_run.json", {"current_stage": "time_assignment",
                                           "source_task_id": source.get("task_id")})
        try:
            region_date_proof = None
            def check_date(candidate: dict[str, Any]) -> dict[str, Any] | None:
                nonlocal region_date_proof
                if str(candidate.get("instruction_time") or "") in rejected_times:
                    return {"status": "rejected", "reason": "construction_window_exhausted"}
                if source.get("task_type") == "region_aware":
                    from .region_constraints import check_source_region_date
                    try:
                        region_date_proof = check_source_region_date(source, candidate)
                    except (KeyError, TypeError, ValueError) as exc:
                        return {"status": "unresolved", "reason": f"region_source_date_evidence:{exc}"}
                    return region_date_proof
                if source.get("task_type") != "route_planning":
                    return None
                route_events = [event for event in ledger.events
                                if (event.get("scope") or {}).get("type") == "route_operation"]
                # Older route events cannot be safely projected back to the
                # shared frozen geometry.  Treat that as unresolved instead
                # of silently pretending the route is unaffected.
                if any(not isinstance(event.get("route_scope"), dict) for event in route_events):
                    return {"status": "unresolved", "reason": "legacy_route_event_scope_missing"}
                prior = [event for event in route_events if event.get("route_scope")]
                if not prior:
                    return {"status": "accepted"}
                try:
                    dependencies = route_protection_dependencies(source, candidate["instruction_time"])
                    events = [event_for_occupancy(source, event) for event in prior]
                except (TypeError, ValueError) as exc:
                    return {"status": "unresolved", "reason": str(exc)}
                if not dependencies:
                    # No route survives the immutable non-time requirements.
                    # A route disruption cannot make that Boolean become true.
                    return {"status": "accepted"}
                result = check_event_conflicts(
                    dependencies=dependencies, events=events,
                    world_binding=source.get("world_binding"),
                    instruction_time=candidate["instruction_time"],
                )
                if result["status"] == "rejected":
                    return {"status": "rejected", "reason": "shared_route_event_overlap"}
                if result["status"] == "unresolved":
                    return {"status": "unresolved", "reason": "shared_route_event_scope_unresolved"}
                return {"status": "accepted"}

            context, time_audit = assign_dynamic_time_context(
                source=source,
                output_root=Path(generator.output_dir),
                rng=loader.rng,
                candidate_checker=check_date,
            )
            if region_date_proof is not None:
                time_audit["region_source_c0"] = region_date_proof
            record_stage("time_assignment", source_task_id=source.get("task_id"),
                         context=context, input_value=source.get("time_context"),
                         output_value={"context": context, "audit": time_audit})
        except DynamicTimeAssignmentError as exc:
            record_stage("time_assignment", source_task_id=source.get("task_id"),
                         input_value=source.get("time_context"), error=str(exc))
            construction_audit.append({"task_id": source.get("task_id"), "stage": "time_assignment",
                                       "status": "unresolved", "reason": str(exc),
                                       "source_time_context": deepcopy(source.get("time_context") or {})})
            persist_audit("dynamic_construction_attempts.json",
                       {"attempts": construction_audit})
            failure_reasons["dynamic_time_assignment_unresolved"] += 1
            if str(exc) != "region_source_date_visibility_missing":
                _release_source(loader, source)
            continue
        if str(context.get("instruction_time") or "") in rejected_times:
            failure_reasons["source_time_candidates_exhausted"] += 1
            _release_source(loader, source)
            continue
        snapshot = deepcopy(source.get("static_app_state") or {})
        if not _valid_snapshot(snapshot) or not context.get("episode_start"):
            failure_reasons["invalid_initial_app_snapshot_or_time_context"] += 1
            _release_source(loader, source)
            continue
        dynamic_source = deepcopy(source)
        dynamic_source["time_context"] = context
        family_id = generator._scenario_family_id(dynamic_source, task_index)
        try:
            prior_events = _local_prior_events(ledger, dynamic_source, context)
            prior_protections = _local_prior_protections(ledger, dynamic_source, context)
        except ValueError:
            failure_reasons["dynamic_prior_history_unresolved"] += 1
            _release_source(loader, source)
            continue
        dynamic_source["_construction_retry"] = {}
        cached_direction = _CachedDirectionAgent(direction_agent)

        def select_target(excluded):
            dynamic_source["_construction_retry"]["excluded"] = excluded
            with acquisition_scope(route_authoring):
                target = select_fixed_target(dynamic_source, rng=loader.rng, direction_agent=cached_direction,
                                             require_updated_pipeline=True)
                if target.get("valid") and not target.get('target_constraint_construction') and target.get('stage') not in {'fixed_safety_target_group', 'fixed_region_target_group', 'region_target_c1_constructed'}:
                    route_authoring.supplement_selected(dynamic_source, target)
                record_stage("p1_selection", source_task_id=source.get("task_id"),
                             family_id=family_id, input_value={"excluded": sorted(excluded)},
                             output_value=target,
                             p1_identity=(target.get("target_selection") or {}).get("selected_p1_identity"))
                if target.get('valid') and target.get('stage') == 'fixed_safety_target_group':
                    raise ValueError('safety_c1_ready_but_event_stage_not_connected')
                if target.get('valid') and target.get('stage') == 'fixed_region_target_group':
                    raise ValueError('region_fixed_group_ready_but_c1_stage_not_connected')
                if target.get('reason') == 'c1_route_evidence_unresolved':
                    from .route_authoring import RouteAcquisitionError
                    raise RouteAcquisitionError(target['reason'])
                if target.get('reason') == 'c1_comparison_evidence_unresolved':
                    raise ValueError(target['reason'])
                return target

        def event_source_for(target):
            if (dynamic_source.get('task_type') == 'region_aware'
                    and target.get('stage') == 'region_target_c1_constructed'):
                from .region_event_input import prepare_event_source
                return prepare_event_source(dynamic_source, target)
            if (dynamic_source.get('task_type') == 'safety_planning'
                    and target.get('stage') == 'safety_target_c1_constructed'):
                from .safety_author_input import prepare_event_source
                return prepare_event_source(dynamic_source, target)
            return dynamic_source

        def author_target(target, feedback):
            author_source = event_source_for(target)
            coloring = prior_protections
            if dynamic_source.get("task_type") in {"multi_entity", "itinerary", "region_aware", "safety_planning"}:
                from .multi_entity_history import local_coloring
                coloring = local_coloring(author_source, target, context, ledger)
            persist_audit("dynamic_construction_attempts.json",
                       {"attempts": construction_audit, "current_stage": "event_author",
                        "source_task_id": source.get("task_id"), "time_context": context,
                         "fixed_p1": target.get("target_selection"), "feedback": feedback})
            event_agent.audit_sink = lambda calls: persist_audit("dynamic_event_calls.json", {"calls": calls})
            with acquisition_scope(route_authoring):
                checked = author_and_verify_transition(
                    author_source, target, family_id=family_id, agent=event_agent,
                    relevant_prior_events=prior_events, relevant_prior_protections=coloring,
                    construction_feedback=feedback)
            record_stage("event_replay_gt", source_task_id=source.get("task_id"),
                         family_id=family_id, p1_identity=(target.get("target_selection") or {}).get("selected_p1_identity"),
                         context=context, input_value={"feedback": feedback}, output_value=checked)
            checked["_call_index"] = len(event_agent.calls)
            return checked

        attempt_audit = {"task_id": source.get("task_id"), "time_context": deepcopy(context), "targets": []}
        construction_audit.append(attempt_audit)
        def observe_stage(row):
            attempt_audit.setdefault("stage_trace", []).append(row)
            persist_audit("dynamic_construction_attempts.json",
                       {"attempts": construction_audit, "current_stage": row,
                        "requested": family_count, "formal_written": len(tasks),
                         "source_attempts": attempts, "event_calls": len(event_agent.calls)})
        def set_author_context(p1_attempt, proposal_attempt, target, feedback):
            event_agent.audit_context = {
                "source_task_id": source.get("task_id"),
                "scenario_family_id": family_id,
                "p1_identity": deepcopy((target.get("target_selection") or {}).get("selected_p1_identity")),
                "p1_attempt": p1_attempt,
                "proposal_attempt": proposal_attempt,
                "feedback_count": len(feedback),
            }
        def preflight_target(target):
            result = _preflight_target(ledger, event_source_for(target), target, context)
            record_stage("history_preflight", source_task_id=source.get("task_id"),
                         family_id=family_id, context=context,
                         p1_identity=(target.get("target_selection") or {}).get("selected_p1_identity"),
                         input_value=target, output_value=result)
            return result
        def stage_transition(transition):
            result = _stage_transition_in_ledger(
                ledger, transition, time_context=context, source=event_source_for(transition))
            record_stage("history_commit_check", source_task_id=source.get("task_id"),
                         family_id=family_id, context=context,
                         p1_identity=(transition.get("target_selection") or {}).get("selected_p1_identity"),
                         input_value=transition, output_value={"error": result[2]})
            return result
        try:
            outcome = construct_at_time(
                select_target=select_target,
                preflight=preflight_target,
                author=author_target,
                stage=stage_transition,
                audit=attempt_audit["targets"],
                observer=observe_stage,
                author_context=set_author_context,
            )
        except Exception as exc:
            record_stage("construction", source_task_id=source.get("task_id"),
                         family_id=family_id, context=context, input_value=attempt_audit,
                         error=str(exc))
            persist_audit("dynamic_run.json", {"status": "error", "requested": family_count,
                "formal_written": len(tasks), "source_task_id": source.get("task_id"),
                "error_type": type(exc).__name__, "reason": str(exc),
                "finished_at": datetime.now().astimezone().isoformat()})
            raise
        finally:
            persist_audit("dynamic_construction_attempts.json",
                       {"attempts": construction_audit, "requested": family_count,
                        "formal_written": len(tasks), "source_attempts": attempts,
                        "event_calls": len(event_agent.calls)})
            persist_audit("dynamic_event_calls.json",
                       {"calls": event_agent.calls})
        dynamic_source.pop("_construction_retry", None)
        if outcome["status"] != "accepted":
            record_stage("construction_outcome", source_task_id=source.get("task_id"),
                         family_id=family_id, context=context, input_value=attempt_audit,
                         output_value=outcome)
            failure_reasons[str(outcome.get("reason") or "construction_window_exhausted")] += 1
            if outcome['status'] == 'next_source':
                # Keep the source reserved only for this loader/run so that
                # sampling advances to another source; do not alter static GT
                # or permanently occupy a derived-task slot.
                pending_source = None
                rejected_times.clear()
                continue
            rejected_times.add(str(context.get("instruction_time") or ""))
            pending_source = source
            continue
        transition, staged_ledger = outcome["transition"], outcome["transaction"]
        dynamic_source = event_source_for(transition)
        persist_audit("dynamic_run.json", {"current_stage": "episode_write"})
        route_authoring.persist()
        staging_root = Path(generator.output_dir) / "candidates" / "pending" / uuid4().hex
        task = _write_episode(
            generator, staging_root, dynamic_source, context, snapshot, transition, family_id, task_index,
            time_audit=time_audit,
        )
        if task is not None:
            persist_audit("dynamic_run.json", {"current_stage": "ledger_write"})
            commit_episode(generator.output_dir,
                           staging_root / make_folder_name(task_index, task.task_id), staged_ledger)
            ledger = staged_ledger
            record_stage("episode_write", source_task_id=source.get("task_id"),
                         family_id=family_id, context=context,
                         p1_identity=(transition.get("target_selection") or {}).get("selected_p1_identity"),
                         output_value={"task_id": task.task_id})
            tasks.append(task)
            if remaining is not None:
                remaining[source['task_type']] -= 1
            task_index += 1
            slot_attempt = last_attempt(Path(generator.output_dir), task_index, [])
        else:
            failure_reasons["task_contract_or_persistence_rejection"] += 1
            _release_source(loader, source)
    persist_audit("dynamic_run.json", {"current_stage": "diagnostics_write", "formal_written": len(tasks)})
    _write_generation_diagnostics(
        generator, loader, tasks, attempts, max_attempts, failure_reasons, ledger,
    )
    persist_audit("dynamic_construction_attempts.json",
               {"attempts": construction_audit, "requested": family_count,
                "formal_written": len(tasks), "source_attempts": attempts,
                "event_calls": len(event_agent.calls), "status": "completed" if len(tasks) == family_count else "incomplete",
                "failure_reasons": dict(failure_reasons)})
    persist_audit("dynamic_run.json", {"status": "completed" if len(tasks) == family_count else "incomplete",
        "requested": family_count, "formal_written": len(tasks), "source_attempts": attempts,
        "event_calls": len(event_agent.calls), "failure_reasons": dict(failure_reasons),
        "finished_at": datetime.now().astimezone().isoformat()})
    return tasks


class _CachedDirectionAgent:
    """Keep the first Agent direction across distinct P1s at the same time."""

    def __init__(self, delegate):
        self.delegate = delegate
        self.value = None

    def choose(self, payload, *, feedback=None):
        if feedback is not None:
            self.value = self.delegate.choose(payload, feedback=feedback)
        elif self.value is None:
            self.value = self.delegate.choose(payload)
        return deepcopy(self.value)


def _preflight_target(ledger, source, target, context):
    """P0 conflicts retreat in time; target-specific conflicts retreat to P1."""
    # Old protections constrain new events, not this task's dependencies.
    # They are checked against authored events during staging instead.
    if not ledger.events:
        return {"status": "accepted"}
    if source.get("task_type") in {"multi_entity", "itinerary", "region_aware", "safety_planning"}:
        from .multi_entity_history import preflight
        return preflight(source, target, context, ledger)
    if source.get("task_type") != "route_planning":
        raise ValueError("dynamic_non_route_dependency_preflight_unresolved")
    baseline = target.get("baseline_solution") or {}
    uses = route_boolean_dependencies(
        source, context["instruction_time"],
        selected_route_ids=baseline.get("route_ids") if baseline.get("expected_feasible") else None,
        checkpoint_time=context.get("request_time") or context.get("episode_start"),
    )
    previous = [event_for_occupancy(source, event) for event in ledger.events
                if (event.get("scope") or {}).get("type") == "route_operation"]
    if uses and previous:
        checked = check_event_conflicts(dependencies=uses, events=previous,
                                        world_binding=source.get("world_binding"))
        if checked["status"] == "unresolved":
            raise ValueError(f"dynamic_initial_route_preflight_unresolved:{checked['issues']}")
        if checked["status"] == "rejected":
            return {"status": "next_time", "reason": "prior_event_affects_initial_p0",
                    "conflicts": checked["conflicts"]}
    return {"status": "accepted"}


def _local_prior_events(
    ledger: CityEventLedger, source: dict[str, Any], context: dict[str, Any],
) -> list[dict[str, Any]]:
    """Give event authoring only history touching this source's local identities."""
    gt = source.get("gt") or {}
    from .identity_dependencies import source_identity_refs
    refs = source_identity_refs(source)
    places = [*(gt.get("candidate_places") or gt.get("candidate_restaurants") or []),
              *(p for p in ((gt.get('safety_choice') or {}).get('world') or {}).get('places', [])
                if p['place_id'] in gt['safety_choice']['activity_place_ids']),
              *(gt.get("core_places") or []), *(gt.get("alternatives") or []),
              *(gt.get("dynamic_source_graph") or {}).get("main_pois", [])]
    if isinstance(gt.get("risky_target"), dict):
        places.append(gt["risky_target"])
    for menu in gt.get("menus") or []:
        for collection in ("required_slots", "optional_slots"):
            for slot in menu.get(collection) or []:
                places.extend(slot.get("candidates") or [])
    for place in places:
        if not isinstance(place, dict):
            continue
        if place.get("place_id"):
            refs.add(("service", str(place["place_id"])))
        if place.get("district_id"):
            refs.add(("district", str(place["district_id"])))
    start = str(context.get("request_time") or context.get("episode_start") or "")
    return ledger.relevant_events(start, refs, 14 * 24 * 60)


def _local_prior_protections(
    ledger: CityEventLedger, source: dict[str, Any], context: dict[str, Any],
) -> list[dict[str, Any]]:
    """Private local coloring; staging still rechecks every committed record."""
    if source.get("task_type") != "route_planning":
        return []
    from task_module.task_types.safety_planning.occupancy import geometry
    from shapely.ops import unary_union
    from task_module.task_types.dynamic_replanning.date_validation import _instant, _window

    binding = source.get("world_binding")
    if not binding:
        raise ValueError("route history screening lacks frozen world binding")
    request = _instant(context.get("request_time") or context.get("episode_start"))
    instruction = str(context.get("instruction_time") or "")
    routes = route_boolean_dependencies(source, instruction)
    if not routes:
        return []
    from .decision_window import decision_end
    end = _instant(decision_end(context))
    if end is None or end <= request:
        raise ValueError("route history screening lacks an ordered use window")
    # The envelope recalls nearby history before the author chooses an event
    # scope. A direct route intersection would omit nearby circles/sections.
    envelope = unary_union([geometry(row["geometry"]) for row in routes]).envelope
    from .multi_entity_history import planning_history_events
    prior_events = [row for row in planning_history_events(source, ledger.events, context, routes)
                    if not row.get("identity_scope")]
    local = []
    for row in [*ledger.protections, *prior_events]:
        if row.get("identity_scope"):
            continue
        if row.get("world_binding") != binding:
            continue
        is_event = bool(row.get("event_id"))
        start, stop, point = _window(row, event=is_event)
        relevant_time = request <= start <= end if point else start <= end and (stop is None or request < stop)
        if not relevant_time:
            continue
        if not envelope.intersects(geometry(row.get("geometry"))):
            continue
        local.append({key: deepcopy(row[key]) for key in (
            "ref", "owner_task_id", "geometry", "world_binding", "active_window", "task_time"
        ) if key in row})
    return local


def _build_direction_client(generator: Any) -> Any:
    """Create the configured construction Agent client when LLM use is enabled."""
    if not bool(getattr(generator, "use_llm_prompt", True)):
        return None
    from shared.config_loader import PipelineConfig
    from shared.llm_client import OpenAICompatibleChatClient
    # Configuration/provider initialization is not candidate exhaustion.
    config = PipelineConfig(generator.config_yaml)
    endpoint_name = config.stage_model(generator.stage_model_key)
    endpoint = config.model_endpoint(endpoint_name)
    return OpenAICompatibleChatClient(
        base_url=str(endpoint.get("base_url") or ""),
        api_key=str(endpoint.get("api_key") or ""),
        model=str(endpoint.get("model") or ""),
        timeout_seconds=int(endpoint.get("request_timeout_seconds") or 90),
        endpoint_name=endpoint_name,
        pricing_reference=endpoint.get("pricing_reference"),
    )


def _stage_transition_in_ledger(
    ledger: CityEventLedger, transition: dict[str, Any],
    *, time_context: dict[str, Any] | None = None,
    source: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], CityEventLedger, str]:
    """Register a transition transactionally before writing its task folder."""
    request_time: datetime | None = None
    if time_context:
        raw_request = time_context.get("request_time") or time_context.get("episode_start")
        try:
            request_time = datetime.fromisoformat(str(raw_request).replace("Z", "+00:00"))
            if request_time.tzinfo is None or request_time.utcoffset() is None:
                raise ValueError("request time must have a UTC offset")
        except (TypeError, ValueError):
            return transition, ledger, "dynamic_request_time_invalid"
    # The authored chain is an occurrence timeline.  Do not silently sort it
    # here: doing so could change the meaning of causal parents and impacts.
    previous_time: datetime | None = None
    for event in transition.get("events") or []:
        try:
            instant = datetime.fromisoformat(str(event["activation_time"]).replace("Z", "+00:00"))
            if instant.tzinfo is None or instant.utcoffset() is None:
                raise ValueError("event activation time must have a UTC offset")
            if previous_time is not None and instant < previous_time:
                return transition, ledger, "event_chain_not_in_occurrence_order"
            if request_time is not None and instant <= request_time:
                return transition, ledger, "event_not_after_initial_plan"
        except (KeyError, TypeError, ValueError):
            return transition, ledger, "event_chain_activation_time_invalid"
        previous_time = instant
    staged = CityEventLedger(ledger.path, ledger.city_id)
    staged.events = deepcopy(ledger.events)
    staged.protections = deepcopy(ledger.protections)
    updated = deepcopy(transition)
    if source is not None and source.get("task_type") in {"itinerary", "region_aware", "safety_planning"}:
        from .multi_entity_history import check_and_stage
        error = check_and_stage(source, updated, ledger, staged, time_context or {})
        if error:
            return updated, ledger, error
    if source is not None and source.get("task_type") == "multi_entity":
        from .multi_entity_route_evidence import tied_commute_routes
        gt = source.get("gt") or {}
        selected = (updated.get("post_event_solution") or {}).get("place_id")
        venues = gt.get("candidate_places") or gt.get("candidate_restaurants") or []
        venue = next((row for row in venues if row.get("place_id") == selected), None)
        if venue is None:
            raise ValueError("multi_route_evidence_verified_target_missing")
        people = (updated.get("post_event_solver_input") or {}).get("participants")
        if not isinstance(people, list) or not people:
            raise ValueError("multi_route_evidence_verified_participants_missing")
        from .source_route_effects import project_source
        updated["commute_route_evidence"] = tied_commute_routes(
            project_source(source, updated.get("events") or [], updated.get("effect_use_time")),
            participants=people, venue=venue,
            requirements=((updated.get("post_event_solver_input") or {}).get("scenario") or {}).get(
                "dynamic_public_requirements"))
        from .multi_entity_history import check_and_stage
        error = check_and_stage(source, updated, ledger, staged, time_context or {})
        if error:
            return updated, ledger, error
    if source is not None and source.get("task_type") == "route_planning":
        try:
            protection_rows = route_episode_protections(source, updated, time_context or {})
            route_events = [event for event in updated.get("events") or []
                            if (event.get("scope") or {}).get("type") == "route_operation"]
            own_events = [event_for_occupancy(source, event) for event in route_events]
            prior_route_events = [event for event in ledger.events
                                  if (event.get("scope") or {}).get("type") == "route_operation"]
            prior_occupancy = [event_for_occupancy(source, event) for event in prior_route_events]
            if protection_rows and prior_occupancy:
                old_check = check_event_conflicts(
                    dependencies=protection_rows, events=prior_occupancy,
                    world_binding=source.get("world_binding"),
                )
                if old_check["status"] != "accepted":
                    return transition, ledger, ("dynamic_prior_event_affects_new_task"
                                                if old_check["status"] == "rejected"
                                                else "dynamic_prior_route_event_unresolved")
            if protection_rows and own_events:
                own_check = check_event_conflicts(
                    dependencies=protection_rows, events=own_events,
                    world_binding=source.get("world_binding"),
                )
                # The current task intentionally changes its own route state;
                # only malformed source geometry/time is an error here.
                if own_check["status"] == "unresolved":
                    return transition, ledger, "dynamic_route_protection_unresolved"
            from .date_validation import _instant, _window, _overlaps
            from task_module.task_types.safety_planning.occupancy import geometry
            search_routes = route_boolean_dependencies(source, (time_context or {})["instruction_time"])
            start = _instant((time_context or {}).get("request_time") or (time_context or {}).get("episode_start"))
            from .decision_window import decision_end
            end = _instant(decision_end(time_context or {}))
            local_coloring = _local_prior_protections(ledger, source, time_context or {})
            from .multi_entity_history import event_record
            prior_spatial_events = [row for event in ledger.events
                                    if (row := event_record(source, event)) is not None
                                    and not row.get("identity_scope")]
            for prior in [*ledger.protections, *prior_spatial_events]:
                if prior.get("identity_scope"):
                    continue
                if prior.get("world_binding") != source.get("world_binding"):
                    continue
                if not own_events:
                    break
                old_window = _window(prior, event=bool(prior.get("event_id")))
                old_start, old_end, point = old_window
                in_window = (start <= old_start < end if point else
                             old_start < end and (old_end is None or start < old_end))
                old_shape = geometry(prior["geometry"])
                hits = []
                for event in own_events:
                    event_window = _window(event, event=True)
                    overlaps = (_overlaps(old_window, event_window) if point else
                                event_window[0] < (old_end or datetime.max.replace(tzinfo=old_start.tzinfo))
                                and (event_window[1] is None or old_start < event_window[1]))
                    if (in_window or overlaps) and old_shape.intersects(geometry(event["geometry"])):
                        hits.append({"event_ref": event["ref"], "prior_ref": prior["ref"],
                                     "current_scope": event.get("route_scope"),
                                     "current_geometry": event["geometry"]})
                if hits:
                    blocked = deepcopy(transition)
                    from .event_feedback import conflict_feedback
                    first_event = next(row for row in own_events if row["ref"] == hits[0]["event_ref"])
                    blocked["_history_conflict"] = {
                        "owner_task_id": prior.get("owner_task_id"),
                        "dependency_ref": prior.get("ref"),
                        "conflicts": hits,
                        "current_scope": hits[0]["current_scope"],
                        "current_geometry": hits[0]["current_geometry"],
                        "coloring_labels": [f"P{i + 1}" for i, row in enumerate(local_coloring)
                                            if row.get("ref") == prior.get("ref")],
                        **conflict_feedback(first_event, prior, transition["events"],
                                            transition.get("_author_coloring", local_coloring)),
                    }
                    return blocked, ledger, "dynamic_history_protection_conflict"
        except (TypeError, ValueError) as exc:
            return transition, ledger, f"dynamic_route_protection_unresolved:{exc}"
        staged.protections.extend({**row, "owner_task_id": str(source.get("task_id") or "")}
                                  for row in protection_rows)
    id_map: dict[str, str] = {}
    canonical_events: list[dict[str, Any]] = []
    for raw_event in updated.get("events") or []:
        event = deepcopy(raw_event)
        # Every event in the shared city ledger must be bound to the frozen
        # world/city version of the task that authored it.  Some authoring
        # paths already materialize this field, but the ledger writer is the
        # final common boundary and must not persist an unbound event that the
        # runtime will later filter out.
        if source and source.get("world_binding") and not event.get("world_binding"):
            event["world_binding"] = source["world_binding"]
        event["causal_parents"] = [
            id_map.get(str(parent), str(parent))
            for parent in event.get("causal_parents", []) or []
        ]
        original_id = str(event.get("event_id") or "")
        canonical, disposition = staged.register(event)
        if disposition == "conflict":
            return transition, ledger, "city_event_ledger_conflict"
        id_map[original_id] = str(canonical.get("event_id") or original_id)
        canonical_events.append(canonical)
    validation = staged.validate()
    if not validation.get("valid"):
        return transition, ledger, "city_event_ledger_invalid"
    updated["events"] = canonical_events
    for key in ("impact",):
        if isinstance(updated.get(key), dict):
            event_id = str(updated[key].get("event_id") or "")
            updated[key]["event_id"] = id_map.get(event_id, event_id)
    for impact in updated.get("event_impacts") or []:
        if isinstance(impact, dict):
            event_id = str(impact.get("event_id") or "")
            impact["event_id"] = id_map.get(event_id, event_id)
    return updated, staged, ""


def _write_generation_diagnostics(
    generator: Any, loader: SourceLoader, tasks: list[BenchmarkTask], attempts: int,
    max_attempts: int, failure_reasons: Counter[str], ledger: CityEventLedger,
) -> None:
    payload = {
        "schema_version": "geoword.dynamic_generation_diagnostics.v1",
        "city_id": generator.city_id,
        "world_id": generator.world_id,
        "city_version": generator.city_version,
        "requested_count": int(getattr(generator, "_requested_count", len(tasks)) or len(tasks)),
        "generated_count": len(tasks),
        "attempt_count": attempts,
        "max_attempts": max_attempts,
        "source_inventory": loader.count_available() if hasattr(loader, "count_available") else {},
        "source_admission": generator.pretask_admission,
        "source_admission_scope": "static_source_integrity_only",
        "derivation_plan": getattr(generator, 'derivation_plan', {}),
        "source_batches": dict(getattr(loader, 'source_batches', {})),
        "construction_failures": dict(sorted(failure_reasons.items())),
        "rejection_reasons": dict(sorted(failure_reasons.items())),
    }
    write_json(Path(generator.output_dir) / "dynamic_generation_diagnostics.json", payload)
    write_json(Path(generator.output_dir) / "city_event_ledger.json", {
        "schema_version": LEDGER_SCHEMA,
        "city_id": ledger.city_id,
        "events": ledger.events,
        "protections": ledger.protections,
        "validation": ledger.validate(),
    })


def _write_episode(generator: Any, root: Path, source: dict[str, Any], context: dict[str, Any],
                   snapshot: dict[str, Any], transition: dict[str, Any], family_id: str,
                   ordinal: int, *, time_audit: dict[str, Any] | None = None) -> BenchmarkTask | None:
    events = list(transition.get("events") or [])
    request = build_proof_request(
        source_task=source, scenario_family_id=family_id, dynamic_level="episode", events=events,
    )
    proof = {
        "schema_version": request["schema_version"],
        "source": request["source"],
        "scenario_family_id": family_id,
        "dynamic_level": "episode",
        "materialized_event_graph_sha256": request["materialized_event_graph_sha256"],
        "claims": dict(request["required_claims"]),
        "baseline_solution": dict(transition["baseline_solution"]),
        "post_event_solution": dict(transition["post_event_solution"]),
        "event_impacts": [
            dict(impact)
            for impact in transition.get("event_impacts", [transition["impact"]])
        ],
        "target_selection": deepcopy(transition.get("target_selection") or {}),
        "dependency_difference": deepcopy(transition.get("dependency_difference") or {}),
        "constraint_transition": deepcopy(transition.get("constraint_transition") or {}),
        "forward_verification": deepcopy(transition.get("forward_verification") or {}),
    }
    task_id = f"task_{generator.city_id}_dynamic_replanning_{ordinal:04d}"
    task = BenchmarkTask(
        task_id=task_id,
        task_type="dynamic_replanning",
        difficulty="dynamic",
        city_id=generator.city_id,
        variant="",
        generated_at=generator.generated_at,
        user_prompt=_public_prompt(str(source.get("user_prompt") or "")),
        summary={
            "scenario_family_id": family_id,
            "event_count": len(events),
            "base_task_type": transition["base_task_type"],
            "comparison_unit": "static_control_dynamic_episode",
        },
        world_slice_summary=WorldSliceSummary(),
        metadata={"world_id": generator.world_id, "city_version": generator.city_version},
    )
    folder = root / make_folder_name(ordinal, task_id)
    folder.mkdir(parents=True, exist_ok=False)
    write_json(folder / "task.json", {
        "task_id": task.task_id,
        "task_type": task.task_type,
        "difficulty": task.difficulty,
        "city_id": task.city_id,
        "generated_at": task.generated_at,
        "user_prompt": task.user_prompt,
        "summary": task.summary,
        "time_context": context,
    })
    private = dict(source.get("gt") or {})
    private.update({
        "task_id": task_id,
        "task_type": "dynamic_replanning",
        "time_context": context,
        "source_task": request["source"],
        "counterfactual_proof": proof,
        "scenario_family_id": family_id,
        "dynamic_constraint_overlay": transition["post_event_solver_input"],
    })
    _ensure_event_service_projections(snapshot, events)
    write_json(folder / "task_sandbox.json", private)
    write_json(folder / "static_app_state.json", snapshot)
    write_json(folder / "env_events.json", {
        "schema_version": "geoword.dynamic_events.v2",
        "scenario_family_id": family_id,
        "env_events": events,
    })
    write_json(folder / "judge_sequence.json", _judge_sequence(events))
    write_json(folder / "counterfactual_proof_request.json", request)
    write_json(folder / "counterfactual_proof.json", proof)
    write_json(folder / "world_slice.json", source.get("world_slice") or {})
    write_json(folder / "dynamic_private_audit.json", {
        "scenario_family_id": family_id,
        "time_allocation": deepcopy(time_audit or {}),
        "construction_model": "fixed_random_p1_constraint_delta.v2",
        "baseline_solution": transition["baseline_solution"],
        "post_event_solution": transition["post_event_solution"],
        "event_impacts": transition.get("event_impacts", [transition["impact"]]),
        "constraint_states": transition.get("constraint_states", {}),
        "target_selection": transition.get("target_selection", {}),
        "dependency_difference": transition.get("dependency_difference", {}),
        "constraint_transition": transition.get("constraint_transition", {}),
        "forward_verification": transition.get("forward_verification", {}),
        "itinerary_schedule_calculation": deepcopy(transition.get('itinerary_schedule_audit') or []),
        "target_constraint_construction": deepcopy(transition.get('_target_constraint_construction')),
        "commute_route_evidence": deepcopy(transition.get("commute_route_evidence") or []),
        "gt_protection": deepcopy(transition.get("gt_protection")),
        "compiled_gt_protection": deepcopy(transition.get("compiled_gt_protection") or []),
    })
    report = generator.finalize_task_folder(folder)
    if report.get("valid"):
        return task
    return None


def _valid_snapshot(snapshot: dict[str, Any]) -> bool:
    apps = snapshot.get("apps", {}) if isinstance(snapshot, dict) else {}
    return bool(
        snapshot.get("schema_version") == "geoword.static_app_state.v1"
        and snapshot.get("lifecycle") == "episode_start_frozen"
        and isinstance(apps, dict)
        and "MapApp" not in apps
    )


def _ensure_event_service_projections(snapshot: dict[str, Any], events: list[dict[str, Any]]) -> None:
    """Ensure an event-modified service is observable by its public identity.

    This is a minimal App-state projection, not a candidate directory: there is
    no search endpoint and no storage identifier is copied to the projection.
    """
    apps = snapshot.setdefault("apps", {})
    services_state = apps.setdefault("LocalServiceApp", {"services": []})
    services = services_state.setdefault("services", [])
    if not isinstance(services, list):
        services_state["services"] = services = []
    for event in events:
        if event.get("app") != "LocalServiceApp":
            continue
        scope = event.get("public_scope") or {}
        name = str(scope.get("name") or "")
        location = scope.get("location")
        if not name or not isinstance(location, dict):
            continue
        exists = any(
            isinstance(service, dict) and service.get("name") == name
            and service.get("location") == location
            for service in services
        )
        if not exists:
            services.append({"name": name, "location": dict(location)})


def _judge_sequence(events: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "schema_version": "geoword.dynamic_judge.v2",
        "completion_policy": "all_materialized_events_before_final_answer",
        "checkpoints": [
            {
                "event_id": event["event_id"],
                "activation_time": event["activation_time"],
                "app": event["app"],
                "scope": event["scope"],
                "state_field": event["state_field"],
                "required_observation": event["observability"],
            }
            for event in events
        ],
        "requirements": {
            "initial_plan_required": True,
            "all_events_must_apply_before_final_answer": True,
            "public_observation_must_match_app_transition": True,
        },
    }


def _public_prompt(source_prompt: str) -> str:
    """Preserve the source request; runtime instructions are not user prose."""
    return source_prompt
