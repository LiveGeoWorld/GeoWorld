"""Confirmed construction budgets; infrastructure errors propagate to the caller."""

from copy import deepcopy
import json
import time
from datetime import datetime


def identity_key(identity):
    return json.dumps(identity, sort_keys=True, separators=(",", ":"))


def construct_at_time(*, select_target, preflight, author, stage, audit, observer=None,
                      author_context=None):
    """Three distinct P1s, each with three complete chain proposals at most.

    The selector owns fixed complexity/direction and receives exclusions. Failed
    chain state is never reused; stage returns an isolated transaction. Callback
    exceptions are runtime/development errors, not failed construction attempts.
    """
    def call(name, function, *args):
        started = time.monotonic()
        row = {"stage": name, "status": "running", "started_at": datetime.now().astimezone().isoformat()}
        if observer:
            observer(deepcopy(row))
        try:
            result = function(*args)
        except Exception as exc:
            row.update(status="error", error_type=type(exc).__name__, reason=str(exc))
            raise
        else:
            row["status"] = "completed"
            if isinstance(result, dict):
                row.update({key: result[key] for key in ("valid", "reason") if key in result})
                if "status" in result:
                    row["outcome"] = result["status"]
            return result
        finally:
            row.update(finished_at=datetime.now().astimezone().isoformat(), duration_s=time.monotonic() - started)
            if observer:
                observer(deepcopy(row))

    excluded = set()
    for target_number in range(1, 4):
        target = call("p1_selection", select_target, excluded)
        if not target.get("valid"):
            if target.get('next_action') == 'next_source':
                return {'status': 'next_source', 'reason': target.get('reason'),
                        'selection_failure': target, 'audit': audit}
            return {"status": "next_time", "reason": target.get("reason"), "audit": audit}
        identity = (target.get("target_selection") or {}).get("selected_p1_identity")
        if not identity:
            raise ValueError("P1 selector returned no identity")
        key = identity_key(identity)
        if key in excluded:
            raise ValueError("P1 selector repeated an excluded identity")
        excluded.add(key)
        checked = call("history_preflight", preflight, target)
        entry = {"p1_attempt": target_number, "p1": deepcopy(identity),
                 "preflight": deepcopy(checked), "proposals": []}
        audit.append(entry)
        if checked["status"] == "next_time":
            return {"status": "next_time", "reason": checked.get("reason"), "audit": audit}
        if checked["status"] == "next_p1":
            continue
        if checked["status"] != "accepted":
            raise ValueError(f"Unresolved construction preflight: {checked}")
        feedback = []
        for proposal_number in range(1, 4):
            if author_context:
                author_context(target_number, proposal_number, target, feedback)
            transition = call("event_author_replay_gt", author, target, deepcopy(feedback))
            if not transition.get("valid"):
                failure = {"reason": transition.get("reason", "event_construction_failed"),
                           "stage": transition.get("failure_stage", "event_replay_and_gt"),
                           "issues": deepcopy(transition.get("issues") or [])}
            else:
                transition, transaction, error = call("history_commit_check", stage, transition)
                if not error:
                    entry["proposals"].append({"attempt": proposal_number, "status": "accepted",
                                               "call_index": transition.get("_call_index")})
                    return {"status": "accepted", "transition": transition,
                            "transaction": transaction, "audit": audit}
                if "unresolved" in error or error in {
                    "city_event_ledger_invalid", "dynamic_request_time_invalid",
                }:
                    raise ValueError(error)
                failure = {"reason": error, "conflict": deepcopy(transition.get("_history_conflict") or {})}
                if error == "dynamic_prior_event_affects_selected_p1":
                    entry["proposals"].append({"attempt": proposal_number, "status": "next_p1", **failure})
                    break
                if error == "dynamic_prior_event_affects_new_task":
                    entry["proposals"].append({"attempt": proposal_number, "status": "next_time", **failure})
                    return {"status": "next_time", **failure, "audit": audit}
            if not failure.get("issues") and not failure.get("conflict"):
                from .event_feedback import chain_issue
                failure["issues"] = [chain_issue(failure["reason"], failure.get("stage", "history_commit"))]
            entry["proposals"].append({"attempt": proposal_number, "status": "rejected", **failure,
                                       "call_index": transition.get("_call_index"),
                                       "raw_output": deepcopy(transition.get("_attempt_output")),
                                       "itinerary_schedule_calculation": deepcopy(transition.get('itinerary_schedule_audit')),
                                       "events": deepcopy(transition.get("events")
                                                          or transition.get("_attempt_events") or [])})
            feedback.append(failure)
    return {"status": "next_time", "reason": "p1_attempts_exhausted", "audit": audit}
