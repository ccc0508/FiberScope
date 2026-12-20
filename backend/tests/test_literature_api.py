import json
import sqlite3
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from threading import Event
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from app import literature

_clients = []


@pytest.fixture(autouse=True)
def close_clients():
    yield
    while _clients:
        _clients.pop().__exit__(None, None, None)


def finished(client, record_id):
    for _ in range(100):
        response = client.get(f'/api/v1/literature/history/{record_id}')
        assert response.status_code == 200
        body = response.json()
        if body['status'] != 'processing':
            return body
        time.sleep(.02)
    pytest.fail('worker did not finish')


@pytest.fixture
def configured(tmp_path):
    (tmp_path / 'papers').mkdir()
    (tmp_path / 'papers/paper.pdf').write_bytes(b'%PDF-1.4\nfixture')
    with sqlite3.connect(tmp_path / 'metadata.sqlite3') as conn:
        conn.execute('CREATE TABLE documents (id TEXT, filename TEXT, file_path TEXT, status TEXT, page_count INTEGER, chunk_count INTEGER)')
        conn.execute("INSERT INTO documents VALUES ('doc1','paper.pdf','papers/paper.pdf','completed',14,44)")
    return literature.LiteratureSettings(_env_file=None, enabled=True, data_dir=tmp_path, engine='legacy', timeout_seconds=90)


def client_for(config):
    app = FastAPI()
    app.include_router(literature.router(config))
    client = TestClient(app)
    client.__enter__()
    _clients.append(client)
    return client


def test_documents_and_pdf_do_not_expose_local_paths(configured):
    client = client_for(configured)
    response = client.get('/api/v1/literature/documents')
    assert response.status_code == 200
    assert response.json()['documents'] == [{'id':'doc1','filename':'paper.pdf','page_count':14,'chunk_count':44}]
    response = client.get('/api/v1/literature/documents/doc1/pdf')
    assert response.headers['content-type'] == 'application/pdf'
    assert response.headers['content-disposition'].startswith('inline')
    assert response.content.startswith(b'%PDF')
    assert client.get('/api/v1/literature/documents/unknown/pdf').status_code == 404
    with sqlite3.connect(configured.root / 'metadata.sqlite3') as conn:
        conn.execute("UPDATE documents SET file_path='../outside.pdf'")
    assert client.get('/api/v1/literature/documents/doc1/pdf').status_code == 404


def test_discovery_health_reports_aggregate_index_state(configured):
    with sqlite3.connect(configured.root / 'metadata.sqlite3') as conn:
        conn.execute("ALTER TABLE documents ADD COLUMN file_hash TEXT DEFAULT 'fixture-hash'")
        conn.execute('CREATE TABLE chunks (document_id TEXT)')
        conn.execute("INSERT INTO chunks VALUES ('doc1')")
    from literature_rag.application.paper_discovery import discovery_index_health
    client = client_for(configured)
    path = '/api/v1/literature/discovery/health'
    assert client.get(path).json()['status'] == 'pending'
    assert not discovery_index_health(configured.root)['index_exists']
    discovery_index_health(configured.root, rebuild=True)
    response = client.get(path)
    assert response.status_code == 200
    assert response.json() == {
        'status': 'ok', 'active_papers': 1, 'indexed_papers': 1,
        'missing_count': 0, 'fts5_available': True, 'stale': False, 'version': '',
        'missing_document_ids': [], 'unverified_count': 1, 'missing_abstract_count': 1,
        'index_exists': True, 'paper_vector_status': 'missing', 'paper_vector_count': 0,
        'paper_vector_manifest_count': 0, 'paper_vector_stale': False,
    }


@pytest.mark.parametrize('stored_path', ['papers/paper.pdf', r'papers\paper.pdf'])
def test_pdf_accepts_portable_imported_paths(configured, stored_path):
    with sqlite3.connect(configured.root / 'metadata.sqlite3') as conn:
        conn.execute('UPDATE documents SET file_path=?', (stored_path,))
    response = client_for(configured).get('/api/v1/literature/documents/doc1/pdf')
    assert response.status_code == 200
    assert response.headers['content-type'] == 'application/pdf'
    assert response.content.startswith(b'%PDF')


@pytest.mark.parametrize('stored_path', ['../outside.pdf', r'..\outside.pdf', r'papers\..\outside.pdf'])
def test_pdf_rejects_traversal_after_separator_normalization(configured, stored_path):
    (configured.root / 'outside.pdf').write_bytes(b'%PDF-1.4\noutside papers')
    with sqlite3.connect(configured.root / 'metadata.sqlite3') as conn:
        conn.execute('UPDATE documents SET file_path=?', (stored_path,))
    assert client_for(configured).get('/api/v1/literature/documents/doc1/pdf').status_code == 404


def test_saved_citation_location_uses_only_matching_mineru_regions(configured):
    chunk_text = 'The quoted original begins here.'
    with sqlite3.connect(configured.root / 'metadata.sqlite3') as conn:
        conn.execute('CREATE TABLE chunks (id TEXT, document_id TEXT, text TEXT)')
        conn.executemany('INSERT INTO chunks VALUES (?,?,?)', [
            ('supported', 'doc1', chunk_text), ('foreign', 'doc2', chunk_text),
        ])
    spans = [
        {'source_id': 'a', 'page': 3, 'bbox': [100, 200, 300, 400]},
        {'source_id': 'b', 'page': 4, 'bbox': [200, 300, 400, 500]},
        {'source_id': 'c', 'page': 4, 'bbox': [200, 300, 400, 500]},
        {'source_id': 'invalid', 'page': 4, 'bbox': [-1, 300, 400, 500]},
        {'source_id': 'out-of-range', 'page': 5, 'bbox': [100, 200, 300, 400]},
    ]
    entry = {'text_sha256': sha256(chunk_text.encode()).hexdigest(), 'source_spans': spans}
    (configured.root / 'structure.json').write_text(json.dumps({
        'mapping': {'supported': entry, 'foreign': entry | {'source_spans': [
            {'source_id': 'foreign', 'page': 3, 'bbox': [0, 0, 1000, 1000]},
        ]}},
    }), encoding='utf-8')
    base = dict(document_id='doc1', page_start=3, page_end=4)
    citations = [
        dict(base, ref='[1]', source_chunks=[
            dict(chunk_id='supported', text=chunk_text),
            dict(chunk_id='foreign', text=chunk_text),
        ]),
        dict(base, ref='[2]', chunk_id='supported', excerpt='changed original'),
        dict(base, ref='[3]', kind='source_image', visual_assets=[
            dict(document_id='doc1', page=4, bbox=[120, 100, 280, 200]),
        ]),
        dict(ref='[4]', kind='experiment_query', document_id=''),
    ]
    store = literature.HistoryStore(configured.root / 'qa_history.sqlite3')
    store.initialize()
    owner, _ = store.session(None)
    history_id = store.create(owner, 'reader-test', '测试引用定位', {})['id']
    store.complete(history_id, dict(status='answered', answer='答案 [1] [2] [3] [4]',
                                    citations=citations), latency_ms=1)
    client = client_for(configured)
    path = f'/api/v1/literature/history/{history_id}/citations'
    assert client.get(f'{path}/1/location').json() == dict(
        document_id='doc1', filename='paper.pdf', page_start=3, page_end=4,
        regions=[dict(page=3, bbox=[100, 200, 300, 400]), dict(page=4, bbox=[200, 300, 400, 500])],
    )
    assert client.get(f'{path}/2/location').json()['regions'] == []
    assert client.get(f'{path}/3/location').json()['regions'] == [dict(page=4, bbox=[120, 100, 280, 200])]
    assert client.get(f'{path}/4/location').status_code == 404
    assert client.get(f'{path}/5/location').status_code == 404


@pytest.mark.parametrize(('excerpt', 'offset', 'pages'), [
    ('second', None, [4]),
    ('end\n\nshared', None, [3, 4]),
    ('shared', None, []),
    ('shared', 20, [4]),
    ('shared', 1, []),
    ('Title', None, []),
])
def test_partial_citation_matches_only_overlapping_regions(configured, excerpt, offset, pages):
    from app.citation_reader import citation_regions

    spans = [
        dict(source_id='a', page=3, bbox=[10, 20, 30, 40], text='shared end'),
        dict(source_id='b', page=4, bbox=[50, 60, 70, 80], text='shared second'),
    ]
    text = '[Title]\n' + '\n\n'.join(span['text'] for span in spans)
    entry = dict(text_sha256=sha256(text.encode()).hexdigest(), source_spans=spans)
    (configured.root / 'structure.json').write_text(json.dumps({'mapping': {'c': entry}}))
    part = dict(chunk_id='c', text=excerpt)
    if offset is not None:
        part.update(start_char=offset, end_char=offset + len(excerpt))
    citation = dict(document_id='doc1', source_chunks=[part])
    with sqlite3.connect(configured.root / 'metadata.sqlite3') as conn:
        conn.row_factory = sqlite3.Row
        conn.execute('CREATE TABLE chunks (id TEXT, document_id TEXT, text TEXT)')
        conn.execute('INSERT INTO chunks VALUES (?,?,?)', ('c', 'doc1', text))
        regions = citation_regions(conn, configured.root, {}, citation, 3, 4)
    assert [region['page'] for region in regions] == pages


@pytest.mark.parametrize('payload', [{}, {'question':' '}, {'question':'x'}, {'question':'x'*2001}, {'question':'有效问题','path':'../../secret'}])
def test_question_validation(configured, monkeypatch, payload):
    monkeypatch.setattr(literature, 'run_answer', lambda *a: pytest.fail('invalid input reached provider'))
    assert client_for(configured).post('/api/v1/literature/ask', json=payload).status_code == 422


def test_disabled_and_legacy_empty_library_do_not_call_model(configured, monkeypatch):
    monkeypatch.setattr(literature, 'run_answer', lambda *a: pytest.fail('unexpected provider call'))
    disabled = configured.model_copy(update={'enabled':False})
    assert client_for(disabled).get('/api/v1/literature/documents').json()['enabled'] is False
    assert client_for(disabled).post('/api/v1/literature/ask', json={'question':'打浆影响？'}).status_code == 503
    with sqlite3.connect(configured.root / 'metadata.sqlite3') as conn:
        conn.execute('DELETE FROM documents')
    client = client_for(configured.model_copy(update={'engine': 'legacy'}))
    response = client.post('/api/v1/literature/ask', json={'question':'打浆影响？'})
    record = finished(client, response.json()['id'])
    assert record['status'] == 'refused'
    assert record['reason_code'] == 'empty_library'


def test_single_agent_answers_directly_without_a_library(configured, monkeypatch):
    config = configured.model_copy(update={'engine': 'agent', 'library_dir': configured.root / 'missing'})
    monkeypatch.setattr(literature, 'run_answer', lambda config, question: {
        'status': 'answered', 'answer': '今天是星期三。', 'citations': [],
    })
    client = client_for(config)
    catalog = client.get('/api/v1/literature/documents').json()
    assert catalog['supports_general_questions'] is True
    assert catalog['documents'] == []
    response = client.post('/api/v1/literature/ask', json={'question': '今天星期几？'})
    assert finished(client, response.json()['id'])['result']['answer'] == '今天是星期三。'


def test_worker_deadline_and_error_redaction(configured, monkeypatch):
    def timeout(**kwargs):
        assert kwargs['timeout'] == 90
        assert 'shell' not in kwargs
        assert json.loads(kwargs['input'])['question'] == '打浆影响？'
        assert json.loads(kwargs['input'])['request_timeout_seconds'] == 90
        raise subprocess.TimeoutExpired('worker', 90)
    def deadline_process(args, **kwargs):
        assert args[1:4] == ['-I', '-X', 'utf8']
        return SimpleNamespace(communicate=lambda **kw: timeout(**kw) if 'input' in kw else None, poll=lambda: 1)
    monkeypatch.setattr(subprocess, 'Popen', deadline_process)
    with pytest.raises(HTTPException) as error:
        literature.run_answer(configured, '打浆影响？')
    assert error.value.status_code == 504
    monkeypatch.setattr(subprocess, 'Popen', lambda *a, **k: SimpleNamespace(
        returncode=1, poll=lambda: 1, communicate=lambda **kw: ('', 'secret-api-key-and-provider-url')))
    with pytest.raises(HTTPException) as error:
        literature.run_answer(configured, '打浆影响？')
    assert 'secret' not in str(error.value.detail)
    assert error.value.status_code == 503


def test_answer_serialization_and_bad_worker_output(configured, monkeypatch):
    body={'status':'answered','answer':'有依据的回答 [1]','citations':[{'ref':'[1]','document_id':'doc1','page_start':3,'excerpt':'original evidence'}],'latency_ms':20}
    monkeypatch.setattr(subprocess, 'Popen', lambda *a, **k: SimpleNamespace(
        returncode=0, poll=lambda: 0, communicate=lambda **kw: (json.dumps(body), '')))
    client = client_for(configured)
    response = client.post('/api/v1/literature/ask',json={'question':'打浆影响？'})
    record = finished(client, response.json()['id'])
    assert record['result']['answer'] == body['answer']
    assert record['result']['citations'] == body['citations']
    assert record['latency_ms'] is not None
    monkeypatch.setattr(subprocess, 'Popen', lambda *a, **k: SimpleNamespace(
        returncode=0, poll=lambda: 0, communicate=lambda **kw: ('not-json', '')))
    response = client.post('/api/v1/literature/ask',json={'question':'打浆影响？'})
    record = finished(client, response.json()['id'])
    assert record['status'] == 'failed'
    assert record['error_status'] == 503


def test_concurrent_question_is_rejected_and_slot_is_released(configured, monkeypatch):
    entered, release = Event(), Event()
    def blocked(*args):
        entered.set()
        assert release.wait(5)
        return {'status':'refused','answer':'没有证据','citations':[],'latency_ms':0}
    monkeypatch.setattr(literature, 'run_answer', blocked)
    client = client_for(configured)
    client.get('/api/v1/literature/history')
    with ThreadPoolExecutor(2) as executor:
        future = executor.submit(client.post, '/api/v1/literature/ask', json={'question':'打浆影响？'})
        try:
            assert entered.wait(5)
            assert client.post('/api/v1/literature/ask',json={'question':'第二个问题'}).status_code == 429
        finally:
            release.set()
        response = future.result()
        assert response.status_code == 202
    finished(client, response.json()['id'])
    response = client.post('/api/v1/literature/ask',json={'question':'再问一次'})
    assert response.status_code == 202
    finished(client, response.json()['id'])


def test_post_cors_and_errors_keep_request_id(monkeypatch):
    from app.main import Settings, create_app
    monkeypatch.setenv('LITERATURE_ENABLED', 'false')
    app = create_app(Settings(_env_file=None))
    with TestClient(app) as client:
        response = client.options('/api/v1/literature/ask', headers={
            'Origin':'http://localhost:5173','Access-Control-Request-Method':'POST','Access-Control-Request-Headers':'content-type'})
        assert response.status_code == 200
        assert 'POST' in response.headers['access-control-allow-methods']
        response = client.post('/api/v1/literature/ask', json={'question':' '})
        assert response.status_code == 422
        assert response.json()['error']['request_id'] == response.headers['X-Request-ID']


def test_cache_answer_images_failure_does_not_overwrite_valid_answer(configured, monkeypatch):
    from app import qa_images
    from literature_rag.domain.errors import InfrastructureError

    body = {
        'status': 'answered', 'answer': '有效回答 [1]',
        'citations': [{'ref': '[1]', 'document_id': 'doc1', 'page_start': 1, 'excerpt': 'orig'}],
        'latency_ms': 12,
    }
    monkeypatch.setattr(literature, 'run_answer', lambda *a: dict(body))
    monkeypatch.setattr(qa_images, 'cache_answer_images', lambda *a: (_ for _ in ()).throw(InfrastructureError('broken cache')))
    client = client_for(configured)
    record = finished(client, client.post('/api/v1/literature/ask', json={'question': '图片缓存异常测试？'}).json()['id'])
    assert record['status'] == 'answered'
    assert record['result']['answer'] == '有效回答 [1]'


def test_submit_executor_failure_marks_record_failed_and_releases_slot(configured, monkeypatch):
    runner = literature.QuestionRunner(configured)
    runner.ensure()
    try:
        owner, _ = runner.store.session(None)
        monkeypatch.setattr(runner.executor, 'submit', lambda *a, **k: (_ for _ in ()).throw(RuntimeError('pool closed')))
        body = literature.Question(question='调度失败测试问题')
        with pytest.raises(RuntimeError, match='pool closed'):
            runner.submit(owner, body, time.perf_counter())
        saved = runner.store.by_key(owner, str(body.request_id))
        assert saved is not None
        assert saved['status'] == 'failed'
        assert saved['reason_code'] == 'worker_error'
        assert runner.slot.acquire(blocking=False)
        runner.slot.release()
    finally:
        runner.close()


def test_save_errors_is_bounded_and_lock_protected(configured):
    runner = literature.QuestionRunner(configured)
    total = literature.MAX_SAVE_ERRORS + 25
    for idx in range(total):
        runner.mark_save_error(f'rec-{idx}')
    assert len(runner.save_errors) == literature.MAX_SAVE_ERRORS
    assert not runner.has_save_error('rec-0')
    assert runner.has_save_error(f'rec-{total - 1}')


def test_question_runner_close_terminates_active_agent_subprocess(configured, monkeypatch):
    import sys
    from app import agent_answer

    started = Event()
    real_popen = subprocess.Popen
    spawned = []

    def sleeping_popen(args, **kwargs):
        if not any('agent_runner.py' in str(part) for part in args):
            return real_popen(args, **kwargs)
        proc = real_popen(
            [sys.executable, '-c', 'import time; time.sleep(30)'],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding='utf-8',
            start_new_session=kwargs.get('start_new_session', False),
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
        )
        spawned.append(proc)
        started.set()
        return proc

    config = configured.model_copy(update={'engine': 'agent', 'timeout_seconds': 90})
    monkeypatch.setattr(agent_answer.subprocess, 'Popen', sleeping_popen)
    runner = literature.QuestionRunner(config)
    runner.ensure()
    owner, _ = runner.store.session(None)
    runner.submit(owner, literature.Question(question='关闭终止子进程测试'), time.perf_counter())
    assert started.wait(5)
    t0 = time.monotonic()
    runner.close()
    elapsed = time.monotonic() - t0
    assert elapsed < 5
    assert spawned and spawned[0].poll() is not None


@pytest.mark.parametrize('engine', ['legacy', 'agent'])
def test_cancel_reaps_worker_and_only_affects_selected_record(configured, monkeypatch, engine):
    import sys
    from app import agent_answer

    base = '/api/v1/literature'
    started = Event()
    real_popen = subprocess.Popen
    spawned = []

    def slow_worker(args, **kwargs):
        if not any(str(arg).endswith(('agent_runner.py', 'literature_worker.py')) for arg in args):
            return real_popen(args, **kwargs)
        proc = real_popen([sys.executable, '-c', 'import time; time.sleep(30)'], **kwargs)
        spawned.append(proc)
        started.set()
        return proc

    monkeypatch.setattr(agent_answer.subprocess, 'Popen', slow_worker)
    config = configured.model_copy(update={'engine': engine})
    client = client_for(config)
    record = client.post(base + '/ask', json={'question': '测试停止'}).json()
    assert started.wait(5)
    rid = record['id']
    url = f'{base}/history/{rid}/cancel'
    assert client.post(base + '/history/wrong/cancel').status_code == 404
    assert client.post(url, headers={'Origin': 'https://example.invalid'}).status_code == 403
    assert client.post(f'{base}/conversations/{rid}/manage', json={'action': 'delete'}).status_code == 409
    assert spawned[0].poll() is None
    for _ in range(2):
        result = client.post(url).json()
        assert result['status'] == 'cancelled' and result['result'] is None
    assert spawned[0].poll() is not None
    assert 'cancelled' in client.get(f'{base}/history/{rid}/stream').text
    for grouped in ['true', 'false']:
        assert client.get(base + '/history?grouped=' + grouped).json()['data'][0]['status'] == 'cancelled'
    assert json.loads(client.get(base + '/history/export').text)['status'] == 'cancelled'
    assert not literature.HistoryStore(config.root / 'qa_history.sqlite3').recent_completed_turns(rid)
    monkeypatch.setattr(literature, 'run_answer', lambda *_: dict(
        status='answered', answer='ok', citations=[], latency_ms=1))
    new = client.post(base + '/ask', json={'question': '继续测试', 'conversation_id': rid})
    assert new.status_code == 202
    second = new.json()['id']
    assert finished(client, second)['status'] == 'answered'
    assert client.post(f'{base}/history/{second}/cancel').json()['status'] == 'answered'


def test_cancel_before_process_registration_cannot_publish_late_result(configured, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from app import agent_answer

    entered, release = Event(), Event()
    killed = []
    def delayed_worker(*args):
        entered.set()
        assert release.wait(5)
        returncode, _ = agent_answer.run_tracked_worker(['mock'], None, '', 3)
        pytest.fail(f'registration should reject the late worker ({returncode})')

    def stop(proc):
        killed.append(proc)
        proc.returncode = -1

    fake = SimpleNamespace(returncode=None, communicate=lambda **kw: ('', ''), poll=lambda: fake.returncode)
    monkeypatch.setattr(agent_answer.subprocess, 'Popen', lambda *a, **kw: fake)
    monkeypatch.setattr(agent_answer, 'terminate_process_tree', stop)
    monkeypatch.setattr(literature, 'run_answer', delayed_worker)
    runner = literature.QuestionRunner(configured)
    runner.ensure()
    try:
        owner, _ = runner.store.session(None)
        record = runner.submit(owner, literature.Question(question='启动前取消'), time.perf_counter())
        assert entered.wait(5)
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(runner.cancel, record['id'])
            for _ in range(200):
                with runner.lock:
                    if runner.active.cancelling:
                        break
                time.sleep(0.005)
            release.set()
            future.result(timeout=5)
        assert killed == [fake]
        assert runner.store.get(owner, record['id'])['status'] == 'cancelled'
    finally:
        release.set()
        runner.close()


@pytest.mark.parametrize("finish_action", ["resume", "cancel", "retry_start", "failed_after_restore"])
def test_durable_pause_across_restart(configured, monkeypatch, finish_action):
    from app import agent_answer
    from literature_rag.application.agent_checkpoint import Snapshot
    config = configured.model_copy(update={"engine": "agent", "agent_architecture": "single"})
    monkeypatch.setattr(agent_answer, "ROOT", configured.root)
    entered, release = Event(), Event()
    runs = []

    def worker(args, env, payload, timeout):
        rid = args[args.index("--run-id")+1]
        runs.append(rid)
        assert "--pausable" in args
        folder = agent_answer.web_run_folder(rid)
        path = folder / "checkpoint.json"
        if "--resume-digest" in args:
            assert not agent_answer.pause_signal(rid).exists()
            assert args[args.index("--resume-digest")+1] == sha256(path.read_bytes()).hexdigest()
            if finish_action == "retry_start" and len(runs) == 2:
                raise OSError("worker could not start")
            path.unlink()
            if finish_action == "failed_after_restore":
                return 1, ""
            entered.set()
            assert release.wait(5)
            state = dict(run_id=rid, status="completed", answer="恢复后的回答", model_calls=[], tool_calls=[])
        else:
            folder.mkdir(parents=True)
            entered.set()
            assert release.wait(5)
            assert agent_answer.pause_signal(rid).exists()
            state = dict(run_id=rid, question=json.loads(payload)["question"], status="paused")
            frame = Snapshot(version=1, stage="collect", runtime="test", ledger="test", remaining=30.,
                             messages=[dict(role="user", content="private checkpoint")], workflow=None,
                             state=state, research={}, accounting={}, pending=None)
            path.write_text(frame.model_dump_json(), encoding="utf8")
        (folder / "state.json").write_text(json.dumps(state), encoding="utf8")
        return 0, ""

    monkeypatch.setattr(agent_answer, "run_tracked_worker", worker)
    client = client_for(config)
    base = "/api/v1/literature"
    turn = client.post(base+"/ask", json={"question": "暂停后继续"}).json()
    assert turn["can_pause"] and entered.wait(2)
    record_id = turn["id"]
    url = base + "/history/" + record_id
    assert client.post(url + "/pause", headers={"origin": "https://bad.example"}).status_code == 403
    for _ in range(2):
        assert client.post(url+"/pause").json()["pausing"]
    release.set()
    paused = finished(client, record_id)
    assert paused["status"] == "paused"
    assert "pause_digest" not in paused and "private checkpoint" not in str(paused)
    _clients.pop().__exit__(None, None, None)
    client = client_for(config)
    assert client.get(url).json()["status"] == "paused"
    assert client.post(base+"/ask", json={"conversation_id": turn["conversation_id"],
                                         "question": "一条追问"}).status_code == 409
    path = agent_answer.web_run_folder(runs[0])/"checkpoint.json"
    if finish_action == "cancel":
        path.write_text("{}", encoding="utf8")
        assert client.post(url+"/resume").status_code == 409
        assert client.post(url+"/cancel").json()["status"] == "cancelled"
        assert len(runs) == 1
    elif finish_action == "failed_after_restore":
        client.post(url+"/resume")
        assert finished(client, record_id)["status"] == "failed"
    else:
        if finish_action == "retry_start":
            original = path.read_bytes()
            client.post(url+"/resume")
            retry = finished(client, record_id)
            assert retry["status"] == "paused" and retry["reason_code"] == "resume_start_failed"
            assert path.read_bytes() == original
        entered.clear()
        release.clear()
        assert client.post(url+"/resume").status_code == 202
        assert entered.wait(2)
        assert client.post(url+"/resume").status_code == 202
        release.set()
        done = finished(client, record_id)
        assert done["status"] == "answered", done
        assert done["latency_ms"] >= paused["latency_ms"]
        assert runs == [runs[0]] * (3 if finish_action == "retry_start" else 2)
    assert client.post(url+"/resume").status_code == 409
    assert not path.exists()
