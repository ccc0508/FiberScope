"""Crash windows for the web worker. All providers are offline."""
from hashlib import sha256
import json
from threading import Event
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from app import agent_answer, literature
from app.qa_history import HistoryStore
from literature_rag.application.agent_checkpoint import Snapshot
from literature_rag.application.agent_recovery import RecoveryJournal, execution_lock


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setattr(agent_answer, 'ROOT', tmp_path)
    config = literature.LiteratureSettings(_env_file=None, enabled=True, engine='agent',
                                            agent_architecture='single', data_dir=tmp_path)
    store = HistoryStore(tmp_path / 'qa_history.sqlite3')
    store.initialize()
    owner, _ = store.session(None)
    rid = 'web-' + uuid4().hex
    row = store.create(owner, str(uuid4()), '什么是打浆度？', {}, run_id=rid)
    folder = agent_answer.web_run_folder(rid)
    folder.mkdir(parents=True)
    journal = RecoveryJournal(store.path, rid)
    journal.begin(None)
    frame = Snapshot(version=1, stage='collect', runtime='fixture', ledger='fixture', remaining=78.,
                     messages=[], workflow=None, state=dict(run_id=rid, question=row['question']),
                     research={}, accounting={}, pending=None)
    path = folder / 'checkpoint.json'
    path.write_text(frame.model_dump_json(), encoding='utf8')
    journal.mark('ready', path)
    return config, store, row, journal, path


@pytest.mark.parametrize('phase', ['ready', 'model', 'tools', 'finished', 'paused', 'cancelled',
                                   'tampered', 'limit', 'pending_pause', 'bad_final'])
def test_recovery_is_automatic_and_bounded(setup, monkeypatch, phase):
    config, store, row, journal, path = setup
    rid, record_id = journal.run_id, row['id']
    digest = sha256(path.read_bytes()).hexdigest()
    if phase in ('model', 'tools'):
        journal.mark(phase)
    elif phase == 'cancelled':
        store.request_cancel(rid)
    elif phase == 'limit':
        assert journal.claim(digest)
        journal.mark('ready', path)
    elif phase == 'paused':
        journal.mark('paused', path)
    elif phase == 'pending_pause':
        agent_answer.pause_signal(rid).touch()
    elif phase == 'tampered':
        path.write_text('{}')
    elif phase in ('finished', 'bad_final'):
        result = path.parent / 'state.json'
        result.write_text(json.dumps(dict(run_id=rid, question=row['question'], status='completed',
                                         answer='已保存的答案', model_calls=[], tool_calls=[])), encoding='utf8')
        journal.mark('finished', result)
        if phase == 'bad_final':
            result.write_text('{}')

    calls = []
    def run(*args):
        calls.append((agent_answer._CURRENT_RUN_ID.get(), agent_answer._RESUME.get()))
        return dict(status='answered', answer='从检查点恢复', citations=[])
    monkeypatch.setattr(literature, 'run_answer', run)
    app = FastAPI()
    app.include_router(literature.router(config))
    with TestClient(app):
        # No GET, browser or resubmission is required to start recovery.
        for _ in range(200):
            record = store.get('', record_id)
            if record['status'] != 'processing':
                break
            Event().wait(.01)
        assert calls == ([(rid, digest)] if phase == 'ready' else [])
        if phase in ('finished', 'ready'):
            assert record['status'] == 'answered'
            assert record['result']['answer'] == ('已保存的答案' if phase == 'finished' else '从检查点恢复')
        elif phase in ('paused', 'pending_pause', 'limit'):
            assert record['status'] == 'paused'
            assert path.is_file()
        elif phase == 'cancelled':
            assert record['status'] == 'cancelled'
            assert not path.exists()
        else:
            assert record['status'] == 'interrupted'
            assert record['reason_code'] == ('recovery_uncertain' if phase in ('tools', 'model') else 'recovery_invalid')
        assert journal.read() is None
        assert 'pause_digest' not in record


def test_surviving_worker_finishes_without_second_dispatch(setup, monkeypatch):
    from datetime import datetime
    import literature_rag.application.agent_recovery as journal_module
    config, store, row, journal, path = setup
    clock = [30.]
    monkeypatch.setattr(literature, 'perf_counter', lambda: clock[0])
    monkeypatch.setattr(journal_module, 'time', lambda: datetime.fromisoformat(row['created_at']).timestamp() + clock[0])
    journal.mark('model')
    calls = []
    monkeypatch.setattr(literature, 'run_answer', lambda *_: calls.append('duplicate'))
    runner = literature.QuestionRunner(config)
    try:
        with execution_lock(path.parent):
            runner.ensure()
            job = runner.active
            assert not job.finished.wait(.3)
            clock[0] = 40.
            result = path.parent / 'state.json'
            result.write_text(json.dumps(dict(run_id=journal.run_id, question=row['question'],
                                              status='completed', answer='原任务完成')), encoding='utf8')
            journal.mark('finished', result)
        assert job.finished.wait(3)
        assert store.get('', row['id'])['status'] == 'answered'
        assert not calls
        assert store.get('', row['id'])['latency_ms'] == 40000
    finally:
        runner.close()


@pytest.mark.parametrize('phase', ['finished', 'model', 'tools', 'ready'])
def test_timeout_after_commit(setup, monkeypatch, phase):
    config, store, row, journal, path = setup
    runner = literature.QuestionRunner(config)
    calls = []
    def timeout(*args):
        calls.append(1)
        result = path.parent / 'state.json'
        result.write_text(json.dumps(dict(run_id=journal.run_id, question=row['question'],
                                          status='completed', answer='saved')), encoding='utf8')
        if phase == 'finished':
            journal.mark('finished', result)
        elif phase != 'ready':
            journal.mark(phase)
        raise literature.HTTPException(504, 'timeout')
    monkeypatch.setattr(literature, 'run_answer', timeout)
    runner.active = literature.ActiveQuestion(row['id'], journal.run_id)
    assert runner.slot.acquire(False)
    runner._perform(row['id'], row['question'], {}, literature.perf_counter(), journal.run_id)
    record = store.get('', row['id'])
    assert calls == [1]
    if phase == 'finished':
        assert record['status'] == 'answered'
        assert record['result']['answer'] == 'saved'
    elif phase == 'ready':
        assert record['reason_code'] == 'timeout'
    else:
        assert record['reason_code'] == 'recovery_uncertain'


@pytest.mark.parametrize('committed', [False, True])
def test_crash_before_checkpoint_promotion(setup, monkeypatch, committed):
    from types import SimpleNamespace
    from app.qa_recovery import reconcile
    from literature_rag.application import agent_checkpoint as cp
    config, store, row, journal, path = setup
    original = path.read_bytes()
    control = cp.PauseController(path.parent, {}, lambda _: [], journal=journal)
    monkeypatch.setattr(control, 'runtime', lambda _: 'fixture')
    monkeypatch.setattr(cp, '_research', lambda _: {})
    monkeypatch.setattr(cp, '_accounting', lambda _: {})
    mark = journal.mark
    def crash(*args):
        if committed:
            mark(*args)
        raise SystemExit('simulated crash')
    monkeypatch.setattr(journal, 'mark', crash)
    s = SimpleNamespace(remaining=lambda: 70., run_id=journal.run_id, workflow=None, research=None,
                        state=dict(run_id=journal.run_id, question=row['question']), messages=[])
    with pytest.raises(SystemExit):
        control.boundary(s, 'finalize')
    job = literature.ActiveQuestion(row['id'], journal.run_id)
    assert reconcile(store, job, row['question'], timeout=1) is None
    assert (path.read_bytes() == original) == (not committed)
    assert job.resume_digest == sha256(path.read_bytes()).hexdigest()


@pytest.mark.parametrize('second_crash', [False, True])
def test_live_worker_failure_only_resumes_once(tmp_path, monkeypatch, second_crash):
    monkeypatch.setattr(agent_answer, 'ROOT', tmp_path)
    config = literature.LiteratureSettings(_env_file=None, enabled=True, engine='agent',
                                            agent_architecture='single', data_dir=tmp_path)
    runner = literature.QuestionRunner(config)
    runs = []

    def crash(args, env, payload, timeout):
        rid = args[args.index('--run-id')+1]
        runs.append(rid)
        assert args[args.index('--recovery-db')+1] == str(runner.store.path)
        folder = agent_answer.web_run_folder(rid)
        journal = RecoveryJournal(runner.store.path, rid)
        path = folder / 'checkpoint.json'
        if len(runs) == 1:
            assert '--resume-digest' not in args
            folder.mkdir(parents=True)
            journal.begin(None)
            frame = Snapshot(version=1, stage='finalize', runtime='fixture', ledger='fixture', remaining=60.,
                             messages=[], workflow=None, state=dict(run_id=rid, question=json.loads(payload)['question']),
                             research={}, accounting={}, pending=None)
            path.write_text(frame.model_dump_json(), encoding='utf8')
            journal.mark('ready', path)
            return 95, ''
        assert len(runs) == 2 and runs[0] == rid
        digest = args[args.index('--resume-digest')+1]
        journal.begin(digest)
        journal.mark('ready', path)
        if second_crash:
            return 95, ''
        (folder/'state.json').write_text(json.dumps(dict(status='completed', answer='恢复成功')), encoding='utf8')
        return 0, ''

    monkeypatch.setattr(agent_answer, 'run_tracked_worker', crash)
    runner.ensure()
    try:
        owner, _ = runner.store.session(None)
        from time import perf_counter
        record = runner.submit(owner, literature.Question(question='读取保存的答案'), perf_counter())
        job = runner.active
        if job:
            assert job.finished.wait(4)
        actual = runner.store.get(owner, record['id'])
        assert len(runs) == 2
        if second_crash:
            assert actual['status'] == 'paused'
            assert actual['reason_code'] == 'recovery_limit'
        else:
            assert actual['status'] == 'answered'
            assert actual['result']['answer'] == '恢复成功'
    finally:
        runner.close()


def test_manual_resume_handoff_is_atomic(setup):
    _, store, row, journal, path = setup
    digest = sha256(path.read_bytes()).hexdigest()
    store.pause(row['id'], digest, 125)
    assert store.resume(row['id'], digest)
    # The API died before its child claimed the snapshot.
    assert store.recover(True) == (None, [])
    assert store.get('', row['id'])['status'] == 'paused'
    assert store.paused_run(row['id']) == (journal.run_id, digest)
    assert store.resume(row['id'], digest)
    journal.begin(digest)
    assert journal.read()['phase'] == 'restoring'
    pending, _ = store.recover(True)
    assert pending['id'] == row['id'] and pending['pause_digest'] is None
