"""Evaluation measurements derived from saved plans and execution traces."""

import json
from collections import Counter, defaultdict
from math import ceil

from literature_rag.application.evidence_acceptance import EVIDENCE_LOOKUP_TOOLS
from literature_rag.application.question_intent import PLAN_TOOL, PUBLISH_TOOL, usable
from literature_rag.application.unified_research import extract_research_submission

PHASES = ("planning", "execution", "answer")
REQUIREMENT_CATEGORIES = {"evidence", "reasoning", "output"}
TELEMETRY_VERSION = 4
PLANNING_STAGES = {"route", "route_format_repair", "initial_empty_retry", "initial_format_repair"}
INITIAL_REPAIR_STAGES = {"initial_empty_retry", "initial_format_repair"}
INITIAL_PLAN_STAGES = {"decide"} | INITIAL_REPAIR_STAGES
FINAL_STAGES = {"finalize", "review", "citation_repair", "result_repair", "research_format_repair", "synthesis_review",
                "synthesis_review_format_repair", "synthesis"}
TOOL_ROLES = {tool: role for role, tools in EVIDENCE_LOOKUP_TOOLS.items() for tool in tools}
DEPENDENCY_ERRORS = {"workflow_task_not_ready"}
INVALID_ERRORS = DEPENDENCY_ERRORS | {
    "tool_not_allowed", "workflow_task_unknown", "workflow_tool_kind_mismatch", "workflow_directory_required",
    "workflow_paper_scope", "workflow_binding_is_fixed", "invalid_workflow_action", "invalid_arguments", "duplicate_call",
    "tool_budget", "search_budget", "paper_query_budget", "context_budget", "non_retryable_failure",
    "parameters_not_corrected", "transient_retry_exhausted",
}


def token_usage(calls):
    totals = {phase: dict(calls=0, input=0, output=0, missing_input=0, missing_output=0) for phase in PHASES}
    for index, call in enumerate(calls):
        stage = call.get("stage")
        phase = "planning" if stage in PLANNING_STAGES or (index == 0 and stage == "decide") else "execution"
        if stage in FINAL_STAGES or call.get("phase") == "answer":
            phase = "answer"
        elif index and stage in {"decide", "followup_tool_format_repair"} and not call.get("calls"):
            text = call.get("text") or ""
            try:
                payload = json.loads(text)
            except (ValueError, TypeError):
                payload, _ = extract_research_submission(text) if isinstance(text, str) else (None, None)
            if isinstance(payload, dict) and isinstance(payload.get("answer"), str) and "actions" not in payload:
                phase = "answer"
        target = totals[phase]
        target["calls"] += 1
        usage = call.get("usage") or {}
        for key, provider in (("input", "prompt_tokens"), ("output", "completion_tokens")):
            value = usage.get(key + "_tokens", usage.get(provider))
            if type(value) is int and value >= 0:
                target[key] += value
            else:
                target["missing_" + key] += 1
    return totals


def plan_counts(result, reference, *, accepted=False):
    expected = reference.get("intent_requirements")
    calls = result.get("model_calls") or []
    if not expected or not calls:
        return None
    task_requirements = defaultdict(list)
    for need in expected:
        task_requirements[need["task"]].append(need)
    repaired = [item for item in calls if item.get("stage") in INITIAL_REPAIR_STAGES]
    selected = (repaired[-1] if repaired else calls[0]) if accepted else calls[0]
    if selected.get("stage") not in INITIAL_PLAN_STAGES:
        return None
    actions = selected.get("calls") or []
    plan = next((item.get("arguments", {}) for item in actions if item.get("name") == PLAN_TOOL), None)
    if plan and isinstance(plan.get("tasks"), list):
        context = result.get("question_intent") or {}
        tasks = context.get("tasks", []) if accepted else plan["tasks"]
    elif actions and plan is None:
        # Before first-round workflows, the model declared research requirements inside tool parameters.
        declared = {}
        for action in actions:
            requirements = (action.get("arguments") or {}).get("requirements") or []
            if isinstance(requirements, list):
                for item in requirements:
                    if isinstance(item, dict) and item.get("role") and item.get("source_quote"):
                        key = (item["role"], item["source_quote"], item.get("paper_quote") or "", item.get("deliverable") or "")
                        declared[key] = item
        if not declared:
            return None
        if accepted:
            registered = (result.get("task_contract") or {}).get("requirements")
            if registered is None:
                return None
            declared = {key: item for key, item in declared.items() if any(
                item["role"] == kept.get("role") and item["source_quote"] == kept.get("source_quote")
                and (item.get("paper_quote") or "") == (kept.get("paper_quote") or "") for kept in registered
            )}
        tasks = [dict(item, kind=item["role"]) for item in declared.values()]
    elif not actions and selected.get("text") and selected.get("status") == "completed":
        required_needs = [need for need in expected if not need.get("optional")]
        direct_only = bool(required_needs) and all(need["kind"] == "direct" for need in required_needs)
        tasks = [{"kind": "direct", "source_quote": result.get("question", "") if direct_only else ""}]
    else:
        tasks = []

    def covers(task, need):
        scope = (task.get("source_quote") or "") + "\n" + (task.get("paper_quote") or "")
        return task.get("kind") == need["kind"] and all(anchor in scope for anchor in need["anchors"])

    def match(need_id, visited):
        all_needs = task_requirements[need_id]
        req_needs = [need for need in all_needs if not need.get("optional")]
        needs = req_needs or all_needs
        for index, task in enumerate(tasks):
            if index in visited or not any(covers(task, need) for need in needs):
                continue
            visited.add(index)
            if index not in assigned or match(assigned[index], visited):
                assigned[index] = need_id
                return True
        return False

    assigned = {}
    required = [need_id for need_id, needs in task_requirements.items() if not all(need.get("optional") for need in needs)]
    for need_id in required:
        match(need_id, set())
    matched_required = len(assigned)
    for need_id, needs in task_requirements.items():
        if not all(need.get("optional") for need in needs):
            continue
        match(need_id, set())
    # Task matching still uses every requirement. Pre-classification snapshots
    # retain their original denominator when replayed without new labels.
    required_intents = [need for need in expected if not need.get("optional")
                        and need.get("category", "evidence") == "evidence"]
    return dict(matched_tasks=len(assigned), recalled_tasks=matched_required, proposed_tasks=len(tasks), expected_tasks=len(required),
                covered_intents=sum(any(covers(task, need) for task in tasks) for need in required_intents),
                expected_intents=len(required_intents))


def delivered_lookup(event):
    if event.get("status") != "completed" or event.get("model_delivery", {}).get("status") != "delivered":
        return False
    tool = event.get("request", {}).get("tool")
    data = event.get("result", {}).get("result") or {}
    if tool == "query_experiment_data":
        return not data.get("truncated") and any(usable(value) for row in data.get("rows", []) for value in row)
    return tool in {"search_literature", "read_table", "read_section", "view_image"} and any(
        data.get(key) for key in ("evidence", "table", "sources", "asset", "ref"))


def dispatch_counts(result, reference):
    events = [event for event in result.get("tool_calls", []) if event.get("request", {}).get("tool") != PUBLISH_TOOL]
    counts = dict(dispatched=0, invalid=0, dependency_invalid=0, dependency_blocked=0, unrecorded=0)
    rule = reference.get("workflow_checks", {})
    evidence_round = {}
    for event in events:
        dispatched = event.get("executor_dispatched")
        context = event.get("dispatch_context") or {}
        role = TOOL_ROLES.get(event.get("request", {}).get("tool"))
        turn = context.get("model_call")
        if not isinstance(dispatched, bool):
            counts["unrecorded"] += 1
            continue
        error = event.get("result", {}).get("error_code")
        dependency_violation = bool(context.get("missing_inputs")) or error in DEPENDENCY_ERRORS
        if rule.get("type") == "dependency" and role == rule["downstream"] and turn is not None:
            dependency_violation |= evidence_round.get(rule["upstream"], turn) >= turn
        elif rule.get("type") == "clarify" and role == "sql":
            dependency_violation = True
        denied = dependency_violation or any(context.get(key) is False for key in ("tool_offered", "task_allowed", "catalog_ready")) or error in INVALID_ERRORS
        counts["dispatched"] += dispatched
        counts["invalid"] += dispatched and denied
        counts["dependency_invalid"] += dependency_violation
        counts["dependency_blocked"] += dependency_violation and not dispatched
        if dispatched and role and turn is not None and delivered_lookup(event):
            evidence_round.setdefault(role, turn)
    return counts


def observations(result, reference):
    needs = reference.get("intent_requirements") or []
    classified = bool(needs) and all(need.get("category") in REQUIREMENT_CATEGORIES for need in needs)
    return dict(version=TELEMETRY_VERSION, tokens=token_usage(result.get("model_calls") or []), dispatch=dispatch_counts(result, reference),
                intent_scope="evidence" if classified else "all",
                first_plan=plan_counts(result, reference), accepted_plan=plan_counts(result, reference, accepted=True))


def latency(rows, key, failure):
    values = sorted(row[key] for row in rows if row[key] is not None)
    return dict(p95_ms=values[ceil(.95 * len(values)) - 1] if values else None, samples=len(values),
                failures=sum(row["status"] == failure for row in rows))


def breakdown(rows, telemetry):
    groups = defaultdict(list)
    for row in rows:
        groups[row["group"]].append(row)
    return {group: dict(answer=latency(members, "duration_ms", "answer_failed"),
                        grade=latency(members, "grading_duration_ms", "score_failed"),
                        **totals([telemetry[row["id"]] for row in members if row["id"] in telemetry]),
                        cases=len(members), observed_cases=sum(row["id"] in telemetry for row in members))
            for group, members in {"all": rows, **groups}.items()}


def totals(entries):
    tokens = {phase: Counter() for phase in PHASES}
    dispatch = Counter()
    scopes = set()
    plans = {key: Counter() for key in ("first_plan", "accepted_plan")}
    for entry in entries:
        if entry["first_plan"] is not None:
            scopes.add(entry.get("intent_scope", "all"))
        dispatch.update(entry["dispatch"])
        for phase in PHASES:
            tokens[phase].update(entry["tokens"][phase])
        for key, counts in plans.items():
            if entry[key] is not None:
                counts.update(entry[key])
                counts["cases"] += 1
    return dict(tokens=tokens, dispatch=dispatch,
                intent_scope="mixed" if len(scopes) > 1 else next(iter(scopes), None), **plans)
