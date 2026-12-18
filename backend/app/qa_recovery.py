"""Reconcile one interrupted web turn without rerunning an uncertain operation."""
from datetime import datetime
import json
from time import monotonic

from filelock import Timeout

from literature_rag.application.agent_checkpoint import InvalidCheckpoint, read_snapshot
from literature_rag.application.agent_recovery import RecoveryJournal, checksum, execution_lock

from .agent_answer import adapt_saved_run, pause_signal, web_run_folder


def interrupted(reason):
    return dict(status='interrupted', reason_code=reason)


def reconcile(store, job, question, *, timeout, timed_out=False):
    """Return a terminal result, or None with a committed restart authorization."""
    rid = job.run_id
    folder = web_run_folder(rid)
    lock = execution_lock(folder)
    deadline = monotonic() + timeout
    # A restarted API can encounter a surviving worker. Give it the opportunity
    # to finish, but never dispatch while another process owns this run.
    while not job.cancelling:
        if job.closing:
            return None
        try:
            lock.acquire(timeout=.2)
            break
        except Timeout:
            if monotonic() >= deadline:
                return interrupted('recovery_busy')
    else:
        return interrupted('user_cancelled')
    try:
        journal = RecoveryJournal(store.path, rid)
        entry = journal.read()
        if not entry or entry['phase'] == 'cancelled':
            return interrupted('service_restarted')
        pause_signal(rid).with_suffix('.handoff').unlink(missing_ok=True)
        phase = entry['phase']
        if job.recover_since:
            elapsed = entry['updated'] - datetime.fromisoformat(job.recover_since).timestamp()
            job.previous_ms += max(0, round(elapsed * 1000))
            job.recover_since = None
        if phase == 'finished':
            path = folder / 'state.json'
            if checksum(path) != entry['digest']:
                return interrupted('recovery_invalid')
            state = json.loads(path.read_bytes())
            if (state.get('run_id') != rid or state.get('question') != question
                    or state.get('status') not in ('completed', 'partial', 'failed')):
                return interrupted('recovery_invalid')
            return adapt_saved_run(state, rid, job.previous_ms)
        if phase in ('model', 'tools'):
            return interrupted('recovery_uncertain')
        if timed_out and phase != 'paused':
            # A hard deadline cannot authorize another dispatch.
            from fastapi import HTTPException
            raise HTTPException(504, '文献问答超时。')
        if phase not in ('ready', 'paused', 'restoring', 'resuming'):
            return interrupted('service_restarted')
        digest = entry['digest']
        path = folder / 'checkpoint.json'
        try:
            read_snapshot(path, digest, rid, question)
        except InvalidCheckpoint:
            # SQLite committed but promotion of the staged file was interrupted.
            pending = folder / 'checkpoint.next.json'
            read_snapshot(pending, digest, rid, question)
            pending.replace(path)
        if phase == 'paused' or job.pausing or pause_signal(rid).exists():
            return dict(status='paused', pause_digest=digest, reason_code='user_paused')
        if phase != 'ready' or entry['attempts']:
            reason = 'recovery_limit' if entry['attempts'] else 'resume_start_failed'
            return dict(status='paused', pause_digest=digest, reason_code=reason)
        if not journal.claim(digest):
            return interrupted('service_restarted')
        job.resume_digest = digest
        store.recovering(job.record_id, job.previous_ms)
        return None
    except (InvalidCheckpoint, OSError, ValueError, TypeError, KeyError):
        return interrupted('recovery_invalid')
    finally:
        lock.release()
