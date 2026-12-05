from app.agent_answer import adapt_run
from app import literature, agent_answer


def test_default_website_routes_to_agent(monkeypatch):
    config=literature.LiteratureSettings(_env_file=None)
    assert config.engine=='agent' and config.timeout_seconds==370
    monkeypatch.setattr(agent_answer,'run_agent_answer',lambda c,q:dict(answer=q,engine=c.engine))
    assert literature.run_answer(config,'测试')['engine']=='agent'


def test_agent_citation_identity_and_calculation():
    state=dict(status='completed',answer='原文[7]，计算[12]，图片[15]',review_status='completed')
    text=dict(document_id='doc',filename='paper.pdf',page_start=2,page_end=3,text='original',start_char=20,end_char=28,sources=[dict(chunk_id='c',text='original',page_start=2,page_end=3)])
    calc=dict(initial='40',final='50',unit='Nm/g',difference='10',relative_change_percent='25',formula='(final-initial)/initial*100')
    asset=dict(document_id='doc',label='Fig.1',page=3,parent_chunk_id='c')
    evidence=[dict(ref='[7]',kind='source_text',content=text),dict(ref='[12]',kind='calculation',content=calc),dict(ref='[15]',kind='source_image',content=dict(asset=asset)),dict(ref='[16]',kind='source_text',content=text)]
    r=adapt_run(state,evidence,[],12)
    assert [c['ref'] for c in r['citations']]==['[7]','[12]','[15]']
    assert r['citations'][0]['source_chunks'] == [dict(text['sources'][0], start_char=20, end_char=28)]
    assert r['citations'][1]['document_id']=='' and r['citations'][1]['kind']=='calculation'
    assert r['citations'][2]['visual_assets']==[asset]
    assert len(r['retrieved_evidence'])==4 and r['agent_evidence']==evidence
    assert r['review_summary']['status']=='completed'


def test_incomplete_run_not_reported_success():
    r=adapt_run(dict(status='partial',answer='draft',review_status='failed'),[],[],1)
    assert r['status']=='failed' and r['review_summary']['status']=='incomplete'


def test_disabled_review_is_not_shown_as_incomplete():
    state=dict(status='completed',answer='研究结果。',review_status='disabled')
    result=adapt_run(state,[],[],1)
    assert result['status']=='answered'
    assert 'review_summary' not in result


def test_specialist_route_direct_is_not_falsely_marked_reviewed():
    r=adapt_run(dict(status='completed',answer='你好',review_status='not_required',pipeline_version='specialists-v1'),[],[],1)
    assert r['status']=='answered' and r['review_summary']['status']=='not_required'
    assert r['configuration']['pipeline_version']=='specialists-v1'


def test_architecture_switch_is_explicit():
    assert literature.LiteratureSettings(_env_file=None).agent_architecture=='single'
    assert literature.LiteratureSettings(_env_file=None,agent_architecture='specialists').agent_architecture=='specialists'


def test_hard_deadline_maps_to_504_timeout():
    r = adapt_run(dict(status='partial', answer='draft', stop_reason='hard_deadline', review_status='incomplete'), [], [], 50)
    assert r['status'] == 'failed'
    assert r['reason_code'] == 'timeout'
    assert r['error_status'] == 504


def test_run_agent_answer_uses_isolated_stdin_and_allowlisted_env(monkeypatch, tmp_path):
    import json
    import subprocess
    import sys

    monkeypatch.setenv('UNRELATED_TOP_SECRET', 'should-not-leak')
    monkeypatch.setenv('RAG_LLM_MODEL', 'allowed-model')
    captured = {}

    class FakeProc:
        pid = 0
        returncode = 0

        def __init__(self, args, **kwargs):
            captured['args'] = args
            captured['env'] = kwargs['env']
            captured['kwargs'] = kwargs

        def poll(self):
            return self.returncode

        def communicate(self, input=None, timeout=None):
            captured['stdin'] = input
            captured['timeout'] = timeout
            run_id = captured['args'][captured['args'].index('--run-id') + 1]
            folder = tmp_path / '.rag-data/agent-runs' / run_id
            folder.mkdir(parents=True, exist_ok=True)
            (folder / 'state.json').write_text(json.dumps({
                'status': 'completed', 'answer': '回答完成', 'review_status': 'disabled',
            }), encoding='utf-8')
            return '{}', ''

    monkeypatch.setattr(agent_answer, 'ROOT', tmp_path)
    monkeypatch.setattr(subprocess, 'Popen', FakeProc)
    config = literature.LiteratureSettings(_env_file=None, data_dir=tmp_path, timeout_seconds=90)
    question = '- 纤维长度和打浆度的关系是什么？'
    result = agent_answer.run_agent_answer(config, question, run_id='test-dash-run')
    assert result['status'] == 'answered'
    assert captured['args'][:4] == [sys.executable, '-I', '-X', 'utf8']
    assert captured['args'][4].replace('\\', '/').endswith('/backend/agent_runner.py')
    assert '--question-stdin' in captured['args']
    assert '--question' not in captured['args']
    assert question not in captured['args']
    assert json.loads(captured['stdin']) == {'question': question}
    assert captured['timeout'] == 80 + agent_answer.AGENT_HARD_TIMEOUT_GRACE_SECONDS
    assert 'UNRELATED_TOP_SECRET' not in captured['env']
    assert captured['env']['RAG_LLM_MODEL'] == 'allowed-model'


def test_run_agent_answer_outer_hard_timeout_kills_process_tree_and_raises_504(monkeypatch, tmp_path):
    import subprocess
    import pytest
    from fastapi import HTTPException

    terminated = []

    class HangingProc:
        pid = 123456
        returncode = None

        def __init__(self, *args, **kwargs):
            self._alive = True

        def poll(self):
            return None if self._alive else -9

        def communicate(self, input=None, timeout=None):
            if timeout is not None and self._alive:
                raise subprocess.TimeoutExpired('agent', timeout)
            return '', ''

        def wait(self, timeout=None):
            return -9

    def fake_terminate(proc):
        terminated.append(proc.pid)
        proc._alive = False

    monkeypatch.setattr(agent_answer, 'ROOT', tmp_path)
    monkeypatch.setattr(agent_answer, 'terminate_process_tree', fake_terminate)
    monkeypatch.setattr(subprocess, 'Popen', HangingProc)
    config = literature.LiteratureSettings(_env_file=None, data_dir=tmp_path, timeout_seconds=90)
    with pytest.raises(HTTPException) as exc:
        agent_answer.run_agent_answer(config, 'timeout test', run_id='timeout-run')
    assert exc.value.status_code == 504
    assert terminated == [123456]


def test_run_literature_agent_cli_parses_dash_question_via_stdin(monkeypatch, tmp_path):
    import io
    import json
    import subprocess
    import sys
    import agent_runner as cli

    captured = {}

    class FakeChild:
        pid = 0
        returncode = 0

        def __init__(self, args, **kwargs):
            captured['args'] = args

        def poll(self):
            return 0

        def communicate(self, input=None, timeout=None):
            captured['child_stdin'] = input
            return b'{"status":"completed"}', b''

    monkeypatch.setattr(cli, 'ROOT', tmp_path)
    monkeypatch.setattr(subprocess, 'Popen', FakeChild)
    dash_question = '--not-an-option 纤维长度变化'
    monkeypatch.setattr(sys, 'stdin', io.StringIO(json.dumps({'question': dash_question})))
    monkeypatch.setattr(sys, 'argv', [
        'agent_runner.py', '--question-stdin', '--library', str(tmp_path), '--run-id', 'dash_stdin_test',
    ])
    cli.main()
    assert captured['args'][:4] == [sys.executable, '-I', '-X', 'utf8']
    assert captured['args'][4].replace('\\', '/').endswith('/backend/agent_runner.py')
    assert '--question-stdin' in captured['args']
    assert '--parent-pid' in captured['args']
    assert '--question' not in captured['args']
    assert json.loads(captured['child_stdin'].decode('utf-8')) == {'question': dash_question}


def test_terminate_process_tree_posix_sends_sigterm_then_escalates_sigkill(monkeypatch):
    import os
    import signal
    import subprocess

    sent = []
    fake_sigkill = getattr(signal, 'SIGKILL', 9)
    monkeypatch.setattr(agent_answer.os, 'name', 'posix')
    monkeypatch.setattr(agent_answer.signal, 'SIGKILL', fake_sigkill, raising=False)
    monkeypatch.setattr(agent_answer.os, 'killpg', lambda pid, sig: sent.append((pid, sig)), raising=False)

    # Case 1: graceful exit on SIGTERM avoids SIGKILL.
    class GracefulProc:
        pid = 4242

        def poll(self):
            return None

        def wait(self, timeout=None):
            assert timeout == 2
            return 0

        def kill(self):
            sent.append(('kill', self.pid))

    agent_answer.terminate_process_tree(GracefulProc())
    assert sent == [(4242, signal.SIGTERM)]

    # Case 2: stubborn process escalates to SIGKILL after wait timeout.
    sent.clear()

    class StubbornProc:
        pid = 5353

        def poll(self):
            return None

        def wait(self, timeout=None):
            raise subprocess.TimeoutExpired('agent', timeout)

        def kill(self):
            sent.append(('kill', self.pid))

    agent_answer.terminate_process_tree(StubbornProc())
    assert sent[:2] == [(5353, signal.SIGTERM), (5353, fake_sigkill)]

    # Case 3: killpg raises ProcessLookupError (e.g. proc is not a pgrp leader) -> falls back to proc.terminate/kill.
    actions = []

    def missing_pgrp(pid, sig):
        raise ProcessLookupError(pid, sig)

    monkeypatch.setattr(agent_answer.os, 'killpg', missing_pgrp, raising=False)

    class NonLeaderProc:
        pid = 6464

        def poll(self):
            return None

        def terminate(self):
            actions.append(('terminate', self.pid))

        def wait(self, timeout=None):
            raise subprocess.TimeoutExpired('agent', timeout)

        def kill(self):
            actions.append(('kill', self.pid))

    agent_answer.terminate_process_tree(NonLeaderProc())
    assert actions == [('terminate', 6464), ('kill', 6464), ('kill', 6464)] or actions[:2] == [('terminate', 6464), ('kill', 6464)]


def test_run_literature_agent_propagates_termination_signal_to_child_tree(monkeypatch, tmp_path):
    import io
    import json
    import signal
    import subprocess
    import sys
    import pytest
    import agent_runner as cli

    killed = []
    registered = {}
    original_term = signal.getsignal(signal.SIGTERM)

    def fake_signal(sig, handler):
        registered[sig] = handler
        return original_term

    class RunningChild:
        pid = 7788
        returncode = None

        def __init__(self, args, **kwargs):
            self._alive = True

        def poll(self):
            return None if self._alive else -9

        def communicate(self, input=None, timeout=None):
            # Simulate SIGTERM arriving while parent waits on child.
            if self._alive:
                registered[signal.SIGTERM](signal.SIGTERM, None)
            return b'', b''

    def fake_kill_tree(proc):
        killed.append(proc.pid)
        proc._alive = False

    monkeypatch.setattr(cli, 'ROOT', tmp_path)
    monkeypatch.setattr(cli, '_kill_child_tree', fake_kill_tree)
    monkeypatch.setattr(cli.signal, 'signal', fake_signal)
    monkeypatch.setattr(subprocess, 'Popen', RunningChild)
    monkeypatch.setattr(sys, 'stdin', io.StringIO(json.dumps({'question': 'signal propagation'})))
    monkeypatch.setattr(sys, 'argv', [
        'agent_runner.py', '--question-stdin', '--library', str(tmp_path), '--run-id', 'sigterm_prop_test',
    ])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 128 + signal.SIGTERM
    assert killed == [7788]


def test_linux_pdeathsig_registers_prctl_and_guards_parent_race(monkeypatch):
    import signal
    from types import SimpleNamespace
    import agent_runner as cli

    prctl_calls = []
    self_kills = []

    class FakeLibc:
        def prctl(self, option, sig):
            prctl_calls.append((option, sig))
            return 0

    import ctypes
    monkeypatch.setattr(cli.sys, 'platform', 'linux')
    monkeypatch.setattr(ctypes, 'CDLL', lambda name, use_errno=True: FakeLibc())
    monkeypatch.setattr(cli.os, 'getppid', lambda: 1)
    monkeypatch.setattr(cli.os, 'getpid', lambda: 999)
    monkeypatch.setattr(cli.os, 'kill', lambda pid, sig: self_kills.append((pid, sig)))

    assert cli._set_linux_pdeathsig(parent_pid=500, sig=signal.SIGTERM) is True
    assert prctl_calls == [(1, signal.SIGTERM)]
    assert self_kills == [(999, signal.SIGTERM)]


def test_scripts_compatibility_shims_reexport_migrated_backend_modules():
    import importlib
    import importlib.util
    import sys
    from pathlib import Path
    import agent_runner
    from eval_runtime import (
        evaluation_groups,
        evaluation_web_grade,
        grade_agent_eightpapers_20261105,
        judge_qa_jev,
        report_regression_baseline_20261106,
    )

    root = Path(__file__).resolve().parents[2]
    assert importlib.import_module('scripts.run_literature_agent') is agent_runner
    expected = {
        'evaluation_web_grade': evaluation_web_grade,
        'grade_agent_eightpapers_20261105': grade_agent_eightpapers_20261105,
        'report_regression_baseline_20261106': report_regression_baseline_20261106,
        'judge_qa_jev': judge_qa_jev,
        'evaluation_groups': evaluation_groups,
    }
    for name, target in expected.items():
        assert importlib.import_module(f'scripts.{name}') is target
        spec = importlib.util.spec_from_file_location(f'_shim_check_{name}', root / 'scripts' / f'{name}.py')
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        assert sys.modules.pop(f'_shim_check_{name}') is target
        assert hasattr(mod, 'main')
