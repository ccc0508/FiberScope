"""Finalization, draft format repair, same-context review and citation/result validation."""
import json

from . import agent_loop as _loop
from .agent_evidence import check_evidence
from .agent_workflow import append_workflow_clarifications
from .citation_policy import answer_citation_issues, invalid_references, normalize_fullwidth_citations
from .unified_research import RESEARCH_FORMAT_REPAIR, extract_research_submission


def repair_research_draft(s):
    """Attempt one format-repair model call when a unified-research submission failed validation."""
    state, b, messages, research = s.state, s.b, s.messages, s.research
    content = RESEARCH_FORMAT_REPAIR + research.submission_format
    repair = dict(role='user', content=content)
    if (s.format_repair_requested or len(state['model_calls']) >= s.model_limit
            or s.deadline - s.clock() <= 2 or s.size(messages + [repair]) > b.max_context_chars):
        return ''
    attempts = state.get('research_output_attempts', [])
    if attempts and attempts[-1]['issues']:
        details = '\nFix these output errors.\n' + json.dumps(attempts[-1]['issues'], ensure_ascii=False)
        detailed_repair = dict(repair, content=content + details)
        if s.size(messages + [detailed_repair]) <= b.max_context_chars:
            repair = detailed_repair
    s.format_repair_requested = True
    messages.append(repair)
    try:
        d = s.model('research_format_repair', {})
        if d.calls:
            raise ValueError('Unexpected tool call during format repair')
        messages.append(d.message)
        return research.draft(d.text, state, stage='research_format_repair')[0]
    except Exception as error:
        state['research_format_repair_error'] = type(error).__name__
        return ''


def finalize_draft(s):
    """Request a closing draft when collection ended without one, then run research repair if needed."""
    state, b, messages, research = s.state, s.b, s.messages, s.research
    has_research_scope = bool(s.workflow or state['tool_calls'] or (research and research.requirements))
    if not state['draft'] and not s.research_submitted:
        state['stop_reason'] = state['stop_reason'] or 'collection_budget'
        closing = 'Evidence collection has ended. Answer using only acquired evidence; explicitly state unresolved gaps. Do not call tools.'
        if research and has_research_scope:
            closing += ' ' + research.submission_format
            if research.pending_registrations():
                repair_text = '\n' + json.dumps(
                    research.registration_feedback(research.pending_registrations()), ensure_ascii=False
                )
                if s.size(messages + [dict(role='user', content=closing + repair_text)]) <= b.max_context_chars:
                    closing += repair_text
        messages.append(dict(role='user', content=closing))
        d = s.model('finalize', {})
        messages.append(d.message)
        if d.calls:
            raise ValueError('Invalid draft')
        if research and has_research_scope:
            state['draft'], _ = research.draft(d.text, state, stage='finalize')
            if state['draft']:
                check_evidence(s)
        elif d.text.strip():
            state['draft'] = d.text
        else:
            raise ValueError('Invalid draft')

    if research and has_research_scope and not state['draft'] and not s.clarify_only_workflow:
        state['draft'] = repair_research_draft(s)
        if state['draft']:
            check_evidence(s)
        if not state['draft']:
            state['stop_reason'] = 'invalid_research_output'


def run_final_review(s):
    """Apply same-context evidence review (legacy mode) and set ``state['status']``."""
    loop, b, state, messages = s.loop, s.b, s.state, s.messages
    state['answer'] = state['draft']
    s.save()
    if s.research:
        state['review_status'] = ('not_required' if s.clarify_only_workflow
                                  else 'incomplete' if not state['answer']
                                  else 'disabled' if state['tool_calls'] else 'not_required')
    elif not loop.review_enabled:
        state['review_status'] = 'delegated_to_parent'
    elif len(state['model_calls']) < b.max_model_calls and s.deadline - s.clock() > 2:
        review = dict(role='user', content=_loop.REVIEW_PROMPT)
        if s.size(messages + [review]) > b.max_context_chars:
            state.update(review_status='skipped_context_budget', stop_reason='context_budget')
        else:
            messages.append(review)
            d = s.model('review', {})
            if not d.text.strip() or d.calls:
                raise ValueError('Invalid final review')
            state.update(answer=d.text, review_status='completed')
    else:
        state['review_status'] = 'skipped_budget'
    if state['stop_reason'] == 'invalid_research_output':
        state['status'] = 'failed'
    else:
        state['status'] = ('completed' if state['review_status'] in ('completed', 'delegated_to_parent', 'not_required', 'disabled')
                           else 'partial')


def validate_specialist_result(s, validation):
    """Validate structured specialist JSON + citations together; repair once if needed."""
    loop, state, messages, delivered_refs = s.loop, s.state, s.messages, s.delivered_refs

    def errors(raw):
        normalized = _loop.unwrap_json(raw)
        problems = {}
        try:
            loop.result_validator.model_validate_json(normalized)
        except ValueError as error:
            problems['format'] = str(error)[:2000]
        try:
            json.loads(normalized)
        except (TypeError, ValueError):
            return problems
        invalid = invalid_references(normalized, delivered_refs)
        if invalid:
            problems['invalid_refs'] = invalid
        return problems

    problems = errors(state['answer'])
    if problems and len(state['model_calls']) < s.model_limit and s.deadline - s.clock() > 2:
        validation['attempts'].append(dict(stage='combined', errors=problems, answer=state['answer']))
        messages.append(dict(role='user', content=json.dumps(dict(
            task='Correct format and citation identities together. Return the full result JSON. Use only provided refs; remove unsupported statements or state gaps. No new research.',
            errors=problems, allowed_refs=list(delivered_refs), schema=loop.output_schema,
        ), ensure_ascii=False)))
        try:
            candidate = s.model('result_repair', {})
            if not candidate.calls and candidate.text.strip():
                problems = errors(candidate.text)
                if not problems:
                    state['answer'] = candidate.text
        except Exception as error:
            validation['repair_error'] = type(error).__name__
    validation['status'] = 'failed' if problems else 'repaired' if validation['attempts'] else 'passed'
    if problems:
        validation['errors'] = problems
        state.update(status='failed', answer='', stop_reason='invalid_specialist_result')
    state['tool_attempts'] = s.tool_count
    s.save()
    return state


def validate_citations(s, validation):
    """Enforce run-local inline citations and repair once when missing or invalid refs exist."""
    loop, b, state, messages, delivered_refs = s.loop, s.b, s.state, s.messages, s.delivered_refs
    research_output = s.research is not None and bool(state['tool_calls'])
    coverage_report = state.get('coverage_report') if research_output else None
    if state['answer'] and delivered_refs:
        normalized_answer, replaced = normalize_fullwidth_citations(state['answer'], delivered_refs)
        if replaced:
            state['answer'] = normalized_answer
            validation.setdefault('normalizations', []).append('fullwidth_citation_brackets')
    issues = answer_citation_issues(state['answer'], delivered_refs, coverage_report)
    if issues:
        validation['attempts'].append(dict(stage='initial', answer=state['answer'], **issues))
        if len(state['model_calls']) < b.max_model_calls and s.deadline - s.clock() > 2:
            messages.append(dict(role='user', content=json.dumps(dict(
                output_schema=loop.output_schema,
                output_format=(
                    'Return only one JSON object with answer as a string of the full user-facing answer. '
                    'Omit coverage and requirements.' if research_output else
                    'Return ONLY the complete JSON object matching output_schema; preserve status, summary, missing_choices and limitations.' if loop.output_schema else
                    'Return only the complete user-facing answer.'
                ),
                bibliography_policy='If an invalid ref is actually a bibliography number in supplied source text, express it as 原论文参考文献第45—47号 without square brackets, and cite the supporting run-local ref. Never blindly relabel an unknown ref.',
                task='Correct missing or invalid inline citations in this answer. Preserve supported findings and valid refs. Add supporting delivered [n] refs next to literature claims when missing. Do not paste an unrelated list of refs or mechanically renumber them. Remove unsupported optional claims and state unresolved requested facts. Use separate ASCII half-width [n] citations (e.g. [1][2], never fullwidth ［1］ or spaces like [ 1 ]). Do not call tools.',
                answer=state['answer'], errors=issues, allowed_records=list(delivered_refs.values()),
            ), ensure_ascii=False)))
            try:
                d = s.model('citation_repair', {})
                if d.calls or not d.text.strip():
                    raise ValueError('Invalid citation repair')
                repaired_answer = d.text
                if research_output:
                    # Use the same extraction as submissions. Do not apply
                    # repair output to the already recorded coverage.
                    wrapped, _ = extract_research_submission(repaired_answer)
                    repaired_answer = wrapped.get('answer') if wrapped else None
                if not isinstance(repaired_answer, str) or not repaired_answer.strip():
                    raise ValueError('Empty citation repair')
                if delivered_refs:
                    repaired_answer, replaced = normalize_fullwidth_citations(repaired_answer, delivered_refs)
                    if replaced:
                        validation.setdefault('normalizations', []).append('fullwidth_citation_brackets_on_repair')
                issues = answer_citation_issues(repaired_answer, delivered_refs, coverage_report)
                validation['attempts'].append(dict(stage='repair', answer=repaired_answer, **issues))
                if not issues:
                    state['answer'] = repaired_answer
            except Exception as error:
                validation['repair_error'] = type(error).__name__
        if issues:
            validation.update(status='failed', errors=issues)
            reason = 'missing_literature_citations' if issues.get('missing_literature_citations') else 'invalid_citations'
            state.update(answer='', status='failed', stop_reason=reason)
        else:
            validation['status'] = 'repaired'
    else:
        validation['status'] = 'passed' if state['answer'] else 'not_applicable'


def validate_and_close(s):
    """Run post-review validation, append workflow clarifications and record final budget usage."""
    loop, state = s.loop, s.state
    # Runs even when review failed and the draft is retained. Stored but
    # withheld evidence is deliberately excluded from the allowed set.
    validation = state['citation_validation']
    validation['available_records'] = list(s.delivered_refs.values())
    if loop.result_validator and state['status'] == 'completed':
        return validate_specialist_result(s, validation)
    validate_citations(s, validation)
    if s.workflow:
        append_workflow_clarifications(s, validation)
    state['tool_attempts'] = s.tool_count
    if s.research:
        state['budget_usage'] = dict(model=len(state['model_calls']), tools=s.tool_count, search=s.search_count)
        if loop.parallel_search_executor:
            state['budget_usage']['search_rounds'] = state['search_rounds']
    s.save()
    return state
