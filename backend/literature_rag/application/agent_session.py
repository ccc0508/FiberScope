"""Mutable per-run state shared by the :class:`AgentLoop` run phases.

``AgentLoop.run`` used to keep this state in closure variables. The phases in
``agent_setup``, ``agent_workflow``, ``agent_dispatch``, ``agent_evidence``,
``agent_finalize`` and ``agent_orchestrator`` now read and update one explicit
session object instead. The checkpoint ``state`` dict is unchanged.
"""
import json

from . import agent_loop as _loop
from .agent_context import EvidenceProjection
from .evidence_acceptance import EVIDENCE_LOOKUP_TOOLS, SECTION_TOOLS
from .question_intent import InitialDecisionFormatError
from .tool_retry import ToolRetryPolicy

# Loop control signals returned by phase functions.
CONTINUE = 'continue'
BREAK = 'break'
RETURN = 'return'

IMAGE_BYTES_LIMIT = 24 * 1024 * 1024


class AgentRunSession:
    """Run-local state, budgets and the shared model-call primitive."""

    def __init__(self, loop, question, run_id, *, first_round_only=False):
        self.loop = loop
        self.question = question
        self.run_id = run_id
        self.first_round_only = first_round_only
        self.b = b = loop.budget
        self.deadline = loop.clock() + b.total_seconds
        self.state = dict(run_id=run_id, question=question, status='running', model_calls=[], tool_calls=[],
                          answer='', draft='', stop_reason=None, review_status='not_started',
                          review_version=_loop.REVIEW_VERSION)
        # Research / workflow mode.
        self.research = None
        self.workflow = None
        self.last_workflow_snapshot = None
        self.workflow_reminders = set()
        self.goal_search = False
        self.coverage_priority = loop.coverage_priority
        self.research_output_guidance = ''
        self.gated_section_tools = False
        # Conversation and tool accounting.
        self.messages = []
        self.retries = ToolRetryPolicy()
        self.seen = set()
        self.tool_count = 0
        self.search_count = 0
        self.publish_count = 0
        self.coverage_retry = False
        self.scoped_queries = {}
        self.document_ids = (None if loop.paper_directory is None else
                             {entry['document_id'] for entry in loop.paper_directory})
        self.projection = EvidenceProjection()
        self.delivered_refs = {}
        self.collection_limit = b.max_context_chars
        self.stop_threshold = b.max_context_chars
        # Collection limits (may be extended by ``loop.extend``).
        self.model_limit = b.max_model_calls
        self.tool_limit = b.max_tool_calls
        self.closing_calls = 1
        # Evidence review / submission bookkeeping.
        self.last_check_input = None
        self.pending_evidence = []
        self.evidence_retry = False
        self.planned_calls = []
        self.format_repair_requested = False
        self.registration_retry = False
        self.research_submitted = False
        self.clarify_only_workflow = False
        self.decision = None
        self.resume_dispatch = None

    def pause_at(self, stage, pending=None):
        control = self.loop.pause_controller
        return control is not None and control.boundary(self, stage, pending)

    # ------------------------------------------------------------------ budget helpers
    def clock(self):
        return self.loop.clock()

    def remaining(self):
        return self.deadline - self.loop.clock()

    @staticmethod
    def size(ms):
        return len(json.dumps(_loop.trace_messages(ms), ensure_ascii=False))

    @staticmethod
    def image_size(ms):
        return sum(len(block['image_url']['url']) for m in ms if isinstance(m.get('content'), list)
                   for block in m['content'] if block.get('type') == 'image_url')

    def save(self):
        self.loop.checkpoint(self.state)

    def model_calls_used(self):
        return len(self.state['model_calls'])

    def collection_limit_reached(self):
        return self.model_calls_used() >= self.model_limit - self.closing_calls or self.tool_count >= self.tool_limit

    # ------------------------------------------------------------------ model call
    def model(self, stage, schemas, *, context=None, initial=False, json_mode=True, quote_repair=None):
        loop, b, state = self.loop, self.b, self.state
        context = self.messages if context is None else context
        decide = loop.adapter.decide
        call_kwargs = {}
        if initial and hasattr(loop.adapter, 'decide_initial'):
            if quote_repair is None:
                context = loop.adapter.initial_context(context, schemas)
            else:
                call_kwargs['quote_repair'] = quote_repair
            decide = loop.adapter.decide_initial
            if not json_mode and getattr(loop.adapter, 'supports_initial_json_mode_fallback', False):
                call_kwargs['json_mode'] = False
        remaining = self.deadline - loop.clock()
        if remaining <= 0:
            raise TimeoutError()
        # Images have their own byte budget; base64 is not text context.
        if self.size(context) > b.max_context_chars:
            raise OverflowError('Context budget')
        image_chars = self.image_size(context)
        if image_chars > IMAGE_BYTES_LIMIT:
            raise OverflowError('Image budget')
        output_tokens = (b.synthesis_max_output_tokens if self.research and stage == 'citation_repair'
                         else b.max_output_tokens)
        if stage == 'evidence_supplement_plan':
            output_tokens = min(output_tokens, 1536)
        entry = dict(stage=stage, status='started', usage=None, timeout_seconds=remaining,
                     max_output_tokens=output_tokens, input_messages=_loop.trace_messages(context),
                     available_tools=list(schemas))
        state['model_calls'].append(entry)
        self.save()
        started = loop.clock() if self.first_round_only and initial else None
        try:
            if loop.pause_controller:
                loop.pause_controller.before_external('model')
            d = decide(context, schemas, remaining, output_tokens, **call_kwargs)
            entry.update(status='completed', usage=d.usage, finish_reason=d.finish_reason,
                         text=d.text, calls=[dict(id=c.id, name=c.name, arguments=c.arguments) for c in d.calls])
            for call_entry, call in zip(entry['calls'], d.calls, strict=True):
                if issue := getattr(call, 'arguments_error', None):
                    call_entry['arguments_error'] = issue
            if getattr(d, 'normalizations', ()):
                entry['format_normalizations'] = list(d.normalizations)
            if (self.first_round_only and initial) or quote_repair is not None:
                entry['raw_message'] = getattr(d, 'raw_message', None)
            if loop.clock() >= self.deadline:
                raise TimeoutError()
            if d.finish_reason == 'length' and not (self.workflow and stage in {'decide', 'followup_tool_format_repair'}):
                raise ValueError('Output truncated')
            return d
        except InitialDecisionFormatError as error:
            entry.update(status='failed', error_type=type(error).__name__, format_error=error.code,
                         raw_message=error.raw, usage=error.usage, finish_reason=error.finish_reason)
            raise
        except Exception as e:
            entry.update(status='failed', error_type=type(e).__name__)
            raise
        finally:
            if started is not None:
                entry['duration_ms'] = round((loop.clock() - started) * 1000)
            self.save()

    # ------------------------------------------------------------------ tool availability
    def available_tool_names(self, *, supplement=False):
        loop, state, b = self.loop, self.state, self.b
        outside_intent = set().union(*(
            tools for role, tools in EVIDENCE_LOOKUP_TOOLS.items() if not self.research.intent_scopes[role]
        )) if self.workflow is not None else set()
        return {
            name for name in loop.allowed_tools
            if name not in outside_intent
            and (name != 'search_literature' or state['search_rounds'] < b.max_search_calls)
            and (name != 'read_section' or state['section_read_calls'] < _loop.MAX_SECTION_READ_CALLS)
            and (name != 'find_documents' or loop.paper_directory is None)
            and (not self.gated_section_tools or supplement or name not in SECTION_TOOLS)
        }

    def fit_evidence_requests(self, payload):
        eligible, skipped = [], {}
        for item in payload['requirements']:
            request = dict(payload, requirements=[item])
            if len(json.dumps(request, ensure_ascii=False)) <= self.b.max_context_chars:
                eligible.append(item)
            else:
                skipped[item['requirement_id']] = 'context_budget'
        return dict(payload, requirements=eligible), skipped
