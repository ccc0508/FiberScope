"""Per-question process lifetime, IPC isolation and recovery without live providers."""
import json
import os

import pytest

import agent_runner
from agent_runner import LiteratureWorkerSession
from literature_rag.application.tools import ToolTraceStore
from tests.test_body_table_context import source_library


def test_multiple_real_reads_match_one_shot_and_preserve_ledger(tmp_path, monkeypatch):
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
    table = dict(tool='read_table', document_id='paper', chunk_id=chunks[2].id, reason='核对表格')
    directory = dict(tool='list_sections', document_id='paper', reason='查看目录')
    session = LiteratureWorkerSession()
    assert session.process is None
    try:
        # Fail before registration, then verify subsequent calls use independent state.
        failed = session.call(dict(tool_call=directory, run_id='run', data_dir=str(tmp_path / 'missing')), 15)
        assert failed['error_code'] == 'worker_failed'
        assert str(tmp_path) not in json.dumps(failed)
        proc = session.process
        ids = []
        for request in [directory, table, table]:
            body = dict(tool_call=request, run_id='run', data_dir=str(library))
            actual = session.call(body, 15)
            assert session.process is proc
            assert actual['status'] == 'completed'
            ids.append(actual.pop('call_id'))
            expected = agent_runner.run_tool_worker(body, 15)
            expected.pop('call_id')
            assert actual == expected
        assert len(set(ids)) == 3
        assert [r['call_id'] for r in store.read('run')][::2] == ids
        evidence, = store.evidence('run')
        assert evidence['ref'] == '[1]' and set(ids[1:]) <= set(evidence['call_ids'])
    finally:
        session.close()
    assert proc.poll() is not None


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
    worker = LiteratureWorkerSession(script)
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


def test_overlapping_tools_do_not_share_the_stream(session, monkeypatch):
    from threading import Event, Thread

    busy, release = Event(), Event()
    exchange = session._exchange

    def hold(*args):
        busy.set()
        assert release.wait(5)
        exchange(*args)

    monkeypatch.setattr(session, '_exchange', hold)
    monkeypatch.setattr(agent_runner, 'run_tool_worker', lambda body, timeout: dict(mode=body['mode']))
    results = []
    thread = Thread(target=lambda: results.append(session.call(dict(mode='first'), 10)))
    thread.start()
    try:
        assert busy.wait(5)
        assert session.call(dict(mode='parallel'), 5) == dict(mode='parallel')
    finally:
        release.set()
        thread.join(10)
    assert results == [dict(status='completed', mode='first')]
