"""Opt-in bounded native-tool agent. Keeps the website's existing pipeline unchanged."""
import argparse
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from queue import Empty, Queue
from threading import Condition, Thread
import json
from pathlib import Path
import subprocess
import os
import signal
import sys
from time import monotonic
from uuid import uuid4
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'backend'))
from literature_rag.application.agent_loop import AgentLoop,AgentBudget
from literature_rag.application.agent_checkpoint import InvalidCheckpoint, PauseController, retrieval_identity
from literature_rag.adapters.providers.agent_chat import ChatAgentAdapter
from literature_rag.config import Settings
from literature_rag.application.context import DISCONTINUOUS_SEPARATOR
from literature_rag.application.tool_feedback import executor_failure
from literature_rag.application.tools import (
    MAX_PARALLEL_SEARCHES, QUESTION_WORKER_LIMIT, SHARED_SEARCH_HITS_PER_DOCUMENT, ToolTraceStore,
)
from literature_rag.diagnostics import (
    TOOL_WORKER_ERROR_PREFIX, sanitize_worker_exception_details, worker_exception_details,
)
from literature_rag.stage_trace import StageTrace, stage
from literature_rag.application.paper_directory import load_paper_directory
from literature_rag.state_io import save_state


def _stderr_signatures(stderr):
    stderr = stderr.lower()
    return [name for name, markers in (
        ('memory_allocation', (b'out of memory', b'failed to allocate', b'paging file is too small')),
        ('native_panic', (b'panicked at',)),
        ('python_fatal_error', (b'fatal python error',)),
        ('sqlite_lock', (b'database is locked',)),
    ) if any(marker in stderr for marker in markers)]


def run_tool_worker(body, timeout):
    operation = body.get('tool_call', {}).get('tool', 'assemble_scoped_search')

    def failure(kind, *, code='worker_failed', **details):
        return dict(status='failed', error_code=code,
                    worker_diagnostic=dict(kind=kind, operation=operation, **details))

    if timeout <= 0:
        return failure('deadline_exhausted', code='tool_timeout')
    try:
        result = subprocess.run(
            [sys.executable, '-I', '-X', 'utf8', str(ROOT/'backend/literature_worker.py')],
            input=json.dumps(body, ensure_ascii=False).encode('utf-8'),
            capture_output=True, timeout=timeout, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
        )
    except subprocess.TimeoutExpired as error:
        return failure('timeout', code='tool_timeout', timeout_seconds=timeout,
                       stdout_bytes=len(error.stdout or b''), stderr_bytes=len(error.stderr or b''))
    except OSError as error:
        return failure('process_io_error', exceptions=worker_exception_details(error))

    sizes = dict(stdout_bytes=len(result.stdout), stderr_bytes=len(result.stderr))
    if result.returncode != 0:
        exceptions = []
        prefix = TOOL_WORKER_ERROR_PREFIX.encode('ascii')
        for line in reversed(result.stderr.splitlines()):
            if line.startswith(prefix):
                if len(line) - len(prefix) <= 16_384:
                    try:
                        exceptions = sanitize_worker_exception_details(json.loads(line[len(prefix):]))
                    except (ValueError, RecursionError):
                        pass
                break
        return failure('nonzero_exit', returncode=result.returncode,
                       exceptions=exceptions, stderr_signatures=_stderr_signatures(result.stderr), **sizes)
    try:
        output = json.loads(result.stdout.decode('utf-8'))
    except json.JSONDecodeError as error:
        return failure('invalid_json', message=error.msg, line=error.lineno, column=error.colno, **sizes)
    except UnicodeDecodeError as error:
        return failure('invalid_encoding', byte_offset=error.start, **sizes)
    if not isinstance(output, dict):
        return failure('invalid_response_type', response_type=type(output).__name__, **sizes)
    return output


class _ToolWorker:
    """One lazy request/reply stream. The pool grants exclusive access during a call."""

    def __init__(self, worker_path=None):
        self.path = worker_path or ROOT / 'backend/literature_worker.py'
        self.process = None
        self.stderr_signatures = set()

    def _start(self):
        self.process = subprocess.Popen(
            [sys.executable, '-I', '-X', 'utf8', str(self.path), '--server'],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
        )
        self.stderr_reader = Thread(target=self._drain_stderr, args=(self.process.stderr,), daemon=True)
        self.stderr_reader.start()

    def _drain_stderr(self, pipe):
        # Drain even very large native diagnostics without storing raw provider text.
        tail = b''
        while data := pipe.read1(8192):
            self.stderr_signatures.update(_stderr_signatures(tail + data))
            tail = data[-32:]

    @staticmethod
    def _exchange(proc, payload, responses):
        # Both writes (large shared-search seeds) and reads must respect the deadline.
        try:
            proc.stdin.write(payload)
            proc.stdin.flush()
            responses.put(proc.stdout.readline())
        except (OSError, ValueError) as error:
            responses.put(error)

    def call(self, body, timeout):
        operation = body.get('tool_call', {}).get('tool', 'assemble_scoped_search')

        def failure(kind, *, code='worker_failed', **details):
            return dict(status='failed', error_code=code,
                        worker_diagnostic=dict(kind=kind, operation=operation, **details))

        if timeout <= 0:
            return failure('deadline_exhausted', code='tool_timeout')
        try:
            deadline = monotonic() + timeout
            request_id = uuid4().hex
            payload = json.dumps(dict(request_id=request_id, body=body), ensure_ascii=False).encode('utf-8') + b'\n'
            if self.process is None or self.process.poll() is not None:
                self.close()
                self._start()
            self.stderr_signatures.clear()
            if monotonic() >= deadline:
                return failure('deadline_exhausted', code='tool_timeout')
            responses = Queue(maxsize=1)
            io = Thread(target=self._exchange, args=(self.process, payload, responses), daemon=True)
            io.start()
            try:
                raw = responses.get(timeout=max(0, deadline - monotonic()))
            except Empty:
                self.close(abort=True)
                return failure('timeout', code='tool_timeout', timeout_seconds=timeout)
            if isinstance(raw, Exception):
                raise raw
            if not raw:
                proc = self.process
                self.close(abort=True)
                return failure('worker_exited', returncode=proc.returncode,
                               stderr_signatures=sorted(self.stderr_signatures))
            reply = json.loads(raw)
            if not isinstance(reply, dict) or reply.get('request_id') != request_id:
                self.close(abort=True)
                return failure('invalid_response_id')
            if 'error' in reply:
                return failure('request_error', exceptions=sanitize_worker_exception_details(reply['error']))
            result = reply.get('result')
            if not isinstance(result, dict):
                self.close(abort=True)
                return failure('invalid_response_type')
            return result
        except (OSError, ValueError, RecursionError) as error:
            self.close(abort=True)
            return failure('process_io_error' if isinstance(error, OSError) else 'invalid_response',
                           exceptions=worker_exception_details(error))

    def close(self, *, abort=False):
        proc, self.process = self.process, None
        if proc is None:
            return
        # EOF normally lets the worker release its own resources. On timeout kill
        # before touching buffered stdin, which the exchange thread may still hold.
        try:
            if not abort:
                proc.stdin.close()
                proc.wait(timeout=1)
        except (OSError, subprocess.TimeoutExpired):
            pass
        finally:
            if proc.poll() is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
            proc.wait()
            self.stderr_reader.join()
            for pipe in (proc.stdin, proc.stdout, proc.stderr):
                try:
                    pipe.close()
                except OSError:
                    pass


class QuestionWorkerPool:
    """Bound active processes per question, including SQL and shared context assembly."""

    def __init__(self, run_id, *, max_workers=QUESTION_WORKER_LIMIT, worker_path=None):
        if not 1 <= max_workers <= MAX_PARALLEL_SEARCHES:
            raise ValueError('invalid tool worker limit')
        self.run_id = run_id
        self._condition = Condition()
        self._closed = False
        # Only start a process on first use. Prefer the last returned worker so
        # a sequential question pays for one interpreter, even across tool types.
        self._workers = [_ToolWorker(worker_path) for _ in range(max_workers)]
        self._idle = self._workers.copy()

    def call(self, body, timeout):
        if body.get('run_id') != self.run_id:
            raise ValueError('tool request belongs to another question')
        deadline = monotonic() + timeout
        with self._condition:
            self._condition.wait_for(lambda: self._idle or self._closed, timeout=timeout)
            if self._closed:
                raise RuntimeError('question worker pool closed')
            if not self._idle or monotonic() >= deadline:
                operation = body.get('tool_call', {}).get('tool', 'assemble_scoped_search')
                return dict(status='failed', error_code='tool_timeout',
                            worker_diagnostic=dict(kind='pool_deadline_exhausted', operation=operation))
            worker = self._idle.pop()
        try:
            # A timed-out/crashed worker retires its process. The next caller
            # starts a replacement without replaying a possibly completed request.
            return worker.call(body, deadline - monotonic())
        finally:
            with self._condition:
                self._idle.append(worker)
                self._condition.notify_all()

    def close(self):
        with self._condition:
            self._closed = True
            self._condition.notify_all()
            self._condition.wait_for(lambda: len(self._idle) == len(self._workers))
        for worker in self._workers:
            worker.close()


def finalize_shared_search(records, run_id, timeout, *, assemble, context_limits=None):
    """Select one distinct hit per query in rank order before filling the remaining quota."""
    ranked = [iter(record['candidate_evidence']) for record in records]
    seeds, owners = [], {}
    used_chars = 0
    budget_omissions = set()
    while len(seeds) < SHARED_SEARCH_HITS_PER_DOCUMENT:
        previous_size = len(seeds)
        for owner, candidates in enumerate(ranked):
            for candidate in candidates:
                key = candidate['chunk_id']
                if key in owners:
                    continue
                text = candidate['text']
                chars = len(text) + (len(DISCONTINUOUS_SEPARATOR) if seeds else 0)
                if context_limits and (not text.strip() or len(text) > context_limits[0]
                                       or used_chars + chars > context_limits[1]):
                    budget_omissions.add(key)
                    continue
                owners[key] = {owner}
                seeds.append({**candidate, 'ref': f'[{len(seeds) + 1}]'})
                used_chars += chars
                break
            if len(seeds) == SHARED_SEARCH_HITS_PER_DOCUMENT:
                break
        if len(seeds) == previous_size:
            break

    shared_ids = [s['chunk_id'] for s in seeds]
    call_ids = [record['call_id'] for record in records]
    output = (assemble(seeds, ' '.join(record['input']['query'] for record in records), run_id, timeout)
              if seeds else {})
    result = output.get('result', {})
    if seeds and 'evidence' not in result:
        error = output.get('error_code', 'shared_context_failed')
        for record in records:
            record.update(status='failed', error_code=error)
            if 'worker_diagnostic' in output:
                record['worker_diagnostic'] = output['worker_diagnostic']
            record.pop('result', None)
            record.pop('result_sha256', None)
        return
    # A query that had no distinct hit can reuse its own best-ranked shared hit.
    covered = {owner for group in owners.values() for owner in group}
    for owner, record in enumerate(records):
        if owner not in covered:
            for candidate in record['candidate_evidence']:
                if candidate['chunk_id'] in owners:
                    owners[candidate['chunk_id']].add(owner)
                    break
    evidence_by_owner = defaultdict(list)
    for evidence in result.get('evidence', []):
        # A section can merge several hits, and a linked table can have its own
        # chunk ID. Both retain their original hit IDs.
        source_ids = [evidence['chunk_id'], *evidence.get('seed_chunk_ids', [])]
        for owner in sorted({owner for chunk_id in source_ids for owner in owners.get(chunk_id, ())}):
            evidence_by_owner[owner].append(evidence)
    for owner, record in enumerate(records):
        chosen = [s for s in seeds if owner in owners[s['chunk_id']]]
        with StageTrace() as trace:
            with stage('retrieval.select_seeds', top_k=SHARED_SEARCH_HITS_PER_DOCUMENT,
                       max_seeds_per_document=SHARED_SEARCH_HITS_PER_DOCUMENT, shared_call_ids=call_ids) as event:
                event['selected_ids'] = [s['chunk_id'] for s in chosen]
                event['shared_selected_ids'] = shared_ids
                event['budget_omitted_ids'] = sorted(budget_omissions)
        record['seed_evidence'] = chosen
        record['internal_steps'].extend(trace.records)
        record['diagnostics']['last_context_diagnostics'] = output.get('context_diagnostics', {})
        rank_diagnostics = record['diagnostics'].get('last_rerank_diagnostics') or {}
        if rank_diagnostics:
            selected = {s['chunk_id'] for s in chosen}
            rank_diagnostics['selected_chunk_ids'] = [s['chunk_id'] for s in chosen]
            for item in rank_diagnostics['candidates']:
                item['selected'] = item['chunk_id'] in selected
        if owner == 0:
            record['internal_steps'].extend(output.get('internal_steps', []))
        record['result'].update(result, evidence=evidence_by_owner[owner], shared_search={
            'call_ids': call_ids, 'selected_chunk_ids': shared_ids,
            'notice': 'These same-paper queries share a single evidence pool. Read the other results in this group.',
        })


def execute_parallel_searches(executions, run_id, timeout, *, execute, trace_store,
                              assemble=None, context_limits=None):
    # Each subprocess has its own retriever. Register final evidence in request order.
    deadline = monotonic() + timeout
    document_counts = Counter(request.get('document_id') for request, _ in executions)

    def search(request):
        remaining = deadline - monotonic()
        if remaining <= 0:
            return dict(status='failed', error_code='tool_timeout')
        document = request.get('document_id')
        shared = assemble is not None and document and document_counts[document] > 1
        try:
            return execute(request, run_id, remaining, defer_search_registration=True,
                           **({'rank_search_only': True} if shared else {}))
        except Exception as error:
            return executor_failure(error)

    with ThreadPoolExecutor(max_workers=min(MAX_PARALLEL_SEARCHES, len(executions))) as pool:
        futures = [pool.submit(search, request) for request, _ in executions]
        results = [future.result() for future in futures]
        batches = defaultdict(list)
        for (request, _), result in zip(executions, results, strict=True):
            record = result.get('deferred_search_record')
            document = request.get('document_id')
            if record is not None and assemble is not None and document and document_counts[document] > 1:
                batches[document].append(record)
        assemblies = [(records, pool.submit(finalize_shared_search, records, run_id, deadline - monotonic(),
                                            assemble=assemble, context_limits=context_limits))
                      for records in batches.values()]
        for records, future in assemblies:
            try:
                future.result()
            except Exception as error:
                for record in records:
                    record.update(executor_failure(error))
                    record.pop('result', None)
    for result in results:
        record = result.get('deferred_search_record')
        if record is not None:
            try:
                if record['status'] == 'completed':
                    trace_store.complete(record)
                    result = dict(call_id=record['call_id'], status=record['status'], result=record['result'])
                else:
                    trace_store.save(record)
                    result = {key: record[key] for key in ('call_id', 'status', 'error_code', 'worker_diagnostic')
                              if key in record}
            except Exception as error:
                result = executor_failure(error)
        yield result


def _kill_child_tree(proc):
    if proc is None:
        return
    try:
        if proc.poll() is not None:
            return
    except OSError:
        return
    if os.name == 'nt':
        try:
            subprocess.run(
                ['taskkill', '/PID', str(proc.pid), '/T', '/F'],
                capture_output=True,
                timeout=10,
                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
            )
        except (OSError, subprocess.SubprocessError):
            pass
    else:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (OSError, ProcessLookupError):
            pass
    try:
        if proc.poll() is None:
            proc.kill()
    except OSError:
        pass


def _install_termination_handlers(proc):
    previous = {}

    def handle_signal(signum, _frame):
        _kill_child_tree(proc)
        raise SystemExit(128 + signum)

    for sig_name in ('SIGTERM', 'SIGINT'):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                previous[sig] = signal.getsignal(sig)
                signal.signal(sig, handle_signal)
            except (OSError, ValueError):
                pass
    return previous


def _restore_signal_handlers(previous):
    for sig, handler in previous.items():
        try:
            signal.signal(sig, handler)
        except (OSError, ValueError):
            pass


def _set_linux_pdeathsig(parent_pid=None, sig=signal.SIGTERM):
    """Ask Linux to signal this child if its parent dies (even on SIGKILL)."""
    if not sys.platform.startswith('linux'):
        return False
    try:
        import ctypes
        libc = ctypes.CDLL('libc.so.6', use_errno=True)
        PR_SET_PDEATHSIG = 1
        libc.prctl(PR_SET_PDEATHSIG, sig)
        if parent_pid is not None and os.getppid() != parent_pid:
            os.kill(os.getpid(), sig)
        return True
    except Exception:
        return False


def _install_child_death_guard(parent_pid=None):
    if os.name == 'nt':
        return
    sig = getattr(signal, 'SIGTERM', None)
    if sig is not None:
        def handle_child_term(signum, _frame):
            if hasattr(os, 'getpgrp') and hasattr(os, 'killpg'):
                try:
                    pgrp = os.getpgrp()
                    if pgrp == os.getpid():
                        os.killpg(pgrp, signal.SIGKILL)
                except (OSError, ProcessLookupError):
                    pass
            raise SystemExit(128 + signum)

        try:
            signal.signal(sig, handle_child_term)
        except (OSError, ValueError):
            pass
    _set_linux_pdeathsig(parent_pid, sig or signal.SIGTERM)


def main():
    p=argparse.ArgumentParser(description=__doc__)
    question_group=p.add_mutually_exclusive_group(required=True)
    question_group.add_argument('--question')
    question_group.add_argument('--question-stdin',action='store_true',
                                help='Read a JSON object {"question": "..."} from stdin.')
    p.add_argument('--library',type=Path,required=True)
    p.add_argument('--seconds',type=float,default=None);p.add_argument('--max-tools',type=int,default=None)
    p.add_argument('--max-model-calls',type=int,default=None);p.add_argument('--run-id',default=None)
    p.add_argument('--pausable', action='store_true', help=argparse.SUPPRESS)
    p.add_argument('--recovery-db', type=Path, help=argparse.SUPPRESS)
    p.add_argument('--resume-digest', help=argparse.SUPPRESS)
    p.add_argument('--child',action='store_true',help=argparse.SUPPRESS)
    p.add_argument('--parent-pid',type=int,default=None,help=argparse.SUPPRESS)
    p.add_argument('--prompt-file',type=Path,help='Evaluation only: frozen PROMPT and REVIEW_PROMPT JSON; does not change website defaults')
    p.add_argument('--architecture',choices=['single','specialists'],default='single')
    p.add_argument('--first-round-only',action='store_true',help='Record the first JSON decision and stop before dispatch.')
    p.add_argument('--no-task-feedback',action='store_true',help='Specialists only: limit each selected role to one invocation for comparison.')
    a=p.parse_args();run_id=a.run_id or str(uuid4())
    history = None
    if a.question_stdin:
        try:
            stdin_payload=json.loads(sys.stdin.read())
        except ValueError as error:
            p.error(f'invalid JSON on stdin: {error}')
        if not isinstance(stdin_payload,dict) or not isinstance(stdin_payload.get('question'),str):
            p.error('--question-stdin requires a JSON object with a string "question" field')
        question=stdin_payload['question']
        raw_history = stdin_payload.get('history')
        if raw_history is not None:
            if not isinstance(raw_history, list):
                p.error('--question-stdin field "history" must be a list when provided')
            history = raw_history
    else:
        question=a.question
    if a.first_round_only and (a.architecture!='single' or a.prompt_file):
        p.error('--first-round-only requires the single-agent workflow')
    if a.no_task_feedback and a.architecture!='specialists':p.error('--no-task-feedback requires --architecture specialists')
    if a.max_model_calls is None:a.max_model_calls=20 if a.architecture=='specialists' else 10
    if a.seconds is None:a.seconds=360 if a.architecture=='specialists' else 240
    if a.max_tools is None:a.max_tools=12
    if not run_id.replace('-','').replace('_','').isalnum() or len(run_id)>100:raise ValueError('Invalid run ID')
    b=AgentBudget(total_seconds=a.seconds,max_tool_calls=a.max_tools,max_model_calls=a.max_model_calls,
        reserve_seconds=min(45,a.seconds/3))
    out=ROOT/'.rag-data/agent-runs'/run_id;state_path=out/'state.json'
    if a.pausable and (a.architecture != 'single' or a.first_round_only or a.prompt_file):
        p.error('Only normal single agent sessions support pause')
    if a.recovery_db and not a.pausable:
        p.error('Recovery requires a pausable session')
    if a.resume_digest and not a.pausable:
        p.error('Resume requires a pausable session')
    if not a.child:
        if not a.resume_digest and out.exists():raise ValueError('Run already exists; inspect it, do not replay paid requests')
        if a.resume_digest:
            if not out.is_dir():
                p.error('Missing resume directory')
        else:
            out.mkdir(parents=True)
        args=[sys.executable,'-I','-X','utf8',__file__,'--child','--parent-pid',str(os.getpid()),
            '--run-id',run_id,'--question-stdin',
            '--library',str(a.library.resolve()),'--seconds',str(a.seconds),'--max-tools',str(a.max_tools),
            '--max-model-calls',str(a.max_model_calls)]
        args.extend(['--architecture',a.architecture])
        if a.pausable:args.append('--pausable')
        if a.recovery_db:args.extend(['--recovery-db', str(a.recovery_db.resolve())])
        if a.resume_digest:args.extend(['--resume-digest', a.resume_digest])
        if a.first_round_only:args.append('--first-round-only')
        if a.no_task_feedback:args.append('--no-task-feedback')
        if a.prompt_file:args.extend(['--prompt-file',str(a.prompt_file.resolve())])
        child_payload={'question':question}
        if history:
            child_payload['history']=history
        child_input=json.dumps(child_payload,ensure_ascii=False).encode('utf-8')
        proc=subprocess.Popen(args,stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,
            start_new_session=os.name!='nt',
            creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
        previous_handlers=_install_termination_handlers(proc)
        try:
            try:
                stdout,stderr=proc.communicate(input=child_input,timeout=a.seconds+5)
                (out/'worker.stdout.log').write_bytes(stdout)
                (out/'worker.stderr.log').write_bytes(stderr)
                if a.resume_digest and proc.returncode == 78:
                    raise SystemExit(78)
                if proc.returncode and a.recovery_db:
                    # Preserve a final state whose digest was committed before exit.
                    raise SystemExit(1)
                if proc.returncode:
                    state=json.loads(state_path.read_text('utf-8')) if state_path.exists() else dict(run_id=run_id,answer='')
                    state.update(status='failed',stop_reason='worker_process_failed',worker_returncode=proc.returncode,
                                 diagnostic_file='worker.stderr.log',previous_stop_reason=state.get('stop_reason'))
                    save_state(state_path,state)
                    raise RuntimeError('Agent worker failed; inspect worker.stderr.log and state-errors.log')
            except subprocess.TimeoutExpired:
                # Kill the process tree, including any outstanding tool worker.
                _kill_child_tree(proc)
                try:
                    stdout,stderr=proc.communicate(timeout=10)
                except (subprocess.TimeoutExpired,OSError):
                    stdout,stderr=b'',b''
                (out/'worker.stdout.log').write_bytes(stdout)
                (out/'worker.stderr.log').write_bytes(stderr)
                if a.recovery_db:
                    raise SystemExit(124)
                state=json.loads(state_path.read_text('utf-8')) if state_path.exists() else dict(run_id=run_id,answer='')
                state.update(status='partial' if state.get('answer') else 'failed',stop_reason='hard_deadline')
                save_state(state_path,state)
            except BaseException:
                if proc.poll() is None:
                    _kill_child_tree(proc)
                try:
                    proc.communicate(timeout=5)
                except (subprocess.TimeoutExpired,OSError):
                    pass
                raise
        finally:
            _restore_signal_handlers(previous_handlers)
            if proc.poll() is None:
                _kill_child_tree(proc)
        print(json.dumps(dict(run_id=run_id,state_file=str(state_path)),ensure_ascii=False));return
    _install_child_death_guard(a.parent_pid)
    if a.recovery_db:
        from literature_rag.application.agent_recovery import RecoveryJournal, execution_lock
        journal = RecoveryJournal(a.recovery_db, run_id)
        with execution_lock(out).acquire(timeout=0):
            journal.begin(a.resume_digest)
            return run_child(a, question, run_id, history, b, out, state_path, journal)
    return run_child(a, question, run_id, history, b, out, state_path)


def run_child(a, question, run_id, history, b, out, state_path, journal=None):
    settings=Settings(_env_file=ROOT/'backend/.env.literature')
    from literature_rag.observability import LangfuseTrace
    telemetry=LangfuseTrace.configured(ROOT, settings.llm_model)
    prompt_identity=None
    if a.prompt_file:
        if a.architecture!='single':raise ValueError('Prompt overrides apply only to frozen single-agent evaluation')
        from hashlib import sha256
        import literature_rag.application.agent_loop as loop_module
        raw=a.prompt_file.read_bytes();prompts=json.loads(raw)
        if set(prompts)!={'PROMPT','REVIEW_PROMPT'} or any(not isinstance(v,str) or not v.strip() for v in prompts.values()):
            raise ValueError('Invalid frozen prompts')
        loop_module.PROMPT=prompts['PROMPT'];loop_module.REVIEW_PROMPT=prompts['REVIEW_PROMPT']
        prompt_identity=dict(file=str(a.prompt_file.resolve()),sha256=sha256(raw).hexdigest())
    def checkpoint(state):
        payload=dict(state,budget=asdict(b),model=settings.llm_model,prompt_override=prompt_identity,mode=a.architecture,
            task_feedback_enabled=a.architecture=='specialists' and not a.no_task_feedback,
            model_options=dict(thinking_enabled=settings.llm_thinking_enabled,reasoning_effort=settings.llm_reasoning_effort),
            review_policy=('first decision only' if a.first_round_only
                           else 'parent synthesis and evidence review' if a.architecture=='specialists'
                           else 'same-context evidence review' if a.prompt_file
                           else 'no full-answer review; evidence check and citation validation still apply'))
        save_state(state_path,payload)
        telemetry.update(payload)
        if telemetry.url:
            try:
                (out/'langfuse.json').write_text(json.dumps({'url':telemetry.url},ensure_ascii=False),encoding='utf8')
            except OSError:
                pass  # Optional remote link must never fail the local answer.
    store=ToolTraceStore(ROOT/'.rag-data/tool-traces.sqlite3')

    telemetry.tool_steps = store.internal_steps
    tool_pool = QuestionWorkerPool(run_id)

    def worker(body, timeout):
        body['data_dir'] = str(a.library.resolve())
        return tool_pool.call(body, timeout)

    def execute(request, rid, timeout, *, defer_search_registration=False, rank_search_only=False):
        body = dict(tool_call=request, run_id=rid, defer_search_registration=defer_search_registration,
                    rank_search_only=rank_search_only)
        return worker(body, timeout)

    def assemble(seeds, query, rid, timeout):
        return worker(dict(assemble_scoped_search=dict(seeds=seeds, query=query), run_id=rid), timeout)

    def parallel_search(executions, rid, timeout):
        context_limits = (settings.context_max_evidence_chars, settings.context_max_total_chars)
        return execute_parallel_searches(executions, rid, timeout, execute=execute,
                                         trace_store=store, assemble=assemble,
                                         context_limits=context_limits if settings.context_expansion_enabled else None)

    unified = a.architecture == 'single' and not a.prompt_file
    directory = ([] if unified and not (a.library / 'metadata.sqlite3').is_file()
                 else load_paper_directory(a.library, os.environ.get('FIBERSCOPE_PAPER_CATALOG')))
    loop=AgentLoop
    if a.architecture=='specialists':
        from literature_rag.application.specialist_agent import ResultDrivenCoordinator
        loop=ResultDrivenCoordinator
    try:
        options=(dict(feedback_enabled=not a.no_task_feedback) if a.architecture=='specialists'
                 else dict(unified_research=bool(unified),
                           first_turn_intent=bool(unified),
                           evidence_supplement_enabled=False,
                           parallel_search_executor=parallel_search if unified else None))
        if a.pausable:
            metadata = a.library / 'metadata.sqlite3'
            identity = dict(model=settings.llm_model, provider=settings.llm_provider,
                            retrieval=retrieval_identity(settings),
                            thinking=settings.llm_thinking_enabled, effort=settings.llm_reasoning_effort,
                            library=str(a.library.resolve()),
                            index_mtime=metadata.stat().st_mtime_ns if metadata.is_file() else None)
            options['pause_controller'] = PauseController(out, identity, store.evidence, a.resume_digest, journal=journal)
        run_options = {'first_round_only': True} if a.first_round_only else {}
        if history and a.architecture == 'single':
            run_options['conversation_history'] = history
        agent = loop(ChatAgentAdapter(settings),execute,checkpoint,b,paper_directory=directory,
                     paper_directory_limit=settings.paper_directory_limit,**options)
        try:
            result = agent.run(question, run_id, **run_options)
        except InvalidCheckpoint as error:
            raise SystemExit(78) from error
        checkpoint(result)
        if journal and result['status'] not in ('paused', 'handoff'):
            journal.mark('finished', state_path)
    finally:
        tool_pool.close()
        telemetry.close()
        telemetry.flush()
    (out/'evidence.json').write_text(json.dumps(store.evidence(run_id),ensure_ascii=False,indent=2),encoding='utf-8')
    print(json.dumps(dict(status=result['status'],run_id=run_id)))

if __name__=='__main__':main()
