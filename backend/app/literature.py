"""Read-only literature catalogue and bounded document-QA worker."""
from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import subprocess
import sys
from contextlib import contextmanager, asynccontextmanager
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from .qa_tracing import step, context
from pathlib import Path
from dataclasses import dataclass, field
from threading import BoundedSemaphore, Lock, Event
from time import perf_counter
from typing import Annotated, Literal
from uuid import UUID, uuid4
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException, Request, Response, Query
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field
from pydantic_settings import BaseSettings, SettingsConfigDict
from filelock import FileLock, Timeout as LockTimeout
from .qa_history import HistoryStore
from . import paper_index
from .agent_answer import pause_signal, web_run_folder
from .qa_progress import read_live_progress
from .citation_reader import capture_locations, resolve_location
from literature_rag.diagnostics import configuration_snapshot

BACKEND = Path(__file__).resolve().parents[1]
MAX_SAVE_ERRORS = 1000
logger = logging.getLogger(__name__)


class LiteratureSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=BACKEND / '.env.literature', env_prefix='LITERATURE_', extra='ignore')
    enabled: bool = False
    intake_enabled: bool = False
    index_keep_versions: int = Field(3, ge=1)
    index_pinned_versions: list[Annotated[str, Field(pattern=r"^[a-f0-9]{32}$")]] = Field(default_factory=list)
    data_dir: Path = BACKEND.parent / '.rag-data'
    library_dir: Path | None = None
    timeout_seconds: int = Field(370, ge=5, le=600)
    engine: Literal['agent', 'legacy'] = 'agent'
    agent_architecture: Literal['single','specialists'] = 'single'
    extraction_timeout_seconds: int = Field(180, ge=10, le=300)
    document_extraction_timeout_seconds: int = Field(1800, ge=60, le=3600)

    @property
    def root(self) -> Path:
        return (BACKEND / self.data_dir).resolve()

    @property
    def catalog_path(self) -> Path:
        return self.root / 'paper-intake' / 'catalog.sqlite3'

    @property
    def library_root(self) -> Path:
        return (BACKEND / self.library_dir).resolve() if self.library_dir is not None else self.root

    @property
    def supports_general_questions(self) -> bool:
        return self.engine == 'agent' and self.agent_architecture == 'single'


class Question(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    question: str = Field(min_length=2, max_length=2000)
    request_id: UUID = Field(default_factory=uuid4)
    conversation_id: str | None = Field(default=None, min_length=1, max_length=64)


@contextmanager
def connect(config: LiteratureSettings):
    path = config.library_root / 'metadata.sqlite3'
    if not path.is_file():
        raise HTTPException(503, '文献库尚未配置，请联系管理员导入文献。')
    connection = sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)
    connection.row_factory = sqlite3.Row
    try:
        yield connection
    finally:
        connection.close()


def documents(config: LiteratureSettings):
    with connect(config) as conn:
        return [dict(r) for r in conn.execute(
            "SELECT id,filename,page_count,chunk_count FROM documents WHERE status='completed' ORDER BY filename,id")]


def pdf_path(config: LiteratureSettings, document_id: str):
    with connect(config) as conn:
        row = conn.execute("SELECT file_path,filename FROM documents WHERE id=? AND status='completed'", (document_id,)).fetchone()
    if row is None:
        raise HTTPException(404, '没有找到这篇文献。')
    # Imported libraries may retain Windows separators after migration to Linux.
    path = Path(row['file_path'].replace('\\', '/'))
    if not path.is_absolute():
        path = config.library_root / path
    path = path.resolve()
    if not path.is_relative_to((config.library_root / 'papers').resolve()) or path.suffix.lower() != '.pdf' or not path.is_file():
        raise HTTPException(404, '文献原文件暂不可用。')
    return path, row['filename']


def run_answer(config: LiteratureSettings, question: str):
    if config.engine == 'agent':
        from .agent_answer import run_agent_answer
        return run_agent_answer(config, question)
    from .agent_answer import run_tracked_worker
    payload = json.dumps({'question': question, 'data_dir': str(config.library_root),
                          'request_timeout_seconds': config.timeout_seconds}, ensure_ascii=False)
    returncode, stdout = run_tracked_worker(
        [sys.executable, '-I', '-X', 'utf8', str(BACKEND / 'literature_worker.py')],
        None, payload, config.timeout_seconds,
    )
    if returncode:
        # Provider errors may contain credentials; never return worker stderr.
        raise HTTPException(503, '文献问答服务暂不可用，请检查模型配置或稍后重试。')
    try:
        body = json.loads(stdout)
        if body['status'] not in ('answered', 'refused', 'failed') or not isinstance(body['citations'], list) or not isinstance(body['answer'], str):
            raise ValueError()
        return body
    except (ValueError, KeyError, TypeError):
        raise HTTPException(503, '文献问答响应无法读取，请稍后重试。') from None


class ConversationChange(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    action: Literal['rename', 'delete', 'restore', 'pin', 'unpin']
    title: str | None = Field(None, min_length=1, max_length=100)


@dataclass
class ActiveQuestion:
    record_id: str
    run_id: str
    resume_digest: str | None = None
    previous_ms: int = 0
    recover_since: str | None = None
    reconciled_at: float | None = None
    closing: bool = False
    pausing: bool = False
    process: subprocess.Popen | None = None
    cancelling: bool = False
    finished: Event = field(default_factory=Event)


class QuestionRunner:
    """One process owns recovery and one bounded worker; accepted jobs outlive HTTP requests."""
    def __init__(self, config):
        self.config = config
        self.store = HistoryStore(config.root / 'qa_history.sqlite3')
        self.process_lock = FileLock(str(config.root / '.qa-history.lock'), thread_local=False)
        self.lock = Lock()
        self.slot = BoundedSemaphore(1)
        self.executor = None
        self.save_errors: dict[str, None] = {}
        self.active: ActiveQuestion | None = None
        self._closing = False

    def _mark_save_error_locked(self, record_id: str) -> None:
        self.save_errors.pop(record_id, None)
        self.save_errors[record_id] = None
        while len(self.save_errors) > MAX_SAVE_ERRORS:
            self.save_errors.pop(next(iter(self.save_errors)))

    def mark_save_error(self, record_id: str) -> None:
        with self.lock:
            self._mark_save_error_locked(record_id)

    def has_save_error(self, record_id: str) -> bool:
        with self.lock:
            return record_id in self.save_errors

    def _register_process(self, proc) -> None:
        # A stop can arrive before Popen returns. Never let this process escape tracking.
        with self.lock:
            if self.active and not self._closing and not self.active.cancelling:
                self.active.process = proc
                return
        raise HTTPException(503, '问答已停止。')  # run_tracked_worker reaps on registration failure

    def _unregister_process(self, proc) -> None:
        with self.lock:
            if self.active and self.active.process is proc:
                self.active.process = None

    @staticmethod
    def cleanup_pause(rid, *, keep=False):
        try:
            pause_signal(rid).unlink(missing_ok=True)
            pause_signal(rid).with_suffix('.handoff').unlink(missing_ok=True)
            if not keep:
                folder = web_run_folder(rid)
                for file in ('checkpoint.json', 'checkpoint.tmp', 'checkpoint.next.json', 'checkpoint.next.tmp'):
                    (folder / file).unlink(missing_ok=True)
        except OSError:
            logger.warning('Unable to clean pause files for %s', rid)

    def pause(self, record_id):
        if not self.config.supports_general_questions:
            raise HTTPException(409, '当前问答引擎不支持暂停。')
        with self.lock:
            job = self.active
            if not job or job.record_id != record_id or job.cancelling or job.pausing:
                return
            # Signal lives beside the per-run folder, so a pause during process
            # startup cannot pre-create the directory reserved by agent_runner.
            marker = pause_signal(job.run_id)
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.touch()
            job.pausing = True

    def resume(self, owner, record_id):
        from literature_rag.application.agent_checkpoint import InvalidCheckpoint, read_snapshot
        with self.lock:
            record = self.store.get(owner, record_id)
            if not record:
                raise HTTPException(404, '没有找到这条问答记录。')
            if record['status'] != 'paused':
                if self.active and self.active.record_id == record_id and self.active.resume_digest:
                    return
                raise HTTPException(409, '只有已暂停的问答可以继续。')
            if not self.config.supports_general_questions or not self.executor or self._closing:
                raise HTTPException(409, '当前问答服务无法恢复此任务。')
            if not self.slot.acquire(blocking=False):
                raise HTTPException(429, '其他问答正在执行，本轮仍保持暂停，请稍后再试。')
            claimed = False
            try:
                checkpoint = self.store.paused_run(record_id)
                if not checkpoint:
                    raise HTTPException(409, '检查点不存在，请结束本轮后重新提问。')
                rid, checksum = checkpoint
                try:
                    read_snapshot(web_run_folder(rid) / 'checkpoint.json', checksum, rid, record['question'])
                except InvalidCheckpoint:
                    raise HTTPException(409, '检查点缺失或损坏，请结束本轮后重新提问。') from None
                pause_signal(rid).unlink(missing_ok=True)
                claimed = self.store.resume(record_id, checksum)
                if not claimed:
                    raise HTTPException(409, '暂停状态已变化，请刷新对话。')
                self.active = ActiveQuestion(record_id, rid, checksum, record['latency_ms'] or 0)
                with step('qa.resume', record_id=record_id):
                    self.executor.submit(copy_context().run, self.perform, record_id, record['question'],
                                         record['configuration'], perf_counter(), rid)
            except Exception:
                self.active = None
                self.slot.release()
                if claimed:
                    self.store.pause(record_id, checksum, record['latency_ms'])
                raise

    def cancel(self, record_id: str):
        from .agent_answer import terminate_process_tree
        with self.lock:
            job = self.active
            if job is None or job.record_id != record_id:
                paused = self.store.paused_run(record_id)
                if paused:
                    self.store.end_pause(record_id)
                    self.cleanup_pause(paused[0])
                return
            self.store.request_cancel(job.run_id)
            proc = None if job.cancelling else job.process
            job.cancelling = True
        # Never hold the runner lock while waiting for the worker to exit.
        if proc is not None:
            terminate_process_tree(proc)
        job.finished.wait(timeout=5)

    def ensure(self):
        if not self.config.enabled:
            raise HTTPException(503, '文献问答尚未启用。')
        with self.lock:
            if self.executor is not None:
                return
            try:
                self.config.root.mkdir(parents=True, exist_ok=True)
                self.process_lock.acquire(timeout=0)
                self.store.initialize()
                pending, stopped = self.store.recover(self.config.supports_general_questions)
                for rid in stopped:
                    self.cleanup_pause(rid)
                self._closing = False
                self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='literature-qa')
                if pending:
                    self.slot.acquire()
                    self.active = ActiveQuestion(
                        pending['id'], pending['run_id'], previous_ms=pending['latency_ms'] or 0,
                        recover_since=pending['active_since'] or pending['created_at'],
                    )
                    self.executor.submit(self.perform, pending['id'], pending['question'],
                                         json.loads(pending['configuration_json']), perf_counter(), pending['run_id'])
            except (sqlite3.Error, OSError, LockTimeout):
                self.process_lock.release()
                raise HTTPException(503, '问答记录库暂不可用，请检查目录权限或是否启动了多个服务实例。') from None

    def database(self, method, *args):
        self.ensure()
        try:
            return method(*args)
        except (sqlite3.Error, OSError):
            raise HTTPException(503, '问答记录读取或保存失败，请稍后重试。') from None

    def session(self, request, response):
        owner, token = self.database(self.store.session, request.cookies.get('fiber_qa_session'))
        response.headers['Cache-Control'] = 'no-store'
        if token:
            response.set_cookie('fiber_qa_session', token, httponly=True, samesite='lax',
                                secure=request.url.scheme == 'https' or request.headers.get('x-forwarded-proto') == 'https',
                                max_age=180 * 86400, path='/api/v1/literature')
        return owner

    def perform(self, record_id, question, configuration, started, run_id=None, conversation_history=None):
        with step("qa.background_job", record_id=record_id, inherited=configuration.get('observability')):
            self._perform(record_id, question, configuration, started, run_id=run_id,
                          conversation_history=conversation_history)

    def _run_with_recovery(self, job, question, history, pinned):
        from .agent_answer import bind_agent_run_id, bind_conversation_history, track_agent_processes
        from .qa_recovery import reconcile
        from literature_rag.application.agent_recovery import RecoveryJournal
        recovering = bool(job.recover_since)
        timed_out = False
        while True:
            if recovering:
                from_restart = bool(job.recover_since)
                with step('qa.reconcile', record_id=job.record_id):
                    result = reconcile(self.store, job, question, timeout=self.config.timeout_seconds + 30,
                                       timed_out=timed_out)
                if from_restart and not job.recover_since:
                    # previous_ms already includes the surviving worker's time through commit.
                    job.reconciled_at = perf_counter()
                if result is not None:
                    return result
            with self.lock:
                if job.cancelling or self._closing:
                    return None
            try:
                with (bind_agent_run_id(job.run_id, job.resume_digest),
                      bind_conversation_history(history),
                      track_agent_processes(self._register_process, self._unregister_process)):
                    return run_answer(pinned, question)
            except (HTTPException, OSError, subprocess.SubprocessError) as error:
                if isinstance(error, HTTPException) and error.status_code not in (503, 504):
                    raise
                if not self.config.supports_general_questions or self._closing or job.cancelling:
                    raise
                entry = RecoveryJournal(self.store.path, job.run_id).read()
                if not entry:
                    raise
                timed_out = isinstance(error, HTTPException) and error.status_code == 504
                # Only an interrupted worker can reach this path. A normal model
                # error is already a terminal result, never a reason to replay.
                recovering = True

    def _perform(self, record_id, question, configuration, started, run_id=None, conversation_history=None):
        result = None
        locations = None
        reason, status = 'worker_error', 503
        try:
            with self.lock:
                if self.active.cancelling:
                    return
            with step('qa.library_check'):
                pinned = paper_index.snapshot(self.config, configuration.get("paper_index_version", ""))
                ready = pinned.supports_general_questions or bool(documents(pinned))
            if ready:
                result = self._run_with_recovery(self.active, question, conversation_history, pinned)
            else:
                result = {'status': 'refused', 'answer': '文献库中暂无已完成导入的文献，请先补充文献。',
                          'citations': [], 'latency_ms': 0, 'reason_code': 'empty_library',
                          'retrieved_evidence': [], 'claims': [], 'generation_calls': []}
            if result is None or result.get('status') in ('paused', 'interrupted'):
                return
            from .qa_images import cache_answer_images
            try:
                with step("qa.cache_images"):
                    cache_answer_images(result, pinned.library_root, self.config.root)
            except Exception as error:
                logger.warning('Failed to cache answer images for record %s: %s', record_id, type(error).__name__)
            result.setdefault('configuration', configuration)
            if "paper_index_version" in configuration:
                result['configuration']['paper_index_version'] = configuration["paper_index_version"]
                if configuration["paper_index_version"] or (pinned.library_root / "structure.json").is_file():
                    try:
                        locations = capture_locations(pinned.library_root, result.get('citations', []))
                    except Exception as error:
                        # Preserve the answer. Retirement retries capture before removing an index.
                        logger.warning('Deferred citation archive for %s (%s)', record_id, type(error).__name__)
            result['configuration'].update({"observability": configuration.get("observability")})
        except HTTPException as error:
            result = None
            status = error.status_code
            reason = 'timeout' if status == 504 else 'worker_error'
        except Exception as error:
            result = None
            logger.warning('Question %s failed: %s', record_id, type(error).__name__)
        finally:
            # Serialize the terminal decision with cancel and the next submit. Only
            # the worker releases the slot, after the child process has been reaped.
            with self.lock:
                job = self.active
                active_start = job.reconciled_at if job.reconciled_at is not None else started
                elapsed = job.previous_ms + int((perf_counter() - active_start) * 1000)
                from literature_rag.application.agent_recovery import RecoveryJournal
                # A service shutdown is different from the user pressing Stop.
                # Leave an unfinished journal for the next owner of the process lock.
                preserve = False
                if result is None and not job.cancelling and self.config.supports_general_questions:
                    try:
                        journal = RecoveryJournal(self.store.path, job.run_id).read()
                    except sqlite3.Error:
                        # Unavailable journal must not authorize a possibly consumed snapshot.
                        journal = {}
                    preserve = self._closing and journal is not None
                else:
                    journal = None
                if job.resume_digest and result is None and not job.cancelling and journal is None:
                    # A consumed checkpoint must never replay work after an execution failure.
                    from literature_rag.application.agent_checkpoint import InvalidCheckpoint, read_snapshot
                    try:
                        read_snapshot(web_run_folder(job.run_id) / 'checkpoint.json',
                                      job.resume_digest, job.run_id, question)
                    except InvalidCheckpoint:
                        pass
                    else:
                        result = dict(status='paused', pause_digest=job.resume_digest,
                                      reason_code='resume_start_failed')
                paused = not job.cancelling and result is not None and result.get('status') == 'paused'
                try:
                    if preserve:
                        logger.info('Handing interrupted question %s to the next API process', record_id)
                    elif job.cancelling:
                        with step('qa.cancelled', record_id=record_id):
                            self.store.cancel(record_id, elapsed)
                    elif paused:
                        with step('qa.paused', record_id=record_id):
                            self.store.pause(record_id, result['pause_digest'], elapsed, result['reason_code'])
                    elif result is not None and result['status'] == 'interrupted':
                        self.store.interrupt(record_id, result['reason_code'], elapsed)
                    elif result is None:
                        with step('qa.save_failure', reason=reason, record_id=record_id):
                            self.store.fail(record_id, reason, status, elapsed)
                    else:
                        if job.resume_digest:
                            result['latency_ms'] = elapsed
                        with step('qa.save_result', record_id=record_id):
                            self.store.complete(record_id, result, elapsed, locations)
                except Exception as error:
                    logger.error('Failed to save question %s: %s', record_id, type(error).__name__)
                    self._mark_save_error_locked(record_id)
                    preserve = True
                finally:
                    if not preserve:
                        self.cleanup_pause(job.run_id, keep=paused)
                    self.active = None
                    self.slot.release()
                    job.finished.set()

    def submit(self, owner, body, started):
        key = str(body.request_id)
        conv_id = body.conversation_id or None
        # Serialize the check/create/schedule boundary for idempotent submissions.
        with self.lock:
            existing = self.store.by_key(owner, key)
            if existing:
                if not self.store.conversation_exists(existing['conversation_id']):
                    raise HTTPException(404, '这段对话已删除。')
                if not self.store.same_submission(existing, body.question, conv_id):
                    raise HTTPException(409, '同一提交编号不能更换问题或对话。新建对话请使用新的提交编号。')
                if existing['id'] in self.save_errors:
                    raise HTTPException(503, '回答保存失败，请重新提交问题。')
                return existing
            if self.executor is None:
                raise HTTPException(503, '文献问答服务正在关闭。')
            if conv_id and not self.store.conversation_exists(conv_id):
                raise HTTPException(404, '没有找到这段对话记录。')
            if conv_id and self.store.has_paused_turn(conv_id):
                raise HTTPException(409, '请先继续或结束本对话中已暂停的问答。')
            if not self.slot.acquire(blocking=False):
                raise HTTPException(429, '已有文献问答正在处理，请稍后再试。')
            record = None
            try:
                try:
                    configuration = configuration_snapshot(BACKEND / '.env.literature')
                except Exception:
                    configuration = {'pipeline_version': 'literature-history-v1', 'configuration_available': False}
                if context():configuration['observability']=context()
                run_id = 'web-' + uuid4().hex
                with step('qa.create_record'), paper_index.pin_submission(self.config) as version:
                    if version is not None:
                        configuration['paper_index_version'] = version
                    record = self.store.create(owner, key, body.question, configuration,
                                               run_id=run_id, conversation_id=conv_id)
                prior_history = (
                    self.store.recent_completed_turns(record['conversation_id'], before_record_id=record['id'])
                    if record.get('turn_index', 1) > 1 else []
                )
                self.active = ActiveQuestion(record['id'], run_id)
                with step('qa.schedule', record_id=record['id']):
                    self.executor.submit(
                        copy_context().run, self.perform, record['id'], body.question,
                        configuration, started, run_id, prior_history,
                    )
                return record
            except Exception:
                self.active = None
                self.slot.release()
                if record is not None:
                    try:
                        self.store.fail(record['id'], 'worker_error', 503, int((perf_counter() - started) * 1000))
                    except (sqlite3.Error, OSError):
                        self._mark_save_error_locked(record['id'])
                raise

    def close(self):
        from .agent_answer import terminate_process_tree
        with self.lock:
            self._closing = True
            executor = self.executor
            self.executor = None
            job = self.active
            if job:
                job.closing = True
            proc = job.process if job else None
        if proc is not None:
            # A short grace period lets a live agent finish the current operation.
            # A user cancellation never waits for this hand-off.
            if self.config.supports_general_questions and not job.cancelling:
                from literature_rag.application.agent_recovery import RecoveryJournal
                try:
                    if RecoveryJournal(self.store.path, job.run_id).read():
                        pause_signal(job.run_id).with_suffix('.handoff').touch()
                        job.finished.wait(10)
                except (sqlite3.Error, OSError):
                    logger.warning('Could not signal graceful shutdown for %s', job.record_id)
            if proc.poll() is None:
                terminate_process_tree(proc)
        if executor is not None:
            executor.shutdown(wait=True)
            self.process_lock.release()


def router(config: LiteratureSettings | None = None, allowed_origins: list[str] | None = None):
    config = config or LiteratureSettings()
    runner = QuestionRunner(config)

    @asynccontextmanager
    async def lifespan(app):
        try:
            if config.enabled and config.supports_general_questions and runner.store.path.exists():
                try:
                    await asyncio.to_thread(runner.ensure)
                except HTTPException:
                    logger.warning('QA recovery unavailable during startup; retry on first access')
            yield
        finally:
            runner.close()

    routes = APIRouter(prefix='/api/v1/literature', tags=['literature'], lifespan=lifespan)
    origins = allowed_origins or ['http://localhost:5173', 'http://127.0.0.1:5173']

    def check_origin(request):
        origin = request.headers.get('origin')
        if request.headers.get('sec-fetch-site') == 'cross-site' and origin not in origins:
            raise HTTPException(403, '请在本站页面提交操作。')
        if origin:
            parsed = urlsplit(origin)
            browser_host = request.headers.get('x-forwarded-host') or request.headers.get('host')
            if origin not in origins and (parsed.scheme not in ('http', 'https') or parsed.netloc != browser_host):
                raise HTTPException(403, '请在本站页面提交操作。')

    def progress(item):
        if item['status'] not in ('processing', 'paused'):
            return item
        run_id = runner.database(runner.store.get_run_id, item['id'])
        item['can_pause'] = config.supports_general_questions
        with runner.lock:
            job = runner.active
            item['pausing'] = bool(job and job.record_id == item['id'] and job.pausing)
        snapshot = read_live_progress(config.root, run_id,
                                      created_at=item.get('active_since') or item.get('created_at'),
                                      status=item['status'])
        if item['status'] == 'paused':
            snapshot['elapsed_ms'] = item['latency_ms'] or 0
        elif item.get('active_since'):
            snapshot['elapsed_ms'] = (snapshot['elapsed_ms'] or 0) + (item['latency_ms'] or 0)
        if item.get('reason_code') == 'auto_recovering':
            snapshot['recovering'] = True
        item['progress'] = snapshot
        return item

    def detail(owner, record_id):
        item = runner.database(runner.store.get, owner, record_id)
        if item is None:
            raise HTTPException(404, '没有找到这条问答记录。')
        if runner.has_save_error(record_id):
            raise HTTPException(503, '回答保存失败，请重新提交问题。')
        return progress(item)

    @routes.get('/documents')
    def library():
        if not config.enabled:
            return {'enabled': False, 'documents': [], 'message': '文献问答尚未启用。'}
        try:
            pinned = paper_index.snapshot(config)
            supports_general = config.supports_general_questions
            items = ([] if supports_general and not (pinned.library_root / 'metadata.sqlite3').is_file()
                     else documents(pinned))
            message = ('科研问题使用平台文献和实验数据，支持连续追问与新开对话。' if supports_general
                       else '仅依据当前文献库回答，每次提问独立处理。')
            return {'enabled': True, 'documents': items, 'message': message,
                    'supports_general_questions': supports_general, 'intake_enabled': config.intake_enabled}
        except sqlite3.Error:
            raise HTTPException(503, '文献库读取失败，请联系管理员。') from None

    @routes.get('/discovery/health')
    def discovery_health():
        if not config.enabled:
            return dict(status='disabled', version='', active_papers=0, indexed_papers=0,
                        missing_count=0, missing_document_ids=[], fts5_available=False,
                        stale=False, index_exists=False, unverified_count=0, missing_abstract_count=0,
                        paper_vector_status='missing', paper_vector_count=0, paper_vector_manifest_count=0,
                        paper_vector_stale=False)
        try:
            from literature_rag.application.paper_discovery import discovery_index_health
            version = paper_index.current(config)
            root = paper_index.snapshot(config, version).library_root
            if not (root / 'metadata.sqlite3').is_file():
                raise OSError('Metadata unavailable')
            catalog = config.catalog_path if config.intake_enabled and config.catalog_path.is_file() else None
            result = discovery_index_health(root, catalog)
            paper_vectors = dict(status='missing', indexed_papers=0, manifest_papers=0, stale=False)
            if (root / 'paper-vectors.json').is_file():
                try:
                    from literature_rag.adapters.chroma.paper_index import paper_collection_health
                except ImportError:
                    paper_vectors.update(status='unavailable', stale=True)
                else:
                    paper_vectors = paper_collection_health(root, active_count=result['active_papers'])
        except (OSError, sqlite3.Error, ValueError) as error:
            logger.warning('Paper discovery health check failed: %s', type(error).__name__)
            raise HTTPException(503, '文献目录索引健康检查失败。') from None
        if not result['active_papers']:
            status = 'empty'
        elif not result['fts5_available'] or result.get('error_code'):
            status = 'degraded'
        elif not result['index_exists']:
            status = 'pending'
        else:
            status = 'degraded' if result['stale'] else 'ok'
        # Limit the public response. No internal paths or exception details.
        missing = result['missing_document_ids'] if result['index_exists'] else []
        return dict(status=status, version=version, missing_count=len(missing),
                    missing_document_ids=missing[:20],
                    **{key: result[key] for key in ('active_papers', 'indexed_papers', 'fts5_available',
                                                   'stale', 'index_exists', 'unverified_count',
                                                   'missing_abstract_count')},
                    paper_vector_status=paper_vectors['status'],
                    paper_vector_count=paper_vectors['indexed_papers'],
                    paper_vector_manifest_count=paper_vectors['manifest_papers'],
                    paper_vector_stale=paper_vectors['stale'])

    @routes.get('/documents/{document_id}/pdf')
    def pdf(document_id: str):
        if not config.enabled:
            raise HTTPException(503, '文献问答尚未启用。')
        path, name = paper_index.original_pdf(config, document_id) or pdf_path(config, document_id)
        return FileResponse(path, media_type='application/pdf', filename=name, content_disposition_type='inline')

    @routes.get('/images/{checksum}')
    def cited_image(checksum: str):
        if not config.enabled:raise HTTPException(503,'文献问答尚未启用。')
        from .qa_images import cached_image_path
        try:path=cached_image_path(config.root,checksum)
        except (FileNotFoundError,OSError):raise HTTPException(404,'没有找到这张引用原图。') from None
        return FileResponse(path,media_type='image/png',content_disposition_type='inline',
                            headers={'X-Content-Type-Options':'nosniff','Cache-Control':'private, max-age=86400'})

    @routes.post('/ask')
    def ask(body: Question, request: Request, response: Response):
        started = perf_counter()
        with step('qa.validate_origin_and_session'):
            check_origin(request)
            owner = runner.session(request, response)
        try:
            record = runner.submit(owner, body, started)
        except (sqlite3.Error, OSError, RuntimeError):
            raise HTTPException(503, '问答保存失败，请稍后重试。') from None
        response.status_code = 202 if record['status'] == 'processing' else 200
        return progress(record)

    @routes.get('/history')
    def history(request: Request, response: Response, page: int = Query(1, ge=1, le=100000),
                page_size: int = Query(10, ge=1, le=100), q: str = Query('', max_length=200),
                grouped: bool = Query(False), deleted: bool = Query(False)):
        owner = runner.session(request, response)
        if grouped:
            return runner.database(runner.store.list_conversations, owner, page, page_size, q, deleted)
        return runner.database(runner.store.list, owner, page, page_size, q)

    @routes.get('/history/export')
    def export(request: Request):
        response = Response()
        runner.session(request, response)
        response = StreamingResponse(runner.store.export(), media_type='application/x-ndjson', headers=dict(response.headers))
        response.headers['Content-Disposition'] = 'attachment; filename="literature-qa.jsonl"'
        if 'content-length' in response.headers:
            del response.headers['content-length']
        return response

    @routes.get('/history/{record_id}')
    def record(record_id: str, request: Request, response: Response):
        owner = runner.session(request, response)
        with step('qa.read_history', record_id=record_id):
            return detail(owner, record_id)

    @routes.post('/history/{record_id}/pause')
    def pause(record_id: str, request: Request, response: Response):
        check_origin(request)
        owner = runner.session(request, response)
        runner.database(runner.pause, record_id)
        item = detail(owner, record_id)
        if item['status'] == 'processing':
            response.status_code = 202
        return item

    @routes.post('/history/{record_id}/resume')
    def resume(record_id: str, request: Request, response: Response):
        check_origin(request)
        owner = runner.session(request, response)
        try:
            runner.database(runner.resume, owner, record_id)
        except RuntimeError:
            raise HTTPException(503, '恢复调度失败，问答仍保留在历史中。') from None
        item = detail(owner, record_id)
        if item['status'] == 'processing':
            response.status_code = 202
        return item

    @routes.post('/history/{record_id}/cancel')
    def cancel(record_id: str, request: Request, response: Response):
        check_origin(request)
        owner = runner.session(request, response)
        runner.database(runner.cancel, record_id)
        item = detail(owner, record_id)
        if item['status'] == 'processing':
            response.status_code = 202
        return item

    @routes.post('/conversations/{conversation_id}/manage')
    def manage(conversation_id: str, body: ConversationChange, request: Request, response: Response):
        check_origin(request)
        runner.session(request, response)
        if body.action == 'rename' and not body.title:
            raise HTTPException(422, '请输入对话名称。')
        try:
            with runner.lock:
                result = runner.store.manage(conversation_id, body.action, body.title)
        except ValueError:
            raise HTTPException(409, '请先停止生成，再删除这段对话。') from None
        except (sqlite3.Error, OSError):
            raise HTTPException(503, '对话变更保存失败，请稍后重试。') from None
        if result is None:
            raise HTTPException(404, '没有找到这段对话。')
        return result

    @routes.get('/conversations/{conversation_id}')
    def conversation(conversation_id: str, request: Request, response: Response):
        runner.session(request, response)
        turns = runner.database(runner.store.conversation_turns, conversation_id)
        if not turns:
            raise HTTPException(404, '没有找到这段对话记录。')
        for turn in turns:
            if runner.has_save_error(turn['id']):
                raise HTTPException(503, '回答保存失败，请重新提交问题。')
            progress(turn)
        metadata = runner.database(runner.store.metadata, conversation_id)
        if metadata is None:
            raise HTTPException(404, '没有找到这段对话记录。')
        return {'conversation_id': conversation_id, 'turns': turns, **metadata}

    @routes.get('/history/{record_id}/stream')
    async def stream_record(record_id: str, request: Request):
        setup_response = Response()
        owner = runner.session(request, setup_response)
        initial = detail(owner, record_id)
        run_id = runner.database(runner.store.get_run_id, record_id)
        # The temporary response has Content-Length: 0. Let the ASGI server
        # frame the stream and copy only the session cookie below.
        headers = {
            'Cache-Control': 'no-cache, no-store',
            'X-Accel-Buffering': 'no',
        }

        def _sse(event_name: str, payload: dict) -> str:
            return f"event: {event_name}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"

        async def event_stream():
            if initial.get('status') != 'processing':
                yield _sse('complete', initial)
                return
            last_signature = None
            last_emit = perf_counter()
            initial_progress = initial.get('progress') or read_live_progress(
                config.root, run_id, created_at=initial.get('created_at'), status='processing',
            )
            sig = json.dumps({k: v for k, v in initial_progress.items() if k != 'elapsed_ms'}, ensure_ascii=False, sort_keys=True)
            last_signature = sig
            yield _sse('progress', initial_progress)
            while True:
                if await request.is_disconnected():
                    return
                await asyncio.sleep(0.35)
                if await request.is_disconnected():
                    return
                try:
                    current = await asyncio.to_thread(detail, owner, record_id)
                except HTTPException as exc:
                    yield _sse('error', {'status': exc.status_code, 'detail': exc.detail})
                    return
                if current.get('status') != 'processing':
                    yield _sse('complete', current)
                    return
                progress = current.get('progress') or read_live_progress(
                    config.root, run_id, created_at=current.get('created_at'), status='processing',
                )
                sig = json.dumps({k: v for k, v in progress.items() if k != 'elapsed_ms'}, ensure_ascii=False, sort_keys=True)
                now_ts = perf_counter()
                if sig != last_signature:
                    last_signature = sig
                    last_emit = now_ts
                    yield _sse('progress', progress)
                elif now_ts - last_emit >= 15.0:
                    last_emit = now_ts
                    yield ': keepalive\n\n'

        stream = StreamingResponse(event_stream(), media_type='text/event-stream', headers=headers)
        for cookie in setup_response.headers.getlist('set-cookie'):
            stream.headers.append('set-cookie', cookie)
        return stream

    @routes.get('/history/{record_id}/citations/{reference}/location')
    def citation_location(record_id: str, reference: int, request: Request, response: Response):
        owner = runner.session(request, response)
        item = detail(owner, record_id)
        citations = (item['result'] or {}).get('citations', [])
        citation = next((c for c in citations if c['ref'] == f'[{reference}]'), None)
        if not citation or not citation.get('document_id'):
            raise HTTPException(404, '没有找到该引用对应的文献。')
        location = runner.store.citation_location(record_id, citation['ref'])
        if location:
            return location
        # Legacy records may be archived concurrently with this request.
        version = item['configuration'].get('paper_index_version', '')
        try:
            pinned = paper_index.snapshot(config, version)
            with connect(pinned) as conn:
                location = resolve_location(conn, pinned.library_root, citation)
        except (HTTPException, sqlite3.Error, OSError):
            location = runner.store.citation_location(record_id, citation['ref'])
            if not location:
                raise
        if version and (not location or not location['regions']):
            location = runner.store.citation_location(record_id, citation['ref']) or location
        if not location:
            raise HTTPException(404, '这篇文献暂不可用。')
        return location

    if config.enabled and config.intake_enabled:
        from .paper_intake import router as intake_router
        routes.include_router(intake_router(config, check_origin))
    from .extraction import router as extraction_router
    routes.include_router(extraction_router(config, check_origin))
    return routes
