"""Jev evidence review: sufficiency checks, supplement planning and approved supplement lookups."""
import json
from types import SimpleNamespace

from . import agent_loop as _loop
from .evidence_acceptance import LOCATOR_READS, SECTION_TOOLS, EVIDENCE_LOOKUP_TOOLS, attach_submissions, lookup_signature
from .tools import SCHEMAS
from .unified_research import EVIDENCE_CHECK_THRESHOLD, evidence_check_input


def check_evidence(s):
    """Ask the evidence judge whether each registered requirement is supported."""
    loop, b, state, research = s.loop, s.b, s.state, s.research
    if not research or not loop.evidence_judge or not state['tool_calls']:
        return
    state['evidence_check_scope'] = dict(
        unresolved_registrations=[r['correction_id'] for r in research.pending_registrations()]
    )
    if not research.requirements:
        state['evidence_check_status'] = 'missing_checklist'
        return
    tool_history = [*state['inherited_tool_calls'], *state['tool_calls']]
    payload = evidence_check_input(s.question, research.requirements, tool_history)
    submission_errors = attach_submissions(
        payload, research.evidence_submissions, tool_history, s.available_tool_names(supplement=True),
    )
    if payload == s.last_check_input:
        return
    remaining = s.deadline - s.clock() - b.reserve_seconds
    if remaining <= 0 or len(state['model_calls']) >= s.model_limit - 1:
        state['evidence_check_status'] = 'skipped_budget'
        return
    s.last_check_input = payload
    payload, task_errors = s.fit_evidence_requests(payload)
    if not payload['requirements']:
        state['evidence_check_status'] = 'skipped_context_budget'
        state['evidence_check'] = dict(task_errors=task_errors)
        return
    entry = dict(stage='evidence_check', model=loop.evidence_judge.model, status='started',
                 input_messages=[], available_tools=[], usage=None, checked_items=payload['requirements'],
                 submission_errors=submission_errors)
    state['model_calls'].append(entry)
    s.save()
    try:
        scores, usage, failures = loop.evidence_judge.check(payload, remaining)
        task_errors.update(failures)
        s.pending_evidence = pending_evidence = []
        unresolved, scope_excluded = [], []
        sufficiency, necessity, lookup_scores = {}, {}, {}
        for item in payload['requirements']:
            key = item['requirement_id']
            if key in failures:
                continue
            probabilities = sufficiency[key] = scores[key]
            scope = necessity[key] = scores[f'scope_{key}']
            if scope['required'] <= scope['nonessential']:
                scope_excluded.append(item)
                continue
            if probabilities['supported'] >= EVIDENCE_CHECK_THRESHOLD:
                continue
            lookup = scores.get(f'lookup_{key}')
            if lookup is not None:
                lookup_scores[key] = lookup
            if 'next_lookup' in item and lookup and lookup['actionable'] > lookup['not_actionable']:
                pending_evidence.append({**item, 'probabilities': probabilities})
            else:
                unresolved.append({**item, 'probabilities': probabilities,
                                   'reason': 'lookup_rejected' if lookup else 'no_new_lookup'})
        entry.update(status='completed' if not task_errors else ('partial' if sufficiency else 'failed'),
                     usage=usage, probabilities=sufficiency, necessity=necessity,
                     lookup_probabilities=lookup_scores, task_errors=task_errors)
        state['evidence_check'] = dict(threshold=EVIDENCE_CHECK_THRESHOLD,
                                       probabilities=sufficiency, necessity=necessity,
                                       lookup_probabilities=lookup_scores, pending=pending_evidence,
                                       scope_excluded=scope_excluded, unresolved=unresolved,
                                       task_errors=task_errors)
        if pending_evidence or unresolved:
            state['evidence_check_status'] = 'needs_evidence'
        elif task_errors:
            state['evidence_check_status'] = 'partial' if sufficiency else 'unavailable'
        else:
            state['evidence_check_status'] = 'supported'
    except Exception as error:
        entry.update(status='failed', error_type=type(error).__name__)
        state['evidence_check_status'] = 'unavailable'
    finally:
        s.save()


def propose_supplement(s):
    """Let the model propose lookups for unresolved gaps without one, then have Jev approve them."""
    loop, b, state = s.loop, s.b, s.state
    check = state.get('evidence_check', {})
    if (s.pending_evidence or 'evidence_supplement_planning' in state
            or state.get('evidence_check_status') != 'needs_evidence'
            or len(state['model_calls']) + 2 >= s.model_limit - s.closing_calls
            or s.tool_count >= s.tool_limit or s.deadline - s.clock() <= b.reserve_seconds):
        return
    # A rejected proposal already got its chance. Offer planning for gaps
    # whose original submissions did not include a usable lookup.
    invalid_plans = {error.get('check_id') for error in state['model_calls'][-1].get('submission_errors', [])
                     if error['code'] in {'invalid_lookup_arguments', 'missing_specific_gap',
                                          'lookup_tool_unavailable', 'lookup_already_attempted'}}
    available = s.available_tool_names(supplement=True)
    tools_by_role = {role: sorted(tools & available) for role, tools in EVIDENCE_LOOKUP_TOOLS.items()}
    missing = {item['requirement_id']: item for item in check['unresolved']
               if item['reason'] == 'no_new_lookup' and item['requirement_id'] not in invalid_plans
               and tools_by_role[item['role']]}
    if not missing:
        return
    # A locator needs another turn and tool slot to retrieve its evidence.
    lookup_rounds = s.model_limit - s.closing_calls - len(state['model_calls']) - 2
    if min(lookup_rounds, s.tool_limit - s.tool_count) < 2:
        locators = {locator for tool, (locator, _, _) in LOCATOR_READS.items() if tool != locator}
        tools_by_role = {role: [tool for tool in tools if tool not in locators]
                         for role, tools in tools_by_role.items()}
        missing = {key: item for key, item in missing.items() if tools_by_role[item['role']]}
        if not missing:
            return
    plan_tools = {tool for item in missing.values() for tool in tools_by_role[item['role']]}
    targets = [dict(check_id=key, paper=item.get('paper_quote', ''),
                    deliverable=item['deliverable'],
                    support=item['probabilities']['supported'],
                    available_tools=tools_by_role[item['role']]) for key, item in missing.items()]
    proposal = dict(role='user', content=(
        'Jev identified the required tasks below as lacking complete evidence. Inspect the results '
        'already in context. For at most three tasks, propose one new read-only operation that can '
        'resolve a specific still-missing fact. Reuse evidence that already answers a task. '
        'A rephrasing of an earlier search is not useful. Prefer read_table with document_id and '
        'table_number for a known table. Do not guess table numbers or source handles. '
        'If a missing paper fact needs chapter content and no section ID is known, propose list_sections '
        'when available. Follow-up reads can use the section IDs it returns. '
        'Return only a JSON array of {check_id, gap, next_lookup}. Set check_id to the task ID. '
        'Include tool, reason and its exact arguments in next_lookup. '
        'Omit tasks without a useful path. Return [] when none qualify. '
        'Do not answer the question, change the task list, or execute tools in this planning step.\n'
        + json.dumps(dict(checks=targets, parameters={
            tool: sorted(SCHEMAS[tool]['properties']) for tool in sorted(plan_tools)
        }), ensure_ascii=False)
    ))
    if s.size(s.messages + [proposal]) >= s.stop_threshold:
        return
    planning = state['evidence_supplement_planning'] = dict(status='started', targets=list(missing))
    s.messages.append(proposal)
    try:
        proposed = s.model('evidence_supplement_plan', {})
        rows = json.loads(_loop.unwrap_json(proposed.text))
        if proposed.calls or not isinstance(rows, list) or len(rows) > 3:
            raise ValueError('Invalid supplement plan')
    except Exception as error:
        planning.update(status='invalid_plan', error_type=type(error).__name__)
        s.save()
        return
    finally:
        s.messages.pop()
    if not rows:
        planning['status'] = 'no_useful_lookup'
        s.save()
        return
    payload = dict(s.last_check_input, requirements=[
        dict(item) for item in s.last_check_input['requirements'] if item['requirement_id'] in missing
    ], lookup_review_only=True)
    errors = attach_submissions(payload, rows, [*state['inherited_tool_calls'], *state['tool_calls']],
                                plan_tools)
    payload['requirements'] = [item for item in payload['requirements'] if 'next_lookup' in item]
    planning['submission_errors'] = errors
    remaining = s.deadline - s.clock() - b.reserve_seconds
    payload, task_errors = s.fit_evidence_requests(payload)
    planning['task_errors'] = task_errors
    if not payload['requirements'] or remaining <= 0:
        planning['status'] = 'no_eligible_lookup'
        s.save()
        return
    entry = dict(stage='evidence_check', phase='supplement_plan', model=loop.evidence_judge.model,
                 status='started', input_messages=[], available_tools=[], usage=None,
                 checked_items=payload['requirements'], submission_errors=errors)
    state['model_calls'].append(entry)
    s.save()
    try:
        scores, usage, failures = loop.evidence_judge.check(payload, remaining)
        task_errors.update(failures)
        lookup_scores = {
            key: scores[f'lookup_{key}'] for key in
            (item['requirement_id'] for item in payload['requirements']) if key not in failures
        }
        entry.update(status='completed' if not task_errors else ('partial' if lookup_scores else 'failed'),
                     usage=usage, lookup_probabilities=lookup_scores, task_errors=task_errors)
        check['lookup_probabilities'].update(lookup_scores)
        for item in payload['requirements']:
            key = item['requirement_id']
            if key in failures:
                continue
            gap = missing[key]
            probability = lookup_scores[key]
            if probability['actionable'] > probability['not_actionable']:
                s.pending_evidence.append({
                    **item, 'probabilities': gap['probabilities'],
                })
                check['unresolved'].remove(gap)
            else:
                gap['reason'] = 'lookup_rejected'
        if s.pending_evidence:
            planning['status'] = 'approved'
        else:
            planning['status'] = 'lookup_rejected' if lookup_scores else 'judge_unavailable'
    except Exception as error:
        entry.update(status='failed', error_type=type(error).__name__)
        planning['status'] = 'judge_unavailable'
    finally:
        s.save()


def approved_supplement_calls(gaps):
    """Group approved lookups with identical operations into runtime-dispatched calls."""
    grouped = {}
    for gap in gaps:
        request = gap['next_lookup']
        key = lookup_signature(request)
        if key not in grouped:
            name = request['tool']
            arguments = {k: v for k, v in request.items() if k != 'tool'}
            arguments['target_requirements'] = []
            grouped[key] = SimpleNamespace(
                id=f'approved-lookup-{len(grouped) + 1}', name=name, arguments=arguments,
            )
        grouped[key].arguments['target_requirements'].append(gap['target_id'])
    return list(grouped.values())


def request_evidence_supplement(s):
    """Offer one evidence supplement round for actionable gaps.

    Returns ``True`` when the supplement was requested and collection should continue.
    """
    state, b = s.state, s.b
    if not (s.pending_evidence and not s.evidence_retry and state.get('evidence_check_status') == 'needs_evidence'):
        return False
    available = s.available_tool_names(supplement=True)
    actionable = [
        item for item in s.pending_evidence if item['next_lookup']['tool'] in available
    ]
    gaps = [
        {
            'target_id': item['requirement_id'],
            'paper': item.get('paper_quote', ''),
            'missing_fact': item['gap'],
            'next_lookup': item['next_lookup'],
        }
        for item in actionable
    ]
    continuation_guidance = (
        'After each lookup, use its result to decide the next step. Use the same check IDs '
        'in target_requirements and use verified handles for any follow-up reads. '
    )
    if SECTION_TOOLS & available and any(item['role'] == 'literature' for item in actionable):
        continuation_guidance += (
            'A chapter directory is a locator. Read the relevant returned section, and if the '
            'fact is still missing, use another relevant returned section or the verified next '
            'page while budget remains. '
        )
    continuation_guidance += (
        'If evidence is sufficient or no useful path remains, submit the answer and state '
        'any remaining gaps. Do not register new tasks.\n'
    )
    supplement_message = dict(role='user', content=(
        f'Evidence check: support probability is below {EVIDENCE_CHECK_THRESHOLD:.2f} for the listed facts. '
        'Start with the approved lookups below. Use their exact parameters and put the supplied '
        'target_id values in target_requirements for the initial and continuation calls. '
        'Group targets that have the same approved operation. Reuse confirmed evidence. '
        + continuation_guidance + json.dumps(gaps, ensure_ascii=False)
    ))
    if not (gaps and len(state['model_calls']) < s.model_limit - s.closing_calls
            and s.size(s.messages + [supplement_message]) < s.stop_threshold
            and s.tool_count < s.tool_limit and s.deadline - s.clock() > b.reserve_seconds):
        return False
    s.evidence_retry = True
    state['evidence_supplement_requested'] = True
    state['evidence_supplement_targets'] = gaps
    if state.get('evidence_supplement_planning', {}).get('status') == 'approved':
        s.planned_calls = approved_supplement_calls(gaps)
        supplement_message['content'] = (
            'The runtime will execute these approved lookups and deliver their results as data. '
            + continuation_guidance + json.dumps(gaps, ensure_ascii=False)
        )
    s.messages.append(supplement_message)
    s.save()
    return True
