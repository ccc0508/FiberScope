"""Collection-loop orchestration: budget checks, draft submission and workflow vs legacy turns."""
import json
from types import SimpleNamespace

from .agent_dispatch import dispatch_round
from .agent_evidence import check_evidence, propose_supplement, request_evidence_supplement
from .agent_finalize import repair_research_draft
from .agent_session import BREAK, CONTINUE, RETURN
from .agent_workflow import decide_turn, remind_ready_tasks, turn_tools


def check_collection_budget(s):
    """Enforce model/tool/time/context collection budgets and optional specialist extension.

    Returns ``None`` (proceed with turn), ``CONTINUE`` (budget extended) or ``BREAK`` (stop).
    """
    loop, b, state, messages = s.loop, s.b, s.state, s.messages
    limit_reached = s.collection_limit_reached()
    if limit_reached or s.deadline - s.clock() <= b.reserve_seconds:
        if loop.extend and limit_reached and not state.get('extension_checked') and s.deadline - s.clock() > b.reserve_seconds:
            messages.append(dict(role='user', content='Submit the structured result now. If an unfinished original requirement has a concrete untried lookup, mark insufficient_evidence, name it in unresolved_items and specify next_information for this role with the exact next tool and its purpose.'))
            d = s.model('finalize', {})
            if d.calls or not d.text.strip():
                raise ValueError('Invalid draft')
            messages.append(d.message)
            state['extension_checked'] = True
            extra = loop.extend(d.text, len(state['model_calls']), state['tool_calls'])
            if extra:
                s.model_limit = len(state['model_calls']) + extra + 2
                s.tool_limit = s.tool_count + extra
                messages.append(dict(role='user', content='Continuation approved. Perform the specified lookup in this same context, then submit.'))
                return CONTINUE
            state['draft'] = d.text
            state['stop_reason'] = 'collection_budget'
        return BREAK
    if s.size(messages) >= s.stop_threshold:
        state['stop_reason'] = 'context_budget'
        return BREAK
    return None


def handle_draft_submission(s):
    """Process a turn with no tool calls: workflow reminder, research draft, Jev check or legacy retry.

    Returns ``CONTINUE`` (ask the model to do more work) or ``BREAK`` (draft accepted).
    """
    loop, b, state, messages, research = s.loop, s.b, s.state, s.messages, s.research
    d = s.decision
    if remind_ready_tasks(s):
        return CONTINUE
    research_draft = research is not None and bool(state['tool_calls'] or research.requirements)
    if not d.text.strip() and not research_draft:
        raise ValueError('Empty draft')
    feedback = loop.completion_check(d.text, state) if loop.completion_check else None
    answer = d.text
    if research_draft:
        answer, feedback = research.draft(d.text, state, stage='decide')
        rejected = research.pending_registrations()
        if rejected and not s.registration_retry and loop.evidence_supplement_enabled:
            repair = dict(role='user', content=json.dumps(
                research.registration_feedback(rejected), ensure_ascii=False
            ))
            if (len(state['model_calls']) < s.model_limit - s.closing_calls
                    and s.size(messages + [repair]) < s.stop_threshold
                    and s.tool_count < s.tool_limit
                    and s.deadline - s.clock() > b.reserve_seconds):
                s.registration_retry = True
                state['requirement_registration_retry_requested'] = True
                messages.append(repair)
                s.save()
                return CONTINUE
        if not answer and not feedback and research.evidence_only:
            answer = repair_research_draft(s)
        if answer and loop.evidence_judge:
            check_evidence(s)
            if not s.evidence_retry:
                propose_supplement(s)
        if request_evidence_supplement(s):
            return CONTINUE
    if feedback and not s.coverage_retry:
        s.coverage_retry = True
        state['coverage_retry_requested'] = True
        messages.append(dict(role='user', content=feedback))
        s.save()
        return CONTINUE
    s.research_submitted = research_draft
    state['draft'] = answer
    return BREAK


def run_collection_loop(s):
    """Drive evidence collection turns until a draft is ready, budgets stop or first-round ends.

    Returns ``RETURN`` when ``first_round_only`` completed and ``AgentLoop.run`` should return
    immediately, else ``None``.
    """
    if s.resume_dispatch:
        # The decision already consumed a call. Dispatch once with exactly the
        # previously offered names, then perform the usual per-task checks.
        saved, s.resume_dispatch = s.resume_dispatch, None
        calls = [SimpleNamespace(**call) for call in saved['calls']]
        if dispatch_round(s, calls, set(saved['names']), saved['schemas'], dispatched=saved['dispatched']):
            return BREAK
    while True:
        if s.pause_at('collect'):
            return RETURN
        budget_action = check_collection_budget(s)
        if budget_action == CONTINUE:
            continue
        if budget_action == BREAK:
            break
        names, schemas, first_request = turn_tools(s)
        dispatched = bool(s.planned_calls)
        if dispatched:
            calls, s.planned_calls = s.planned_calls, []
        else:
            control, calls = decide_turn(s, schemas, first_request)
            if control == RETURN:
                return RETURN
            if control == BREAK:
                break
            if control == CONTINUE:
                continue
        if not calls:
            if handle_draft_submission(s) == CONTINUE:
                continue
            break
        if s.loop.pause_controller and s.pause_at('dispatch', dict(
                calls=[dict(id=c.id, name=c.name, arguments=c.arguments, native=getattr(c, 'native', True),
                            arguments_error=getattr(c, 'arguments_error', None)) for c in calls],
                names=sorted(names), schemas=schemas, dispatched=dispatched)):
            return RETURN
        if dispatch_round(s, calls, names, schemas, dispatched=dispatched):
            break
    return None
