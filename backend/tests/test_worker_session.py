"""Per-question process lifetime, IPC isolation and recovery without live providers."""
import json
import os

import pytest

import agent_runner
import literature_worker
from agent_runner import QuestionWorkerPool, _ToolWorker
from literature_rag.application.tools import ToolTraceStore
from tests.test_body_table_context import source_library


def isolated_worker(tmp_path, monkeypatch):
    library, chunks = source_library(tmp_path)
    # The temporary launcher isolates the tool ledger and config from the user's library.
    backend = tmp_path / 'backend'
    backend.mkdir()
    worker = backend / 'literature_worker.py'
    worker.write_text(f"""
import sys
sys.path.insert(0, {str(agent_runner.ROOT / 'backend')!r})
import literature_worker
literature_worker.__file__ = __file__
if '--server' in sys.argv:
    literature_worker.run_stream()
else:
    literature_worker.run_cli()
""", encoding='utf-8')
    monkeypatch.setattr(agent_runner, 'ROOT', tmp_path)
    for name in list(os.environ):
        if name.startswith('RAG_'):
            monkeypatch.delenv(name)
    monkeypatch.setenv('RAG_CONTEXT_EXPANSION_ENABLED', 'true')
    monkeypatch.setenv('RAG_CONTEXT_EXPANSION_STRATEGY', 'body_section')
    store = ToolTraceStore(tmp_path / '.rag-data/tool-traces.sqlite3')
    return library, chunks, store


def test_multiple_real_reads_match_one_shot_and_preserve_ledger(tmp_path, monkeypatch):
    library, chunks, store = isolated_worker(tmp_path, monkeypatch)
    table = dict(tool='read_table', document_id='paper', chunk_id=chunks[2].id, reason='核对表格')
    directory = dict(tool='list_sections', document_id='paper', reason='查看目录')
    session = QuestionWorkerPool('run')
    assert not any(w.process for w in session._workers)
    sql = dict(tool='query_experiment_data', sql='SELECT sqrt(4)', reason='validation')
    try:
        # Fail before registration, then verify subsequent calls use independent state.
        failed = session.call(dict(tool_call=directory, run_id='run', data_dir=str(tmp_path / 'missing')), 15)
        assert failed['error_code'] == 'worker_failed'
        assert str(tmp_path) not in json.dumps(failed)
        proc, = [w.process for w in session._workers if w.process]
        ids = []
        for request in [directory, table, sql, table]:
            body = dict(tool_call=request, run_id='run', data_dir=str(library))
            actual = session.call(body, 15)
            assert [w.process for w in session._workers if w.process] == [proc]
            if request is sql:
                assert actual['error_code'] == 'unsupported_sql'
            else:
                assert actual['status'] == 'completed'
            ids.append(actual.pop('call_id'))
            expected = agent_runner.run_tool_worker(body, 15)
            expected.pop('call_id')
            assert actual == expected
        assert len(set(ids)) == 4
        assert store.internal_steps('run', ids[2])[0]['name'] == 'sql.validation'
        assert not store.internal_steps('run', ids[3])
        assert [r['call_id'] for r in store.read('run')][::2] == ids
        evidence, = store.evidence('run')
        assert evidence['ref'] == '[1]' and set(ids[1::2]) <= set(evidence['call_ids'])
    finally:
        session.close()
    assert proc.poll() is not None


def test_literature_runtime_caches_immutable_resources_without_sharing_tool_state(tmp_path, monkeypatch, record_property):
    """P2.3 keeps expensive library clients per worker, not per request."""
    (tmp_path / 'metadata.sqlite3').touch()
    calls = {name: 0 for name in ('search', 'tables', 'visual', 'assets', 'body', 'reranker')}

    monkeypatch.setattr(literature_worker, '_search_clients',
                        lambda settings, root: (calls.__setitem__('search', calls['search'] + 1) or
                                                (object(), object())))

    from literature_rag.application.table_evidence import TableRelations
    from literature_rag.application.visual_evidence import VisualAssetDirectory, VisualCatalog
    from literature_rag.application.body_context import BodySectionCatalog
    import literature_rag.adapters.providers.rerank as rerank_provider

    def loader(name):
        def load(cls, *args):
            calls[name] += 1
            return object()
        return classmethod(load)

    monkeypatch.setattr(TableRelations, 'load', loader('tables'))
    monkeypatch.setattr(VisualCatalog, 'load', loader('visual'))
    monkeypatch.setattr(VisualAssetDirectory, 'load', loader('assets'))
    monkeypatch.setattr(BodySectionCatalog, 'load', loader('body'))
    monkeypatch.setattr(rerank_provider, 'build_reranker',
                        lambda settings: calls.__setitem__('reranker', calls['reranker'] + 1) or object())

    runtime = literature_worker.LiteratureRuntime(tmp_path)
    try:
        assert runtime.search_clients() == runtime.search_clients()
        assert runtime.tables() is runtime.tables()
        assert runtime.images(full=True) is runtime.images(full=True)
        assert runtime.images(validate=False) is runtime.images(validate=False)
        # A later validated image lookup upgrades the unvalidated cache once.
        assert runtime.images(validate=True) is runtime.images(validate=True)
        assert runtime.body() is runtime.body()
        assert runtime.reranker_client() is runtime.reranker_client()
    finally:
        runtime.close()
    record_property('closure', {'loader_calls': calls})
    assert calls == {'search': 1, 'tables': 1, 'visual': 1,
                     'assets': 2, 'body': 1, 'reranker': 1}


@pytest.fixture
def session(tmp_path):
    script = tmp_path / 'test_worker.py'
    script.write_text("""
import json, sys, time
for line in sys.stdin:
    req = json.loads(line)
    mode = req['body'].get('mode')
    if mode == 'timeout':
        time.sleep(30)
    if mode == 'exit':
        print('out of memory: private details', file=sys.stderr, flush=True)
        sys.exit(3)
    if mode == 'wrong_id':
        req['request_id'] = 'not-current'
    if mode == 'bad_json':
        print('private invalid output', flush=True)
        continue
    result = dict(status='completed', mode=mode)
    if 'assemble_scoped_search' in req['body']:
        result = dict(result=dict(evidence=['combined']), internal_steps=[])
    if req['body'].get('defer_search_registration'):
        result = dict(deferred_search_record=dict(status='completed'))
    print(json.dumps(dict(request_id=req['request_id'], result=result)), flush=True)
""", encoding='utf-8')
    worker = _ToolWorker(script)
    try:
        yield worker
    finally:
        worker.close()


@pytest.mark.parametrize('mode', ['timeout', 'exit', 'wrong_id', 'bad_json'])
def test_broken_worker_is_retired_without_replaying_request(session, mode):
    assert session.call({}, 0)['error_code'] == 'tool_timeout'
    assert session.process is None
    assert session.call({}, 5)['status'] == 'completed'
    first = session.process
    failure = session.call(dict(mode=mode), .2 if mode == 'timeout' else 5)
    assert failure['error_code'] == ('tool_timeout' if mode == 'timeout' else 'worker_failed')
    assert 'private' not in json.dumps(failure)
    if mode == 'exit':
        assert failure['worker_diagnostic']['stderr_signatures'] == ['memory_allocation']
    assert first.poll() is not None and session.process is None
    assert session.call(dict(mode='next'), 5) == dict(status='completed', mode='next')
    assert session.process is not first


def test_parallel_registration_and_assembly_keep_their_own_response_shapes(session):
    ranking = session.call(dict(defer_search_registration=True), 5)
    proc = session.process
    expanded = session.call(dict(assemble_scoped_search={'seeds': []}), 5)
    assert ranking == dict(deferred_search_record=dict(status='completed'))
    assert expanded == dict(result=dict(evidence=['combined']), internal_steps=[])
    assert session.process is proc


def test_pool_bounds_parallel_streams_and_reuses_them(session, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier, Event

    pool = QuestionWorkerPool('run', worker_path=session.path)
    modes = [1, 2, 3]
    ready, release = Barrier(len(modes) + 1, timeout=10), Event()
    original = _ToolWorker._exchange

    def hold(proc, payload, responses):
        ready.wait()
        release.wait(10)
        original(proc, payload, responses)

    monkeypatch.setattr(_ToolWorker, '_exchange', staticmethod(hold))
    monkeypatch.setattr(agent_runner, 'run_tool_worker', lambda *_: pytest.fail('unexpected one-shot process'))
    try:
        with ThreadPoolExecutor(max_workers=len(modes)) as executor:
            requests = [dict(run_id='run', mode=i, tool_call={'tool': 'search_literature'}) for i in modes]
            futures = [executor.submit(pool.call, request, 15) for request in requests]
            try:
                ready.wait()
                processes = [w.process for w in pool._workers]
                assert len({p.pid for p in processes}) == len(modes)
                expired = pool.call(dict(run_id='run', mode=4), .05)
                assert expired['error_code'] == 'tool_timeout'
                assert expired['worker_diagnostic']['kind'] == 'pool_deadline_exhausted'
            finally:
                release.set()
            assert [f.result()['mode'] for f in futures] == modes
            # Second parallel wave must reuse the same processes.
            futures = [executor.submit(pool.call, request, 15) for request in requests]
            ready.wait()
            assert [f.result()['mode'] for f in futures] == modes
            assert [w.process for w in pool._workers] == processes
    finally:
        pool.close()
    assert all(p.poll() is not None for p in processes)
    with pytest.raises(RuntimeError, match='closed'):
        pool.call(dict(run_id='run'), 5)


def test_pool_does_not_replay_failed_request_or_accept_another_run(session):
    pool = QuestionWorkerPool('run', max_workers=1, worker_path=session.path)
    try:
        with pytest.raises(ValueError, match='another question'):
            pool.call(dict(run_id='another'), 5)
        assert pool._workers[0].process is None
        assert pool.call(dict(run_id='run', mode='exit'), 5)['error_code'] == 'worker_failed'
        assert pool._workers[0].process is None
        assert pool.call(dict(run_id='run', mode='next'), 5)['mode'] == 'next'
    finally:
        pool.close()


def test_five_scoped_queries_queue_and_commit_in_request_order(tmp_path):
    script = tmp_path / 'search.py'
    script.write_text("""
import json, os, sys, time
for line in sys.stdin:
    envelope = json.loads(line)
    body = envelope['body']
    request = body['tool_call']
    doc = request['document_id']
    if doc == 'a':
        time.sleep(.15)
    evidence = dict(ref='[1]', document_id=doc, chunk_id=doc, filename=doc+'.pdf',
                    text=doc, page_start=1, page_end=1)
    record = dict(status='completed', call_id=doc, run_id=body['run_id'], input=request,
                  result=dict(evidence=[evidence], pid=os.getpid()))
    print(json.dumps(dict(request_id=envelope['request_id'],
                          result=dict(deferred_search_record=record))), flush=True)
""", encoding='utf-8')
    store = ToolTraceStore(tmp_path / 'ledger.sqlite3')
    pool = QuestionWorkerPool('run', max_workers=2, worker_path=script)
    requests = [(dict(tool='search_literature', document_id=doc, query='test'), i)
                for i, doc in enumerate('abcde')]

    def execute(request, run_id, timeout, *, defer_search_registration):
        assert defer_search_registration
        return pool.call(dict(run_id=run_id, tool_call=request), timeout)

    try:
        outputs = list(agent_runner.execute_parallel_searches(
            requests, 'run', 15, execute=execute, trace_store=store))
    finally:
        pool.close()
    assert len({r['result']['pid'] for r in outputs}) == 2
    assert [r['call_id'] for r in outputs] == list('abcde')
    assert [(e['ref'], e['content']['document_id']) for e in store.evidence('run')] == [
        (f'[{i}]', doc) for i, doc in enumerate('abcde', 1)]
