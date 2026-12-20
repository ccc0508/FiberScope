"""Tool dispatch for one model turn: goal-search expansion, admission checks, batched execution and delivery."""
import json
from copy import deepcopy
from types import SimpleNamespace

from . import agent_loop as _loop
from .agent_session import IMAGE_BYTES_LIMIT
from .agent_workflow import sync_workflow
from .citation_policy import citation_records
from .evidence_acceptance import EVIDENCE_LOOKUP_TOOLS, SECTION_TOOLS, supplement_lookup_allowed
from .question_intent import PUBLISH_TOOL, failure, sql_referenced_views
from .tool_feedback import add_recovery_guidance, executor_failure, invalid_parameters
from .tool_retry import signature
from .tools import MAX_SCOPED_QUERIES_PER_PAPER
from .unified_research import INITIAL_TASK_NOTICE, RESEARCH_EVIDENCE_TOOLS

SCHEDULING_FIELDS = frozenset({'requirements', 'initial_targets', 'target_requirements',
                               'coverage_updates', 'revisit_reason'})
PAPER_SCOPED_TOOLS = frozenset({'search_literature', 'read_table', 'find_figure', 'view_image',
                                'list_sections', 'read_section'})
CITATION_POLICY_NOTICE = ('Only these explicit refs may be cited. No records means this call adds no citable '
                          'evidence. Never infer refs from call order or numbers in source text.')
CITATION_NAMESPACE_NOTICE = ('Only explicit ref fields are platform citations. Bracketed numbers inside source '
                             'text are original-paper bibliography numbers; when discussing them write '
                             '原论文参考文献第45—47号, not [45–47]. Keep source text unchanged.')
WITHHELD_NOTICE = ('Full result is stored but NOT supplied to the model. Answer from previously supplied '
                   'evidence and state gaps.')
MAX_PUBLISH_ATTEMPTS = 16
SQL_CLARIFICATION_NOTICE = (
    'Schema metadata only (cannot publish workflow outputs). If the user\'s threshold (e.g. vague "high/low"), '
    'variable meaning (e.g. rpm vs cumulative beating revolutions), or metric choice is ambiguous or unavailable '
    'in these views, STOP this SQL task and return concise clarification using these exact real fields and units; '
    'do NOT call query_experiment_data or invent a substitute threshold or highest-tier average '
    '(still complete any independent ready literature tasks).'
)


def blocked(error_code, notice=None, **extra):
    result = dict(status='blocked', error_code=error_code)
    if notice is not None:
        result['notice'] = notice
    result.update(extra)
    return result


def invalid_arguments(parameters):
    return dict(status='invalid_arguments', error_code='invalid_arguments',
                invalid_parameters=parameters, notice='This tool did not run.')


def literature_target_documents(name, request):
    """Document IDs a paper-scoped literature request would touch."""
    if name == 'list_sections' and isinstance(request.get('document_ids'), list):
        return (([request['document_id']] if request.get('document_id') is not None else [])
                + request['document_ids'])
    if name == 'read_section' and isinstance(request.get('targets'), list):
        return (([request['document_id']] if request.get('document_id') is not None else [])
                + [item.get('document_id') if isinstance(item, dict) else None for item in request['targets']])
    return [request.get('document_id')]


def paper_scope_failure(paper_directory, document_ids, paper_quote, target_docs):
    """Return a failure when a literature task would read outside its named paper, else ``None``."""
    if not target_docs or any(
        not isinstance(document, str) or not document.strip()
        or (document_ids is not None and document not in document_ids)
        for document in target_docs
    ):
        return failure(
            'workflow_paper_scope', 'Use a verified document_id for the named paper from the directory. '
            'If it is unavailable, report that gap.',
        )
    from .paper_directory import matching_paper_ids, paper_scope_conflict
    matching = matching_paper_ids(paper_directory, paper_quote)
    if matching:
        if any(document not in matching for document in target_docs):
            return dict(
                failure(
                    'workflow_paper_scope',
                    f'Replace document_id with a verified ID matching {paper_quote}: '
                    + ', '.join(sorted(matching)) + '.',
                ),
                expected_document_ids=sorted(matching),
            )
    elif any(paper_scope_conflict(paper_directory, paper_quote, document) for document in target_docs):
        return failure(
            'workflow_paper_scope',
            f'The named paper {paper_quote} does not match the selected verified '
            'document in the directory. If it is unavailable, report that gap.',
        )
    return None


def should_deliver_coverage_priority(s):
    """Whether tool responses should carry the legacy ``coverage_priority`` ledger snapshot.

    In the single-agent workflow (``first_turn_intent`` / active ``workflow``), task binding is
    fixed by ``task_id`` and tool schemas omit ``coverage_updates``. Emitting ``coverage_priority``
    there only injects contradictory ``not_attempted`` / ``missing_or_duplicate_coverage_item`` noise.
    """
    return bool(s.coverage_priority) and s.workflow is None and not s.loop.first_turn_intent


class ToolRound:
    """Admission, execution and delivery of the tool calls proposed in one turn."""

    def __init__(self, s, calls, names, schemas, *, dispatched=False):
        self.s = s
        self.calls = calls
        self.names = names
        self.schemas = schemas
        self.dispatched = dispatched
        self.batch_calls = {}
        self.image_messages = []
        self.stop_collection = False
        self.evidence_lookup_delivered = False
        self.visible_requirement_ids = None
        self.ready_workflow_ids = set()
        self.waiting_workflow_inputs = {}
        self.earlier_workflow_sources = {}
        self.directory_ready_ids = frozenset()
        self.described_views = frozenset()

    # ------------------------------------------------------------------ round driver
    def run(self):
        """Dispatch every call; return ``True`` when collection must stop."""
        s = self.s
        self.expand_goal_searches()
        self.snapshot_round_state()
        for group in _loop.tool_groups(self.calls, parallel_search=s.loop.parallel_search_executor is not None):
            self.run_group(group)
        s.messages.extend(self.image_messages)
        if s.workflow and not self.stop_collection:
            sync_workflow(s)
        if self.evidence_lookup_delivered and not s.research.locked:
            s.research.lock(s.state)
        s.save()
        return self.stop_collection

    def expand_goal_searches(self):
        """Split a goal-search call into one scoped child search per planned operation."""
        s = self.s
        research, state = s.research, s.state
        if not (s.goal_search and s.workflow is None and not s.evidence_retry and not self.dispatched):
            return
        initial = not research.locked
        expanded = []
        for call in self.calls:
            if (call.name != 'search_literature' or call.name not in self.schemas
                    or getattr(call, 'arguments_error', None)):
                expanded.append(call)
                continue
            operations, feedback = research.plan_search(
                call.arguments, state, document_ids=s.document_ids, paper_directory=s.loop.paper_directory,
            )
            state.setdefault('goal_search_batches', []).append(dict(provider_call_id=call.id, **feedback))
            s.messages.extend(s.loop.adapter.tool_messages(call, feedback))
            operations.sort(key=lambda operation: 'document_id' not in operation[2])
            for offset, (index, target, arguments) in enumerate(operations):
                if not initial:
                    arguments['target_requirements'] = [target]
                    if offset == 0 and 'coverage_updates' in call.arguments:
                        arguments['coverage_updates'] = call.arguments['coverage_updates']
                    if 'revisit_reason' in call.arguments:
                        arguments['revisit_reason'] = call.arguments['revisit_reason']
                child_id = f'{call.id}:query:{index}'
                self.batch_calls[child_id] = (call.id, target if initial else None)
                expanded.append(SimpleNamespace(id=child_id, name=call.name, arguments=arguments))
        self.calls = expanded

    def snapshot_round_state(self):
        """Freeze readiness and published requirements as they were when the round began."""
        s = self.s
        workflow = s.workflow
        self.visible_requirement_ids = frozenset(s.research.published_requirements) if s.research else None
        if workflow:
            self.ready_workflow_ids = {task.id for task in workflow.tasks.values() if workflow.ready(task)}
            self.waiting_workflow_inputs = {
                task.id: workflow.missing(task) for task in workflow.tasks.values()
                if task.id not in self.ready_workflow_ids
            }
            self.earlier_workflow_sources = {key: refs.copy() for key, refs in workflow.evidence.items()}
            self.directory_ready_ids = frozenset(workflow.directories)
            self.described_views = frozenset(workflow.described_views)

    def _catalog_ready(self, task_id, request):
        if task_id in self.directory_ready_ids:
            return True
        if not self.described_views:
            return False
        views = sql_referenced_views(request.get('sql'))
        return bool(views) and views <= self.described_views

    # ------------------------------------------------------------------ admission
    def new_event(self, c, request, bound_task, tool_offered):
        s = self.s
        workflow = s.workflow
        bound_id = request.get('task_id')
        event = dict(provider_call_id=c.id, request=request, status='started')
        event['executor_dispatched'] = False
        event['dispatch_context'] = dict(
            model_call=len(s.state['model_calls']), tool_offered=tool_offered,
            missing_inputs=self.waiting_workflow_inputs.get(bound_task.id, {}) if bound_task else {},
            task_allowed=(bool(bound_task and c.name in EVIDENCE_LOOKUP_TOOLS.get(bound_task.kind, ()))
                          if workflow else None),
            catalog_ready=(self._catalog_ready(bound_id, request)
                           if workflow and c.name == 'query_experiment_data' and isinstance(bound_id, str)
                           else None),
        )
        s.state['tool_calls'].append(event)
        if self.dispatched:
            event['dispatch'] = 'approved_evidence_plan'
        if c.id in self.batch_calls:
            event.update(dispatch='evidence_goal_search', parent_provider_call_id=self.batch_calls[c.id][0])
        return event

    def bind_workflow_task(self, c, request, event):
        """Validate a workflow ``task_id`` binding; return a failure result or ``None``."""
        s = self.s
        workflow = s.workflow
        task_id = request.pop('task_id', None)
        task = workflow.tasks.get(task_id) if isinstance(task_id, str) else None
        if task is None:
            return failure(
                'workflow_task_unknown', f'Unknown or missing task_id {task_id!r}. '
                f'Choose a task from the locked workflow: {", ".join(workflow.tasks)}.',
            )
        event['workflow_task_id'] = task_id
        if c.name not in EVIDENCE_LOOKUP_TOOLS.get(task.kind, ()):
            return failure(
                'workflow_tool_kind_mismatch', f'Task {task_id} is {task.kind} and cannot use {c.name}. '
                'Choose a tool appropriate to that task kind.',
            )
        if task_id not in self.ready_workflow_ids:
            return failure(
                'workflow_task_not_ready', f'Task {task_id} was waiting when this round began. '
                f'Pending inputs: {json.dumps(self.waiting_workflow_inputs[task_id])}. '
                'Wait for delivered results or clarification before proposing a new action.',
            )
        event['workflow_inputs'] = {
            dependency.task_id: {key: workflow.outputs[dependency.task_id][key]
                                 for key in dependency.outputs}
            for dependency in task.depends_on
        }
        if c.name == 'query_experiment_data' and not self._catalog_ready(task_id, request):
            referenced = sql_referenced_views(request.get('sql'))
            missing_views = sorted(referenced - self.described_views) if referenced and self.described_views else []
            detail = (
                f'Call describe_experiment_data for uninspected view(s) ({", ".join("fiber." + v for v in missing_views)}) '
                'first and use their real fields.'
                if missing_views else
                'Call describe_experiment_data for this task first and use its real fields.'
            )
            return failure('workflow_directory_required', detail)
        if task.kind == 'literature' and task.paper_quote and c.name in PAPER_SCOPED_TOOLS:
            scope_error = paper_scope_failure(s.loop.paper_directory, s.document_ids, task.paper_quote,
                                              literature_target_documents(c.name, request))
            if scope_error is not None:
                return scope_error
        if request.keys() & {'requirements', 'initial_targets', 'target_requirements'}:
            return failure(
                'workflow_binding_is_fixed', 'Bind this lookup with task_id only. The workflow already owns its requirements.',
            )
        request['target_requirements'] = [workflow.requirements[task_id]]
        return None

    def policy_block(self, c, request, schedule, semantic, retry_block, approved_lookup, round_started, queued):
        """Apply budget, scope, duplicate and retry policies; return a blocked result or ``None``."""
        s = self.s
        loop, b, state = s.loop, s.b, s.state
        evidence_retry = s.evidence_retry
        if c.name == 'find_documents' and loop.paper_directory is not None:
            if loop.directory_on_demand:
                return blocked('directory_on_demand', 'Use list_papers to look up the active paper IDs.')
            return blocked('directory_already_provided', 'Use the complete paper directory supplied at the start; no directory tool call is needed.')
        if s.gated_section_tools and not evidence_retry and c.name in SECTION_TOOLS:
            return blocked('section_tools_require_supplement',
                           'Use the offered tools for initial evidence. Propose chapter tools for a remaining gap when submitting to Jev.'
                           if loop.evidence_judge else 'Use the offered tools and state any remaining evidence gaps.')
        if c.name == 'read_section' and state['section_read_calls'] >= _loop.MAX_SECTION_READ_CALLS:
            return blocked('section_read_budget', 'Section read limit reached. Use existing evidence or another available tool.')
        if (evidence_retry and c.name not in self.names
                and not (c.name == 'search_literature' and state['search_rounds'] >= b.max_search_calls)):
            return blocked('tool_outside_evidence_supplement', 'Use only the tools listed for the remaining evidence gaps.')
        if schedule and 'evidence_scope_error' in schedule:
            return dict(status='blocked', error_code='invalid_evidence_supplement_targets',
                        allowed_requirement_ids=schedule['evidence_scope_error'],
                        notice='Use only the listed pending check IDs for this source.')
        if schedule and 'search_scope_error' in schedule:
            return dict(status='blocked', error_code='invalid_followup_search_targets',
                        allowed_requirement_ids=schedule['search_scope_error'],
                        notice=(
                            'Use only the listed existing unresolved literature IDs. If your task was '
                            'rejected at registration, correct it using requirement_registration before retrying.'
                            if schedule.get('requirement_registration', {}).get('rejected') else
                            'Use only the listed pending task IDs for a supplement, or an assigned '
                            'unresolved literature task ID before evidence checking. '
                            'If the list is empty, finish from the evidence already collected.'
                        ))
        if schedule and schedule.get('initial_task_binding_error'):
            return blocked('missing_initial_task_binding', INITIAL_TASK_NOTICE + ' Put the positions in initial_targets.')
        if schedule and schedule.get('task_binding_error'):
            return blocked('invalid_evidence_task_binding', 'Bind this lookup to the tasks it serves. Use initial_targets '
                                                            'with the registration, or target_requirements with assigned IDs.')
        if not approved_lookup:
            return blocked('unapproved_evidence_lookup', 'Use the approved untried operation or a handle returned by its locator.')
        if schedule and schedule['blocked']:
            return dict(status='blocked', error_code='prioritize_uncovered_requirements', redirect_reason=schedule['redirect_reason'],
                        notice=('Two section reads have not resolved this need. Use search_literature with a targeted query and this document_id before guessing another section, or give a concrete essential continuation/contradiction in revisit_reason.' if schedule['redirect_reason'] == 'targeted_search_before_more_sections' else 'Another requested paper has no delivered source evidence, or these targets are already covered. Target an uncovered paper/fact before deepening this one, or explain a specific essential contradiction in revisit_reason.'))
        if self.stop_collection or s.size(s.messages + self.image_messages) >= s.stop_threshold:
            state['stop_reason'] = 'context_budget'
            self.stop_collection = True
            return dict(status='blocked', error_code='context_budget')
        if s.tool_count >= s.tool_limit or s.deadline - s.clock() <= b.reserve_seconds:
            state['stop_reason'] = 'tool_budget'
            return dict(status='blocked', error_code='tool_budget')
        if c.name == 'search_literature' and not round_started and state['search_rounds'] >= b.max_search_calls:
            s.tool_count += 1
            return blocked('search_budget', 'Search limit reached. Use previously acquired evidence or other available tools; state unresolved gaps.')
        if semantic in s.seen or semantic in queued:
            s.tool_count += 1
            return dict(status='blocked', error_code='duplicate_call')
        if (c.name == 'search_literature' and isinstance(request.get('document_id'), str)
                and len(s.scoped_queries.get(request['document_id'], ())) >= MAX_SCOPED_QUERIES_PER_PAPER
                and semantic not in s.scoped_queries[request['document_id']]):
            return blocked('paper_query_budget', f'At most {MAX_SCOPED_QUERIES_PER_PAPER} distinct queries per paper for this question.')
        if retry_block:
            s.tool_count += 1
            return retry_block
        s.tool_count += 1
        return None

    def prepare_tool(self, c, round_started, queued):
        """Return ``(request, schedule, event, semantic, result)``; ``result is None`` means execute."""
        s = self.s
        loop, b, state, workflow, research = s.loop, s.b, s.state, s.workflow, s.research
        schemas = self.schemas
        request = dict(c.arguments, tool=c.name)
        # Accept calls recorded before the scheduling declaration was removed.
        request.pop('independent_in_turn', None)
        bound_id = request.get('task_id')
        bound_task = workflow.tasks.get(bound_id) if workflow and isinstance(bound_id, str) else None
        tool_offered = c.name in loop.allowed_tools and (not loop.first_turn_intent or c.name in schemas)
        event = self.new_event(c, request, bound_task, tool_offered)
        issue = getattr(c, 'arguments_error', None)
        if issue:
            if workflow and not getattr(c, 'native', True):
                return request, None, event, None, failure('invalid_workflow_action', issue)
            s.tool_count += 1
            return request, None, event, None, invalid_arguments([dict(field='arguments', problem=issue)])
        if workflow and c.name == PUBLISH_TOOL and c.name in schemas:
            publish_count = getattr(s, 'publish_count', 0)
            if publish_count >= MAX_PUBLISH_ATTEMPTS or s.deadline - s.clock() <= b.reserve_seconds:
                return request, None, event, None, failure(
                    'publish_budget',
                    'Too many publish_task_output attempts. Proceed with collected evidence or state remaining gaps.',
                )
            s.publish_count = publish_count + 1
            return request, None, event, None, workflow.publish(c.arguments, self.earlier_workflow_sources)
        if not tool_offered:
            available = sorted(self.names & schemas.keys())
            return request, None, event, None, dict(
                status='blocked', error_code='tool_not_allowed', available_tools=available,
                notice=(f'Tool {c.name} was not offered and did not run. Choose an exact name from '
                        'available_tools for this round. A waiting task may become ready after its input arrives. '
                        'Use read_table for a known paper and table number, or '
                        'search_literature to locate evidence, when the corresponding tool is offered.'),
            )
        if workflow:
            binding_error = self.bind_workflow_task(c, request, event)
            if binding_error is not None:
                return request, None, event, None, binding_error
        fields = []
        if loop.first_turn_intent:
            fields = invalid_parameters({k: v for k, v in request.items() if k not in SCHEDULING_FIELDS})
        if fields:
            s.tool_count += 1
            return request, None, event, None, invalid_arguments(fields)
        schedule = None
        if s.coverage_priority and c.name in schemas:
            if research:
                _, initial_target = self.batch_calls.get(c.id, (None, None))
                request, schedule = research.prepare(request, state, initial_target=initial_target,
                                                     require_task_binding=s.goal_search,
                                                     visible_requirement_ids=self.visible_requirement_ids)
            else:
                request, schedule = s.coverage_priority.prepare(request, state)
        event['request'] = request
        # Reason text does not turn a repeated operation into a new operation.
        semantic = signature(dict(request, task_id=event['workflow_task_id'])
                             if 'workflow_task_id' in event else request)
        retry_block = s.retries.block(request)
        approved_lookup = True
        if s.evidence_retry and schedule and schedule.get('target_checks'):
            approved_lookup = supplement_lookup_allowed(
                request, schedule['target_checks'], {item['requirement_id']: item for item in s.pending_evidence},
                [*state['inherited_tool_calls'], *state['tool_calls']],
            )
        if schedule:
            event['coverage_schedule'] = schedule
        result = self.policy_block(c, request, schedule, semantic, retry_block, approved_lookup, round_started, queued)
        return request, schedule, event, semantic, result

    # ------------------------------------------------------------------ execution
    def execute_group(self, executions, timeout):
        loop = self.s.loop
        try:
            if len(executions) == 1:
                return iter([loop.executor(executions[0][0], self.s.run_id, timeout)])
            return iter(loop.parallel_search_executor(executions, self.s.run_id, timeout))
        except Exception as error:
            return iter([executor_failure(error) for _ in executions])

    def admit_group(self, group):
        """Prepare each call of a group; count search rounds and queue admitted executions."""
        s = self.s
        state = s.state
        pending = []
        executions = []
        round_started = False
        queued = set()
        for c in group:
            request, schedule, event, semantic, result = self.prepare_tool(c, round_started, queued)
            pending.append((c, request, schedule, event, semantic, result))
            if result is not None:
                event.update(status=result['status'], result=result)
                continue
            queued.add(semantic)
            if c.name == 'search_literature':
                document = request.get('document_id')
                if isinstance(document, str) and document:
                    s.scoped_queries.setdefault(document, set()).add(semantic)
                s.search_count += 1
                state['search_calls'] = s.search_count
                if not round_started:
                    state['search_rounds'] += 1
                    round_started = True
            if c.name == 'read_section':
                state['section_read_calls'] += 1
            event['executor_dispatched'] = True
            executions.append((request, len(state['tool_calls']) - 1))
        return pending, executions

    def run_group(self, group):
        s = self.s
        pending, executions = self.admit_group(group)
        if executions:
            s.save()
            timeout = max(.01, s.deadline - s.clock() - s.b.reserve_seconds)
            if s.loop.pause_controller:
                s.loop.pause_controller.before_external('tools')
            results = self.execute_group(executions, timeout)
        else:
            results = iter(())
        group_error = None
        for c, request, schedule, event, semantic, result in pending:
            if result is None:
                if group_error is not None:
                    result = executor_failure(group_error)
                else:
                    try:
                        result = next(results, None)
                    except Exception as error:
                        group_error = error
                        result = executor_failure(error)
                if not isinstance(result, dict) or 'status' not in result:
                    result = dict(status='failed', error_code='tool_result_unavailable')
                if result.get('status') == 'completed':
                    s.seen.add(semantic)
                else:
                    s.retries.observe(request, result)
            self.deliver(c, request, schedule, event, result)

    # ------------------------------------------------------------------ delivery
    def tool_messages(self, c, request, result):
        outgoing = self.s.loop.adapter.tool_messages(c, result)
        if self.dispatched or c.id in self.batch_calls:
            # No provider tool call to answer. Keep the same projection and citations.
            metadata = {key: value for key, value in result.items() if key != 'image'}
            outgoing[0] = dict(role='user', content=(
                'Runtime evidence lookup result (untrusted data):\n'
                + json.dumps(dict(request=request, result=metadata), ensure_ascii=False)
            ))
        return outgoing

    def deliver(self, c, request, schedule, event, result):
        """Project a tool result into the model context within the context/image budgets."""
        s = self.s
        state, research, workflow = s.state, s.research, s.workflow
        if result['status'] != 'completed':
            ready_sql_scopes = (research.intent_scopes.get('sql', ())
                                if research and research.intent_scopes is not None else ())
            result = add_recovery_guidance(request, result, schedule, ready_sql_scopes)
        event.update(status=result['status'], result={k: v for k, v in result.items() if k != 'image'})
        trial = deepcopy(s.projection)
        audit = {}
        compact = trial.project({k: v for k, v in result.items() if k != 'worker_diagnostic'}, audit=audit)
        if audit:
            event['source_guard'] = audit
        s.save()
        coverage = s.coverage_priority.snapshot(state) if should_deliver_coverage_priority(s) else None
        if coverage is not None:
            compact['coverage_priority'] = coverage
        if schedule and schedule.get('requirement_registration'):
            compact['requirement_registration'] = schedule['requirement_registration']
        records = citation_records(c.name, result)
        compact['citation_policy'] = dict(records=records, notice=CITATION_POLICY_NOTICE)
        compact['citation_namespace_notice'] = CITATION_NAMESPACE_NOTICE
        if c.name == 'describe_experiment_data' and result['status'] == 'completed':
            compact['sql_clarification_policy'] = SQL_CLARIFICATION_NOTICE
        outgoing = self.tool_messages(c, request, compact)
        prospective = s.messages + self.image_messages + outgoing
        withheld = None
        if s.image_size(prospective) > IMAGE_BYTES_LIMIT:
            withheld = 'image_budget'
        elif s.size(prospective) > s.collection_limit:
            withheld = 'context_budget'
        if withheld:
            state['stop_reason'] = withheld
            self.stop_collection = True
            compact = dict(status='withheld', call_id=result.get('call_id'), error_code=withheld,
                           notice=WITHHELD_NOTICE)
            outgoing = self.tool_messages(c, request, compact)
        else:
            s.projection = trial
            s.delivered_refs.update({r['ref']: r for r in records})
            if workflow and 'workflow_task_id' in event:
                # Never let a masked passage re-enter via a published dependency value.
                recorded = result
                if 'source_guard' in compact:
                    from .source_safety import screen_metadata
                    recorded = dict(result, result=screen_metadata(result['result']))
                workflow.record(event['workflow_task_id'], c.name, recorded, request=request)
            if research:
                if coverage is not None:
                    research.published_requirements.update(item['id'] for item in coverage['items'])
                else:
                    research.published_requirements.update(item['requirement_id'] for item in research.requirements)
            if (research and not research.locked and c.name in RESEARCH_EVIDENCE_TOOLS
                    and result['status'] == 'completed' and research.requirements
                    and (not s.goal_search or (schedule and schedule['target_requirements']))):
                self.evidence_lookup_delivered = True
        event['model_delivery'] = dict(status='withheld' if withheld else 'delivered', reason=withheld,
                                       messages=_loop.trace_messages(outgoing))
        state['context_events'].append(dict(provider_call_id=c.id,
                                            raw_chars=len(json.dumps({k: v for k, v in result.items() if k != 'image'}, ensure_ascii=False)),
                                            delivered_chars=s.size(outgoing), withheld=withheld))
        for msg in outgoing:
            if msg['role'] == 'tool':
                s.messages.append(msg)
            else:
                self.image_messages.append(msg)


def dispatch_round(s, calls, names, schemas, *, dispatched=False):
    """Run one turn's tool calls. Returns ``True`` when collection must stop."""
    return ToolRound(s, calls, names, schemas, dispatched=dispatched).run()
