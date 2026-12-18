"""Explicit, JSON-only continuations for the website's single research agent.

A cooperative pause is acknowledged only between complete operations. Trace data
is a projection: it cannot stand in for messages, image bytes or dispatch state.
"""
from dataclasses import asdict
from hashlib import sha256
import json
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from ..state_io import save_state
from .question_intent import Workflow, WorkflowSchedule
from .task_coverage import CoverageItem


class InvalidCheckpoint(ValueError):
    """Resume was rejected before any model or tool was called."""


def retrieval_identity(settings):
    """Fingerprint public retrieval settings without persisting credentials."""
    return digest(settings.model_dump(mode="json", include={
        "top_k", "min_score", "context_expansion_enabled", "context_expansion_strategy",
        "context_neighbor_radius", "context_max_evidence_chars", "context_max_total_chars",
        "table_retrieval_enabled", "visual_retrieval_enabled", "visual_max_images",
        "visual_max_total_bytes", "embedding_model", "embedding_dimensions",
        "embedding_provider", "embedding_base_url", "rerank_enabled", "rerank_provider",
        "rerank_model", "rerank_base_url", "rerank_timeout_seconds",
    }))


class Snapshot(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    version: Literal[1]
    stage: Literal['collect', 'dispatch', 'finalize', 'validate']
    runtime: str
    ledger: str
    remaining: float = Field(gt=0, le=600)
    state: dict
    messages: list[dict]
    workflow: dict | None
    research: dict
    accounting: dict
    pending: dict | None


def digest(value):
    return sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                             separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def read_snapshot(path, expected, run_id, question):
    try:
        raw = path.read_bytes()
        if sha256(raw).hexdigest() != expected:
            raise InvalidCheckpoint('snapshot integrity')
        frame = Snapshot.model_validate_json(raw)
        if (frame.state['run_id'] != run_id or frame.state['question'] != question
                or (frame.stage == 'dispatch') != bool(frame.pending)):
            raise InvalidCheckpoint('snapshot identity')
        return frame
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise InvalidCheckpoint('invalid or missing snapshot') from error


def _workflow(w):
    if not w:
        return None
    return dict(tasks=[t.model_dump(mode='json') for t in w.tasks.values()],
                outputs=dict(w.outputs), evidence=dict(w.evidence), requirements=w.requirements,
                attempted=sorted(w.attempted), directories=sorted(w.directories),
                described_views=sorted(w.described_views))


def _accounting(s):
    return dict(
        tool_count=s.tool_count, search_count=s.search_count, publish_count=s.publish_count,
        coverage_retry=s.coverage_retry, format_repair_requested=s.format_repair_requested,
        registration_retry=s.registration_retry, research_submitted=s.research_submitted,
        clarify_only_workflow=s.clarify_only_workflow,
        seen=sorted(s.seen), failures=s.retries.failures, transient_counts=s.retries.transient_counts,
        scoped_queries={k: sorted(v) for k, v in s.scoped_queries.items()},
        reminders=list(s.workflow_reminders), last_workflow_snapshot=s.last_workflow_snapshot,
        delivered_refs=s.delivered_refs, references=list(s.projection.references),
        parts=[[doc, text, tid] for (doc, text), tid in s.projection.parts.items()],
    )


def _research(r):
    return dict(requirements=r.requirements, rejections=r.rejections, locked=r.locked,
                intent_scopes=r.intent_scopes, published_requirements=sorted(r.published_requirements),
                items={k: v.model_dump(mode='json') for k, v in r.items.items()},
                evidence_submissions=r.evidence_submissions, warned=list(r.warned))


class PauseController:
    def __init__(self, folder: Path, identity, evidence, resume_digest=None, *, journal=None):
        self.journal = journal
        self.path = folder / 'checkpoint.json'
        self.signal = folder.parent / (folder.name + '.pause')
        self.identity = identity
        self.evidence = evidence
        self.resume_digest = resume_digest

    def runtime(self, s):
        return digest([self.identity, asdict(s.b), s.loop.paper_directory, sorted(s.loop.allowed_tools),
                       s.state['pipeline_version'], s.goal_search])

    def before_external(self, phase):
        if self.journal:
            self.journal.mark(phase)

    def boundary(self, s, stage, pending=None):
        remaining = s.remaining()
        requested = self.signal.exists()
        if (not requested and not self.journal) or remaining <= 0:
            return False
        frame = Snapshot(
            version=1, stage=stage, pending=pending, state=s.state, messages=s.messages,
            runtime=self.runtime(s), ledger=digest(self.evidence(s.run_id)),
            remaining=remaining, workflow=_workflow(s.workflow), research=_research(s.research),
            accounting=_accounting(s),
        )
        if self.journal:
            # Keep the last committed file intact until SQLite authorizes its successor.
            pending = self.path.with_name('checkpoint.next.json')
            save_state(pending, frame.model_dump(mode='json'))
            self.journal.mark('paused' if requested else 'ready', pending)
            pending.replace(self.path)
        else:
            save_state(self.path, frame.model_dump(mode='json'))
        if not requested:
            if self.journal and self.signal.with_suffix('.handoff').exists():
                s.state.update(status='handoff', stop_reason='service_shutdown')
                return True
            return False
        s.state.update(status='paused', stop_reason='user_paused', pause_stage=stage,
                       budget_usage=dict(model=s.model_calls_used(), tools=s.tool_count,
                                         search=s.search_count, search_rounds=s.state['search_rounds']))
        s.save()
        return True

    def restore(self, s):
        frame = read_snapshot(self.path, self.resume_digest, s.run_id, s.question)
        if (frame.runtime != self.runtime(s) or frame.ledger != digest(self.evidence(s.run_id))
                or frame.remaining > s.b.total_seconds):
            raise InvalidCheckpoint('runtime or evidence changed')
        s.state = frame.state
        s.messages = frame.messages
        s.deadline = s.clock() + frame.remaining
        s.state.setdefault('resumptions', []).append(dict(
            stage=frame.stage, remaining=frame.remaining, models=s.model_calls_used(),
            tools=len(s.state['tool_calls']),
        ))
        a = frame.accounting
        for key in ('tool_count', 'search_count', 'publish_count', 'coverage_retry',
                    'format_repair_requested', 'registration_retry', 'research_submitted',
                    'clarify_only_workflow', 'delivered_refs', 'last_workflow_snapshot'):
            setattr(s, key, a[key])
        s.seen = set(a['seen'])
        s.scoped_queries = {k: set(v) for k, v in a['scoped_queries'].items()}
        s.retries.failures = [tuple(f) for f in a['failures']]
        s.retries.transient_counts = a['transient_counts']
        s.projection.parts = {(doc, text): tid for doc, text, tid in a['parts']}
        s.projection.references = {tuple(ref) for ref in a['references']}
        s.workflow_reminders = {tuple((task, tuple(keys)) for task, keys in todo)
                                for todo in a['reminders']}
        if frame.workflow:
            data = frame.workflow
            plan = Workflow(type='workflow', tasks=data['tasks'])
            w = s.workflow = WorkflowSchedule(plan)
            w.outputs.update(data['outputs'])
            w.evidence.update({task: {ref: tuple(pair) for ref, pair in records.items()}
                               for task, records in data['evidence'].items()})
            w.requirements = data['requirements']
            w.attempted = set(data['attempted'])
            w.directories = set(data['directories'])
            w.described_views = set(data['described_views'])
        r, saved = s.research, frame.research
        r.requirements = saved['requirements']
        r.rejections = saved['rejections']
        r.locked = saved['locked']
        r.intent_scopes = saved['intent_scopes']
        r.published_requirements = set(saved['published_requirements'])
        r.items = {k: CoverageItem.model_validate(v) for k, v in saved['items'].items()}
        r.evidence_submissions = saved['evidence_submissions']
        r.warned = {(redirect, search, tuple(targets)) for redirect, search, targets in saved['warned']}
        if 'task_contract' in s.state:
            s.state['task_contract'].update(requirements=r.requirements, rejected=r.rejections)
        s.resume_dispatch = frame.pending
        s.save()
        # Consume only after restoration succeeds and before any paid call can run.
        # An initialization failure leaves the original file available for retry.
        if self.journal:
            # A new boundary or an in-flight marker will supersede this one.
            self.journal.mark('ready', self.path)
        else:
            self.path.unlink()
        return frame.stage
