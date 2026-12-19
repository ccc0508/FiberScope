"""Adapt the evaluated agent run to the website/history answer contract."""
from contextlib import contextmanager
from contextvars import ContextVar
import json
from hashlib import sha256
import os
import re
import signal
import subprocess
import sys
from pathlib import Path
from time import perf_counter
from uuid import uuid4
from fastapi import HTTPException

ROOT=Path(__file__).resolve().parents[2]
AGENT_HARD_TIMEOUT_GRACE_SECONDS = 30
_ENV_ALLOWLIST = frozenset({
    'PATH', 'SYSTEMROOT', 'WINDIR', 'COMSPEC', 'PATHEXT',
    'TEMP', 'TMP', 'TMPDIR',
    'HOME', 'USERPROFILE', 'HOMEDRIVE', 'HOMEPATH',
    'LANG', 'LC_ALL', 'LC_CTYPE', 'TZ',
    'NUMBER_OF_PROCESSORS', 'PROCESSOR_ARCHITECTURE', 'OS',
    'SSL_CERT_FILE', 'SSL_CERT_DIR', 'REQUESTS_CA_BUNDLE', 'CURL_CA_BUNDLE',
    'HTTP_PROXY', 'HTTPS_PROXY', 'NO_PROXY', 'ALL_PROXY',
    'http_proxy', 'https_proxy', 'no_proxy', 'all_proxy',
    'PGHOST', 'PGPORT', 'PGDATABASE', 'PGUSER', 'PGPASSWORD',
})
_ENV_ALLOWLIST_UPPER = frozenset(k.upper() for k in _ENV_ALLOWLIST)
_ENV_PREFIXES = ('RAG_', 'LANGFUSE_')
_PROCESS_TRACKER: ContextVar = ContextVar('agent_process_tracker', default=None)
_RESUME: ContextVar = ContextVar('agent_resume', default=None)
_CURRENT_RUN_ID: ContextVar = ContextVar('agent_run_id', default=None)
_CONVERSATION_HISTORY: ContextVar = ContextVar('agent_conversation_history', default=None)


def agent_subprocess_env(trace_context=None):
    """Build an explicit allowlisted environment for isolated (-I) agent subprocesses."""
    env = {}
    is_windows = os.name == 'nt'
    for key, value in os.environ.items():
        probe = key.upper() if is_windows else key
        allowed = (probe in _ENV_ALLOWLIST_UPPER if is_windows else key in _ENV_ALLOWLIST)
        if allowed or any(probe.startswith(prefix) for prefix in _ENV_PREFIXES):
            env[key] = value
    env['ANONYMIZED_TELEMETRY'] = 'False'
    if trace_context:
        env['FIBERSCOPE_TRACE_CONTEXT'] = json.dumps(trace_context)
    return env


def terminate_process_tree(proc):
    """Best-effort termination of a subprocess and all of its descendants."""
    if proc is None:
        return
    try:
        if proc.poll() is not None:
            return
    except OSError:
        return
    pid = getattr(proc, 'pid', None)
    if os.name == 'nt':
        if isinstance(pid, int) and pid > 0:
            try:
                subprocess.run(
                    ['taskkill', '/PID', str(pid), '/T', '/F'],
                    capture_output=True,
                    timeout=10,
                    creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
                )
            except (OSError, subprocess.SubprocessError):
                pass
        try:
            if proc.poll() is None:
                proc.kill()
        except OSError:
            pass
    else:
        if isinstance(pid, int) and pid > 0:
            try:
                os.killpg(pid, signal.SIGTERM)
            except OSError:
                try:
                    proc.terminate()
                except OSError:
                    pass
        else:
            try:
                proc.terminate()
            except OSError:
                pass
        try:
            proc.wait(timeout=2)
            return
        except (subprocess.TimeoutExpired, OSError):
            pass
        if isinstance(pid, int) and pid > 0:
            try:
                os.killpg(pid, signal.SIGKILL)
            except OSError:
                try:
                    proc.kill()
                except OSError:
                    pass
        try:
            if proc.poll() is None:
                proc.kill()
        except OSError:
            pass


def _reap_process(proc):
    try:
        proc.communicate(timeout=5)
    except (subprocess.TimeoutExpired, OSError, ValueError):
        for stream in (getattr(proc, 'stdin', None), getattr(proc, 'stdout', None), getattr(proc, 'stderr', None)):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass
        try:
            proc.wait(timeout=1)
        except (subprocess.TimeoutExpired, OSError):
            pass


def run_tracked_worker(args, env, payload, hard_timeout):
    try:
        proc = subprocess.Popen(
            args,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding='utf-8',
            start_new_session=os.name != 'nt',
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
        )
    except OSError:
        raise HTTPException(503, '文献问答服务暂不可用，请稍后重试。') from None
    tracker = _PROCESS_TRACKER.get()
    registered = False
    try:
        if tracker is not None:
            tracker[0](proc)
            registered = True
        stdout, _ = proc.communicate(input=payload, timeout=hard_timeout)
    except subprocess.TimeoutExpired:
        terminate_process_tree(proc)
        _reap_process(proc)
        raise HTTPException(504, '文献问答耗时过长，请稍后重试或缩短问题。') from None
    except BaseException:
        terminate_process_tree(proc)
        _reap_process(proc)
        raise
    finally:
        if registered and tracker is not None:
            tracker[1](proc)
        if proc.poll() is None:
            terminate_process_tree(proc)
            _reap_process(proc)
    return proc.returncode, stdout


@contextmanager
def track_agent_processes(register, unregister):
    token = _PROCESS_TRACKER.set((register, unregister))
    try:
        yield
    finally:
        _PROCESS_TRACKER.reset(token)


@contextmanager
def bind_agent_run_id(run_id, resume_digest=None):
    continuation = _RESUME.set(resume_digest)
    token = _CURRENT_RUN_ID.set(run_id)
    try:
        yield
    finally:
        _CURRENT_RUN_ID.reset(token)
        _RESUME.reset(continuation)


@contextmanager
def bind_conversation_history(history):
    token = _CONVERSATION_HISTORY.set(list(history) if history else None)
    try:
        yield
    finally:
        _CONVERSATION_HISTORY.reset(token)


def adapt_run(state, evidence, trace, elapsed_ms):
    from literature_rag.application.citation_policy import CITABLE_KINDS, invalid_references
    # Last boundary: validate against the persisted ledger, not only model-facing
    # tool outputs. Never silently drop unresolved refs from the citation list.
    invalid=invalid_references(state.get('answer',''),
        {e['ref'] for e in evidence if e['kind'] in CITABLE_KINDS})
    if invalid:
        state=dict(state,answer='',status='failed',stop_reason='invalid_citations',
            citation_boundary_failure=dict(invalid_refs=invalid,rejected_answer=state.get('answer','')))
    used=set(re.findall(r'\[\d+\]', state.get('answer','')))
    citations=[]; snapshots=[]
    for e in evidence:
        c=e['content'];kind=e['kind']
        if kind=='source_text':
            parts=c.get('sources',[])
            # Section-read offsets are chunk-relative for a single source.
            if (len(parts) == 1 and parts[0]['text'] == c['text']
                    and 'start_char' in c and 'end_char' in c):
                parts = [dict(parts[0], start_char=c['start_char'], end_char=c['end_char'])]
            row=dict(ref=e['ref'],kind=kind,document_id=c['document_id'],filename=c['filename'],
                page_start=c['page_start'],page_end=c['page_end'],chunk_id=parts[0]['chunk_id'] if parts else '',
                excerpt=c['text'],text=c['text'],source_chunks=parts,visual_assets=c.get('images',[]),document_hash=c.get('document_hash'))
        elif kind=='source_image':
            a=c['asset']
            row=dict(ref=e['ref'],kind=kind,document_id=a['document_id'],filename=a['label'],
                page_start=a['page'],page_end=a['page'],chunk_id=a['parent_chunk_id'],excerpt='模型查看的原PDF图片：'+a['label'],visual_assets=[a],
                document_hash=c.get('document_hash'))
        elif kind=='experiment_query':
            row=dict(ref=e['ref'],kind=kind,document_id='',filename='实验数据库查询 · '+c['view'],
                page_start=0,page_end=0,chunk_id='',excerpt=json.dumps(c,ensure_ascii=False,indent=2))
        elif kind=='calculation':
            row=dict(ref=e['ref'],kind=kind,document_id='',filename='计算结果（非论文原文）',page_start=0,page_end=0,chunk_id='',
                excerpt=f"初值：{c['initial']}；终值：{c['final']}；单位：{c['unit']}；差值：{c['difference']}；相对变化：{c.get('relative_change_percent')}%。公式：{c['formula']}",source_refs=c.get('source_refs',[]))
        else:continue
        snapshots.append(row)
        if e['ref'] in used:citations.append(row)
    completed=state.get('status')=='completed' and bool(state.get('answer','').strip())
    review_status=state.get('review_status')
    review_summary={}
    if review_status!='disabled':
        review_summary['review_summary']=dict(
            status=review_status if review_status in ('not_required','completed') else 'incomplete',
            notice='本次为直接答复或澄清。' if review_status=='not_required' else '已完成答案复核；复核不保证所有陈述正确。' if review_status=='completed' else '答案复核未完成，请核对引用原文。',
            unresolved=[],supplement_rounds=0,review_rounds=int(review_status=='completed'))
    stop_reason = state.get('stop_reason')
    specific_errors = {'invalid_citations', 'missing_literature_citations', 'invalid_research_output',
                       'initial_decision_format_failed'}
    if stop_reason == 'hard_deadline':
        reason_code = 'timeout'
        error_status = 504
    elif stop_reason in specific_errors:
        reason_code = stop_reason
        error_status = 503
    else:
        reason_code = 'agent_incomplete'
        error_status = 503
    return dict(status='answered' if completed else 'failed',answer=state.get('answer',''),citations=citations,
        latency_ms=elapsed_ms,reason_code=None if completed else reason_code,
        **({} if completed else dict(error_status=error_status)),
        configuration=dict(pipeline_version=state.get('pipeline_version','agentic-rag-directory-v1'),model=state.get('model'),budget=state.get('budget'),directory_policy=state.get('directory_policy')),
        generation_calls=state.get('model_calls',[]),retrieved_evidence=snapshots,claims=[],
        agent_run=state,agent_tool_trace=trace,agent_evidence=evidence,**review_summary)


def web_run_folder(rid):
    if not rid or not re.fullmatch('web-[0-9a-f]{32}', rid):
        raise ValueError('Invalid web run ID')
    return ROOT / '.rag-data/agent-runs' / rid


def pause_signal(rid):
    folder = web_run_folder(rid)
    return folder.parent / (folder.name + '.pause')


def run_agent_answer(config, question, *, run_id=None, first_round_only=False, conversation_history=None):
    rid=run_id or _CURRENT_RUN_ID.get() or ('web-'+uuid4().hex)
    history = conversation_history if conversation_history is not None else _CONVERSATION_HISTORY.get()
    specialists=getattr(config,'agent_architecture','single')=='specialists'
    seconds=min(360 if specialists else 240,config.timeout_seconds-10)
    if seconds<30:raise HTTPException(503,'Agent问答超时配置至少需要40秒。')
    hard_timeout = seconds + AGENT_HARD_TIMEOUT_GRACE_SECONDS
    start=perf_counter()
    from .qa_tracing import step, context
    with step('qa.agent_process', run_id=rid):
        env = agent_subprocess_env(context())
        if getattr(config, 'intake_enabled', False) and config.catalog_path.is_file():
            env['FIBERSCOPE_PAPER_CATALOG'] = str(config.catalog_path)
        args = [
            sys.executable, '-I', '-X', 'utf8',
            str(ROOT / 'backend/agent_runner.py'),
            '--question-stdin',
            '--library', str(config.library_root),
            '--run-id', rid,
            '--seconds', str(seconds),
            '--architecture', getattr(config, 'agent_architecture', 'single'),
            '--max-model-calls', '20' if specialists else '10',
        ]
        resume = _RESUME.get()
        if first_round_only:
            args.append('--first-round-only')
        elif not specialists and _CURRENT_RUN_ID.get() == rid:
            args.extend(['--pausable', '--recovery-db', str(config.root / 'qa_history.sqlite3')])
            if resume:
                args.extend(['--resume-digest', resume])
        payload_body = {'question': question}
        if history:
            payload_body['history'] = history
        payload = json.dumps(payload_body, ensure_ascii=False)
        returncode, _ = run_tracked_worker(args, env, payload, hard_timeout)
    folder=ROOT/'.rag-data/agent-runs'/rid
    if returncode == 124:
        raise HTTPException(504, '文献问答超时。')
    if returncode == 78 and resume:
        return dict(status='paused', pause_digest=resume, reason_code='resume_incompatible')
    if returncode or not (folder/'state.json').is_file():
        raise HTTPException(503,'文献问答服务暂不可用，请稍后重试。')
    with step('qa.read_agent_state', run_id=rid):
        state=json.loads((folder/'state.json').read_text('utf-8'))
    if state.get('status') == 'handoff':
        raise HTTPException(503, '问答进度已保存，等待服务重启。')
    if state.get('status') == 'paused':
        return dict(status='paused', pause_digest=sha256((folder/'checkpoint.json').read_bytes()).hexdigest(),
                    reason_code='user_paused')
    if first_round_only:
        return dict(agent_run=state, agent_tool_trace=[], agent_evidence=[])
    return adapt_saved_run(state, rid, round((perf_counter()-start)*1000))


def adapt_saved_run(state, rid, elapsed_ms):
    from .qa_tracing import step
    from literature_rag.application.tools import ToolTraceStore
    store=ToolTraceStore(ROOT/'.rag-data/tool-traces.sqlite3')
    with step('qa.adapt_answer', run_id=rid):
        return adapt_run(state,store.evidence(rid),store.read(rid),elapsed_ms)
