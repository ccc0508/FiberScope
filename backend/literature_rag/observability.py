"""Optional live checkpoint projection. Local records remain authoritative."""
import logging
import json
import os
import re
from pathlib import Path
from threading import Thread

log = logging.getLogger(__name__)


def redact(value):
    if isinstance(value, dict):
        return {k: ('[REDACTED]' if re.search(r'api.?key|secret|authorization|password|bearer', k, re.I)
                    else redact(v)) for k, v in value.items()}
    if isinstance(value, list):
        return [redact(v) for v in value]
    if isinstance(value, str):
        value = re.sub(r'\bsk-[A-Za-z0-9_.-]+', '[REDACTED]', value)
        value = re.sub(r'data:image/[^\s"\']+', '[IMAGE OMITTED]', value)
    return value


def _emit_stages(client, tool, steps):
    """Replay the worker's pre-order records under the matching tool, at their original times."""
    from langfuse import LangfuseSpan
    from opentelemetry.trace import set_span_in_context

    # Langfuse 5.2 start_observation has no start_time. Use its own OTel tracer
    # (not the global provider) and keep the SDK-specific access confined here.
    parents = {None: tool._otel_span}
    for step in steps:
        parent = parents[step['parent_id']]
        span = client._otel_tracer.start_span(step['name'], context=set_span_in_context(parent),
                                              start_time=step['started_at_ns'])
        try:
            LangfuseSpan(otel_span=span, langfuse_client=client,
                         input=redact(step.get('input')), output=redact(step.get('output')),
                         metadata={k: step[k] for k in ('status', 'duration_ms', 'started_at_ns', 'ended_at_ns')},
                         level='ERROR' if step['status'] == 'failed' else 'DEFAULT',
                         status_message=step.get('error_type'))
            parents[step['id']] = span
        finally:
            span.end(end_time=step['ended_at_ns'])


class LangfuseTrace:
    def __init__(self, client=None, model=None):
        self.client, self.model = client, model
        self.tool_steps = None
        self.root = None
        self.nodes = {}
        self.ended = set()
        self.disabled = False
        self.url = None

    @classmethod
    def configured(cls, root, model=None):
        try:
            from dotenv import dotenv_values
            config = {**dotenv_values(Path(root)/'backend/.env.langfuse', encoding='utf-8-sig'), **os.environ}
            if config.get('LANGFUSE_ENABLED', 'false').lower() != 'true':
                return cls()
            from langfuse import Langfuse
            return cls(Langfuse(public_key=config['LANGFUSE_PUBLIC_KEY'],
                               secret_key=config['LANGFUSE_SECRET_KEY'],
                               base_url=config['LANGFUSE_BASE_URL'], timeout=5), model)
        except Exception as error:
            log.warning('Langfuse initialization unavailable: %s', type(error).__name__)
            return cls()

    def node(self, key, parent, name, kind, input=None):
        if key not in self.nodes:
            self.nodes[key] = parent.start_observation(name=name, as_type=kind, input=redact(input))
        return self.nodes[key]

    def end(self, key, node, end_time=None):
        if key not in self.ended:
            node.end(**({'end_time':end_time} if end_time else {}))
            self.ended.add(key)

    def _project_tool_steps(self, node, run_id, call_id):
        if not self.tool_steps or not call_id:
            return
        try:
            steps = self.tool_steps(run_id, call_id)
            if steps:
                _emit_stages(self.client, node, steps)
        except Exception as error:
            # A missing record or SDK incompatibility must not disable the rest of the trace.
            log.warning('Tool stage projection unavailable: %s', type(error).__name__)

    def update(self, state):
        if not self.client or self.disabled:
            return
        try:
            self._update(state)
        except Exception as error:
            self.disabled = True
            log.warning('Langfuse projection disabled: %s', type(error).__name__)

    def _update(self, state):
        if not self.root:
            inherited=json.loads(os.environ.get('FIBERSCOPE_TRACE_CONTEXT','null'))
            self.root = self.client.start_observation(trace_context=inherited, name='FiberScope question', as_type='agent',
                input=redact(state.get('question')), metadata={'run_id': state['run_id'],
                'pipeline_version': state.get('pipeline_version'), 'source': 'live-checkpoints'})
            self.url = self.client.get_trace_url(trace_id=self.root.trace_id)
        parents = {}
        for child in state.get('children', []):
            key = 'child:'+child['id']
            name=child['role']+' agent'+(' follow-up' if child.get('phase')=='followup' else '')
            node = self.node(key, self.root, name, 'agent', child.get('task'))
            parents[child['role']] = node
            parents[child['id']] = node
            if key in self.ended:
                continue
            node.update(output=redact(child.get('result')), metadata=redact({
                'status': child['status'], 'coverage': child.get('coverage_report'),
                'child_id': child['id'], 'phase': child.get('phase'),
                'duration_ms': child.get('duration_ms'),
                'started_at_ns': child.get('started_at_ns'), 'ended_at_ns':child.get('ended_at_ns'),
                'allocation': child.get('allocation'),
                'inherited_evidence': [{k:e.get(k) for k in ('request','model_delivery')}
                    for e in child.get('trace',{}).get('inherited_tool_calls',[])],
                'evidence_delivery': [{k:e.get(k) for k in ('request','model_delivery')}
                    for e in child.get('trace',{}).get('tool_calls',[])]}))
        # A resumed span shares the original trace but must not replay prior charges.
        resumed = (state.get('resumptions') or [{}])[-1]
        for i, call in enumerate(state.get('model_calls', [])):
            if i < resumed.get('models', 0):
                continue
            key = f'model:{i}'
            if key in self.ended:
                continue
            node = self.node(key, parents.get(call.get('child_id'), parents.get(call.get('stage'), self.root)),
                             call.get('stage', 'model'), 'generation', call.get('input_messages'))
            usage = call.get('usage') or {}
            counts = {k: usage[v] for k, v in [('input','prompt_tokens'), ('output','completion_tokens')]
                      if isinstance(usage.get(v), int)}
            node.update(model=call.get('model', self.model),
                        output=redact({k: call.get(k) for k in ('text','calls','raw_message','probabilities')}),
                        usage_details=counts or None, metadata=redact({k: call.get(k) for k in
                        ('status','finish_reason','error_type','format_error','format_normalizations','available_tools','usage')}),
                        level='ERROR' if call['status']=='failed' else 'DEFAULT')
            if call['status'] != 'started':
                self.end(key, node)
        for i, call in enumerate(state.get('tool_calls', [])):
            if i < resumed.get('tools', 0):
                continue
            key = f'tool:{i}'
            if key in self.ended:
                continue
            node = self.node(key, parents.get(call.get('child_id'), self.root),
                             call['request']['tool'], 'tool', call['request'])
            node.update(output=redact(call.get('result')), metadata=redact({
                'status':call['status'], 'error_type':call.get('error_type'),
                'source_guard':call.get('source_guard'),
                'model_delivery':call.get('model_delivery')}),
                level='ERROR' if call['status']=='failed' else 'DEFAULT')
            if call['status'] != 'started':
                self._project_tool_steps(node, state['run_id'], (call.get('result') or {}).get('call_id'))
                self.end(key,node)
        # End the specialist only after all its final observations have been updated.
        for child in state.get('children', []):
            key='child:'+child['id']
            if child.get('ended_at_ns'):
                self.end(key,self.nodes[key],child['ended_at_ns'])
        self.root.update(output=redact(state.get('answer')), metadata=redact({
            'directory_guard': state.get('directory_guard'),
            'status':state['status'], 'budget':state.get('budget_usage'),
            'plan':state.get('plan'), 'question_intent':state.get('question_intent'),
            'first_decision_recovery':state.get('first_decision_recovery'),
            'stop_reason':state.get('stop_reason'), 'resumed_from':resumed, 'pause_stage':state.get('pause_stage'),
            'citation_validation':state.get('citation_validation'),
            'feedback':state.get('feedback'), 'task_schedule':state.get('task_schedule')}))
        if state['status'] != 'running':
            self.close()

    def close(self):
        try:
            for key, node in reversed(list(self.nodes.items())):
                self.end(key,node)
            if self.root:
                self.end('root',self.root)
        except Exception as error:
            log.warning('Langfuse close unavailable: %s', type(error).__name__)

    def flush(self):
        if self.client:
            def send():
                try:
                    self.client.flush()
                except Exception as error:
                    log.warning('Langfuse flush unavailable: %s',type(error).__name__)
            thread=Thread(target=send, daemon=True)
            thread.start()
            thread.join(timeout=5)
