from literature_rag.observability import LangfuseTrace, redact


class Node:
    trace_id = 'test-trace'
    def __init__(self, **kwargs):
        self.values = kwargs
        self.children = []
        self.ends = 0
    def start_observation(self, **kwargs):
        n = Node(**kwargs)
        self.children.append(n)
        return n
    def update(self, **kwargs):
        assert not self.ends
        self.values.update(kwargs)
    def end(self, **kwargs):
        self.ends += 1
        self.end_time=kwargs.get('end_time')
    def get_trace_url(self, **kwargs):
        return 'https://example.test/trace'


def test_projection_parentage_usage_and_no_duplicate_model_calls():
    c=Node(); t=LangfuseTrace(c,'model')
    s=dict(run_id='r',question='q',status='running',children=[dict(id='r/literature',
        role='literature',task='task',status='running')],model_calls=[dict(stage='literature',
        status='started',input_messages=['q'])],tool_calls=[])
    t.update(s)
    s['model_calls'][0].update(status='completed',text='a',usage={'prompt_tokens':12,'completion_tokens':3})
    t.update(s);t.update(s)
    generation=t.nodes['model:0']
    assert generation in t.nodes['child:r/literature'].children
    assert generation.values['usage_details']=={'input':12,'output':3}
    assert generation.ends==1
    s.update(status='completed',answer='a');t.update(s)
    assert not t.disabled and t.root.ends==1


def test_same_role_followup_generations_attach_to_exact_child_id():
    t=LangfuseTrace(Node(),'model')
    s=dict(run_id='r',question='q',status='running',
        children=[dict(id='r/sql',role='sql',status='completed',ended_at_ns=123),
                  dict(id='r/sql/followup-1',role='sql',phase='followup',status='running')],
        model_calls=[dict(stage='sql',child_id='r/sql',status='completed',text='initial'),
                     dict(stage='sql',child_id='r/sql/followup-1',status='completed',text='followup')],tool_calls=[],
        feedback=dict(used=1,status='executing'))
    t.update(s)
    assert not t.disabled
    assert t.nodes['model:0'] in t.nodes['child:r/sql'].children
    assert t.nodes['model:1'] in t.nodes['child:r/sql/followup-1'].children
    assert t.nodes['child:r/sql/followup-1'].values['name']=='sql agent follow-up'
    assert t.nodes['child:r/sql/followup-1'].values['metadata']['phase']=='followup'
    assert t.root.values['metadata']['feedback']['used']==1


def test_observability_failure_is_isolated():
    class Broken:
        def start_observation(self,**kwargs):raise RuntimeError('network')
    t=LangfuseTrace(Broken())
    t.update(dict(run_id='r',question='q'))
    assert t.disabled


def test_private_fields_and_images_redacted():
    x=redact({'api_key':'secret','text':'sk-example-secret', 'image':'data:image/png;base64,AAAA'})
    assert x=={'api_key':'[REDACTED]','text':'[REDACTED]','image':'[IMAGE OMITTED]'}


def test_child_closes_before_parent_synthesis():
    t=LangfuseTrace(Node(),'model')
    child=dict(id='r/literature',role='literature',status='running')
    s=dict(run_id='r',status='running',children=[child],model_calls=[],tool_calls=[])
    t.update(s)
    child.update(status='completed',ended_at_ns=123,duration_ms=12)
    t.update(s)
    node=t.nodes['child:r/literature']
    assert node.ends==1 and node.end_time==123 and t.root.ends==0
    s['model_calls']=[dict(stage='synthesis_review',status='completed',text='answer')]
    t.update(s)
    assert not t.disabled and node.ends==1


def test_internal_stages_record_failures_and_retrieval_boundaries():
    import pytest
    from literature_rag.stage_trace import StageTrace, stage
    from tests.test_literature_retrieval import make_chunk, ScriptedVectorStore
    from tests.literature_fakes import InMemoryMetadataStore, SpyEmbedder
    from literature_rag.domain.models import VectorMatch
    from literature_rag.application.retrieve import RetrievalService
    metadata=InMemoryMetadataStore();chunk=make_chunk();metadata.chunks[chunk.id]=chunk
    service=RetrievalService(metadata,ScriptedVectorStore([VectorMatch(chunk.id,0.9)]),SpyEmbedder())
    with StageTrace() as trace:
        answer=service.retrieve('fiber',8,0.35)
        with pytest.raises(ValueError):
            with stage('test_failure'):
                raise ValueError('do not persist raw exception')
    assert answer[0].chunk_id==chunk.id
    assert [r['name'] for r in trace.records][:6]==['retrieval.embedding','retrieval.vector_search',
        'retrieval.filter_deduplicate','retrieval.metadata','retrieval.select_seeds','retrieval.context_assembly']
    assert all(r['duration_ms']>=0 and r['ended_at_ns']>=r['started_at_ns'] for r in trace.records)
    assert trace.records[-1]['status']=='failed' and trace.records[-1]['error_type']=='ValueError'


def test_invalid_sql_records_validation_failure_without_connecting(tmp_path,monkeypatch):
    from literature_rag.stage_trace import StageTrace
    from literature_rag.application.tools import ToolTraceStore
    from app import experiment_sql
    monkeypatch.setattr(experiment_sql,'connect',lambda: (_ for _ in ()).throw(AssertionError()))
    store=ToolTraceStore(tmp_path/'trace.sqlite3')
    with StageTrace():
        result=experiment_sql.execute({'tool':'query_experiment_data','sql':'DELETE FROM fiber.v_sample_overview','reason':'test'},'r',store)
    assert result['status']=='failed'
    assert store.read('r')[0]['internal_steps'][0]['name']=='sql.validation'
    assert store.read('r')[0]['internal_steps'][0]['status']=='failed'


def test_tool_stages_export_once_with_worker_times_and_correct_parents(tmp_path, monkeypatch):
    import pytest
    langfuse = pytest.importorskip('langfuse')
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
    from uuid import uuid4
    from literature_rag.application.tools import ToolTraceStore
    from literature_rag.stage_trace import StageTrace, stage

    monkeypatch.delenv('FIBERSCOPE_TRACE_CONTEXT', raising=False)
    exporter = InMemorySpanExporter()
    client = langfuse.Langfuse(public_key='pk-lf-' + uuid4().hex, secret_key='local-only',
                               base_url='http://127.0.0.1', tracer_provider=TracerProvider(),
                               span_exporter=exporter)
    # URL resolution normally queries the remote project. This test exports only to memory.
    monkeypatch.setattr(client, 'get_trace_url', lambda **kwargs: 'local')
    store = ToolTraceStore(tmp_path / 'tools.sqlite3')
    trace = LangfuseTrace(client)
    trace.tool_steps = store.internal_steps
    calls = [dict(status='started', request={'tool': name}) for name in
             ('query_experiment_data', 'search_literature')]
    state = dict(run_id='r', status='running', tool_calls=calls)
    trace.update(state)
    with StageTrace() as sql:
        with stage('sql.validation', password='hidden'):
            with pytest.raises(ValueError), stage('sql.check'):
                raise ValueError('sensitive')
    with StageTrace() as search:
        with stage('retrieval.embed') as out:
            out['count'] = 3
    # Finish in reverse order, checkpoint twice, and include a failed SQL call.
    for i, record, status in [(1, search, 'completed'), (0, sql, 'failed')]:
        call_id = str(i)
        store.save(dict(run_id='r', call_id=call_id, status=status, internal_steps=record.records))
        assert store.internal_steps('other', call_id) == []
        calls[i].update(status=status, result={'call_id': call_id})
        trace.update(state)
        trace.update(state)
    trace.close()
    client.flush()
    spans = exporter.get_finished_spans()
    by_name = {s.name: s for s in spans}
    assert len(spans) == len(by_name) == 6
    for step, parent in [(sql.records[0], 'query_experiment_data'), (sql.records[1], 'sql.validation'),
                         (search.records[0], 'search_literature')]:
        span = by_name[step['name']]
        assert span.parent == by_name[parent].context
        assert (span.start_time, span.end_time) == (step['started_at_ns'], step['ended_at_ns'])
        assert 'hidden' not in str(span.attributes) and 'sensitive' not in str(span.attributes)
    assert by_name['sql.check'].status.status_code.name == 'ERROR'
    assert not trace.disabled


def test_missing_or_unreadable_stages_do_not_break_parent_trace():
    reads = []

    def broken(run_id, call_id):
        reads.append(call_id)
        raise OSError()

    trace = LangfuseTrace(Node())
    trace.tool_steps = broken
    calls = [dict(status='completed', request={'tool': 'read_table'}, result={'call_id': key})
             for key in ('before-pause', 'after-resume')]
    state = dict(run_id='r', status='running', tool_calls=calls, resumptions=[dict(tools=1)])
    trace.update(state)
    trace.update(state)
    assert not trace.disabled and reads == ['after-resume']
    assert trace.nodes['tool:1'].ends == 1


def test_sql_cli_is_lightweight_in_fresh_process(tmp_path):
    import json
    import subprocess
    import sys
    from pathlib import Path

    script = """
import io, json, sys
sys.path.insert(0, sys.argv[1])
import literature_worker
literature_worker.__file__ = sys.argv[2]
sys.stdin = io.StringIO(json.dumps(dict(run_id='test', tool_call=dict(
    tool='query_experiment_data', sql='SELECT sqrt(4)', reason='test'))))
literature_worker.run_cli()
from app import experiment_sql
experiment_sql.psycopg.connect = lambda **kw: kw['options']
assert 'default_transaction_read_only=on' in experiment_sql.connect()
unwanted = {'app.main', 'fastapi', 'openai', 'chromadb', 'langfuse'} & sys.modules.keys()
assert not unwanted, unwanted
"""
    p = subprocess.run([sys.executable, '-I', '-X', 'utf8', '-c', script,
                        str(Path(__file__).resolve().parents[1]), str(tmp_path / 'backend/literature_worker.py')],
                       capture_output=True, encoding='utf-8', timeout=30)
    assert p.returncode == 0, p.stderr
    assert json.loads(p.stdout)['error_code'] == 'unsupported_sql'
