"""Private benchmark API and one durable evaluation queue per installation."""

import json
import logging
import os
import signal
import sqlite3
import subprocess
import sys
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from secrets import compare_digest
from threading import Event, Lock, Thread
from time import perf_counter, sleep
from typing import Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Request
from filelock import FileLock, Timeout
from pydantic import BaseModel, ConfigDict, Field

from .agent_answer import run_agent_answer, track_agent_processes
from .evaluation_catalog import (
    GROUPS, ROOT, Suite, cases, database_snapshot, extension_cases, fingerprint, holdout_cases, holdout_v2_cases,
    read_json, runtime_manifest, runtime_matches,
)
from .evaluation_telemetry import TELEMETRY_VERSION, breakdown, observations
from .evaluation_system import SystemRuns, SystemSelection
from .literature import LiteratureSettings
from literature_rag.application.tools import encode

ACTIVE = {"queued", "answering", "scoring"}
RETRYABLE_STATUSES = {"answer_failed", "interrupted", "setup_failed"}
MAX_CONCURRENT_CASES = 7
logger = logging.getLogger(__name__)


def now():
    return datetime.now(timezone.utc).isoformat()


def planning_reference(spec, candidate=None):
    reference = spec.get("reference", {})
    if "holdout" in spec:
        # Keep the planning annotations separate from the reference sent to the judge.
        return spec["holdout"].get("planning", reference)
    if ("intent_requirements" not in reference and candidate
            and candidate["question"] == spec.get("question") and candidate["group"] == spec.get("group")):
        return dict(reference, intent_requirements=candidate["reference"]["intent_requirements"])
    return reference


def deepseek_usage(answer):
    total = 0
    incomplete = False
    for call in answer.get("model_calls", []):
        model = call.get("model") or answer.get("model") or ""
        if "deepseek" not in model.lower():
            continue
        usage = call.get("usage") or {}
        tokens = usage.get("total_tokens")
        if tokens is None:
            prompt = usage.get("prompt_tokens")
            if prompt is None:
                prompt = usage.get("input_tokens")
            completion = usage.get("completion_tokens")
            if completion is None:
                completion = usage.get("output_tokens")
            if type(prompt) is int and prompt >= 0 and type(completion) is int and completion >= 0:
                tokens = prompt + completion
        if type(tokens) is not int or tokens < 0:
            incomplete = True
        else:
            total += tokens
    return total, incomplete


def parse_answer(raw):
    if not raw:
        return None
    if isinstance(raw, dict):
        return raw
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        return None
    return parsed if isinstance(parsed, dict) else None


def answer_complete(answer, *, first_round=False):
    data = parse_answer(answer)
    if not data or data.get("status") != "completed":
        return False
    if first_round:
        return True
    text = data.get("answer")
    return isinstance(text, str) and bool(text.strip())


def row_answer_complete(row, *, first_round=False):
    if "answer" in row.keys():
        return answer_complete(row["answer"], first_round=first_round)
    if row["answer_status"] != "completed":
        return False
    if first_round:
        return True
    text = row["answer_text"]
    return isinstance(text, str) and bool(text.strip())


def row_can_retry(row, *, first_round=False):
    return row["status"] in RETRYABLE_STATUSES and not row_answer_complete(row, first_round=first_round)


def row_can_rescore(row, *, first_round=False):
    return not first_round and row_answer_complete(row, first_round=False)


def _terminate_process_tree(proc):
    if proc.poll() is not None:
        return
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except (OSError, subprocess.SubprocessError):
            try:
                proc.kill()
            except OSError:
                pass
    else:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except OSError:
            try:
                proc.terminate()
            except OSError:
                pass
        try:
            proc.wait(timeout=2)
            return
        except (OSError, subprocess.TimeoutExpired):
            pass
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            try:
                proc.kill()
            except OSError:
                pass
    try:
        proc.wait(timeout=2)
    except (OSError, subprocess.TimeoutExpired):
        pass


class Selection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ids: list[str] = Field(min_length=1, max_length=80)


class RunSelection(Selection):
    suite: Suite = "regression"
    run_mode: Literal["full", "first_round"] = "full"


class Calibration(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, allow_inf_nan=False)
    score: float = Field(ge=0, le=100)
    reason: str = Field(min_length=1, max_length=4000)


class EvaluationQueue:
    def __init__(self, config, path=None, *, answer=run_agent_answer, snapshot=database_snapshot):
        self.config = config
        self.path = path or config.root / "evaluation.sqlite3"
        self.lock = FileLock(str(self.path.with_suffix(".lock")), thread_local=False)
        self.answer = answer
        self.snapshot = snapshot
        self.snapshot_lock = Lock()
        self.wake = Event()
        self.stop = Event()
        self._proc_lock = Lock()
        self._active_procs = set()
        self._pending_interrupts_lock = Lock()
        self._pending_interrupts = {}
        self.system = SystemRuns(self)

    @contextmanager
    def db(self, *, immediate=False):
        conn = sqlite3.connect(self.path, timeout=10, isolation_level=None if immediate else "")
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA busy_timeout=10000")
            if immediate:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    yield conn
                except BaseException:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                    raise
                else:
                    if conn.in_transaction:
                        conn.execute("COMMIT")
            else:
                with conn:
                    yield conn
        finally:
            conn.close()

    def initialize(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.db() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS batches (
                    id TEXT PRIMARY KEY, created_at TEXT NOT NULL, parent TEXT,
                    manifest TEXT NOT NULL, snapshot TEXT
                );
                CREATE TABLE IF NOT EXISTS evaluations (
                    batch TEXT NOT NULL REFERENCES batches(id), id TEXT NOT NULL, position INTEGER NOT NULL,
                    spec TEXT NOT NULL, status TEXT NOT NULL, run_id TEXT, error TEXT,
                    duration_ms INTEGER, answer TEXT, grade TEXT,
                    deepseek_tokens INTEGER NOT NULL DEFAULT 0, deepseek_usage_incomplete INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY(batch,id)
                );
                CREATE TABLE IF NOT EXISTS calibrations (
                    batch TEXT NOT NULL, id TEXT NOT NULL, timestamp TEXT NOT NULL,
                    score REAL NOT NULL, reason TEXT NOT NULL,
                    FOREIGN KEY(batch,id) REFERENCES evaluations(batch,id)
                );
            """)
            db.execute("BEGIN IMMEDIATE")
            self.system.initialize(db)
            batch_columns = {row["name"] for row in db.execute("PRAGMA table_info(batches)")}
            if "suite" not in batch_columns:
                db.execute("ALTER TABLE batches ADD COLUMN suite TEXT NOT NULL DEFAULT 'regression'")
            if "run_mode" not in batch_columns:
                db.execute("ALTER TABLE batches ADD COLUMN run_mode TEXT NOT NULL DEFAULT 'full'")
            columns = {row["name"] for row in db.execute("PRAGMA table_info(evaluations)")}
            if "telemetry" not in columns:
                db.execute("ALTER TABLE evaluations ADD COLUMN telemetry TEXT")
            if "grading_duration_ms" not in columns:
                db.execute("ALTER TABLE evaluations ADD COLUMN grading_duration_ms INTEGER")
            if "deepseek_tokens" not in columns:
                db.execute("ALTER TABLE evaluations ADD COLUMN deepseek_tokens INTEGER NOT NULL DEFAULT 0")
                db.execute("ALTER TABLE evaluations ADD COLUMN deepseek_usage_incomplete INTEGER NOT NULL DEFAULT 0")
                # Rescoring copies the parent's answer and run ID without calling DeepSeek again.
                original_answers = db.execute("""SELECT e.batch, e.id, e.answer FROM evaluations e
                    JOIN batches b ON b.id=e.batch WHERE e.answer IS NOT NULL AND NOT EXISTS (
                        SELECT 1 FROM evaluations p WHERE p.batch=b.parent AND p.id=e.id AND p.run_id=e.run_id
                    )""")
                db.executemany("""UPDATE evaluations SET deepseek_tokens=?, deepseek_usage_incomplete=?
                    WHERE batch=? AND id=?""",
                    ((*deepseek_usage(json.loads(row["answer"])), row["batch"], row["id"]) for row in original_answers))

    def start(self):
        if self.config.engine != "agent" or not self.config.enabled:
            return
        self.initialize()
        self.thread = Thread(target=self.work, daemon=True, name="evaluation-worker")
        self.thread.start()

    def close(self):
        with self._proc_lock:
            self.stop.set()
            procs = list(self._active_procs)
        self.wake.set()
        for proc in procs:
            _terminate_process_tree(proc)
        if hasattr(self, "thread"):
            self.thread.join(timeout=5)
        with self._proc_lock:
            remaining = list(self._active_procs)
        for proc in remaining:
            _terminate_process_tree(proc)

    def _register_proc(self, proc):
        with self._proc_lock:
            if self.stop.is_set():
                _terminate_process_tree(proc)
                raise RuntimeError("Evaluation queue is stopping")
            self._active_procs.add(proc)

    def _unregister_proc(self, proc):
        with self._proc_lock:
            self._active_procs.discard(proc)

    def run_subprocess(self, args, *, cwd=None, env=None, input_text=None, timeout=None, check=False):
        kwargs = dict(
            cwd=cwd,
            env=env,
            stdin=subprocess.PIPE if input_text is not None else None,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        )
        if os.name == "nt":
            kwargs["creationflags"] = (
                getattr(subprocess, "CREATE_NO_WINDOW", 0)
                | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            )
        else:
            kwargs["start_new_session"] = True
        with self._proc_lock:
            if self.stop.is_set():
                raise RuntimeError("Evaluation queue is stopping")
            proc = subprocess.Popen(args, **kwargs)
            self._active_procs.add(proc)
        try:
            try:
                stdout, stderr = proc.communicate(input=input_text, timeout=timeout)
            except subprocess.TimeoutExpired:
                _terminate_process_tree(proc)
                try:
                    proc.communicate(timeout=2)
                except (OSError, subprocess.SubprocessError):
                    pass
                raise
            except BaseException:
                _terminate_process_tree(proc)
                try:
                    proc.communicate(timeout=2)
                except (OSError, subprocess.SubprocessError):
                    pass
                raise
            completed = subprocess.CompletedProcess(args, proc.returncode, stdout, stderr)
            if check and completed.returncode != 0:
                raise subprocess.CalledProcessError(completed.returncode, args, output=stdout, stderr=stderr)
            return completed
        finally:
            if proc.poll() is None:
                _terminate_process_tree(proc)
            self._unregister_proc(proc)

    def create(self, selected, *, suite="regression", run_mode="full", parent=None, copied=None, snapshot=None):
        batch = uuid4().hex
        manifest = runtime_manifest(self.config)
        manifest["cases_hash"] = fingerprint(selected)
        with self.db(immediate=True) as db:
            db.execute("INSERT INTO batches(id,created_at,parent,manifest,snapshot,suite,run_mode) VALUES(?,?,?,?,?,?,?)",
                       (batch, now(), parent, encode(manifest), snapshot, suite, run_mode))
            db.executemany(
                "INSERT INTO evaluations(batch,id,position,spec,status,run_id,duration_ms,answer,telemetry) VALUES(?,?,?,?,?,?,?,?,?)",
                ((batch, case["id"], i, encode(case), "queued", previous["run_id"] if previous else None,
                  previous["duration_ms"] if previous else None, previous["answer"] if previous else None,
                  previous["telemetry"] if previous else None)
                 for i, case in enumerate(selected) for previous in [(copied or {}).get(case["id"])]),
            )
        self.wake.set()
        return batch

    SUMMARY_FIELDS = """e.id, e.status, e.error, e.run_id, e.duration_ms,
            COALESCE(e.grading_duration_ms, json_extract(e.grade, '$.duration_ms')) AS grading_duration_ms,
            json_extract(e.spec, '$.group') AS group_name, json_extract(e.spec, '$.category') AS category,
            json_extract(e.grade, '$.score') AS original_score, json_extract(e.grade, '$.metrics') AS metrics_json,
            json_extract(e.answer, '$.status') AS answer_status, json_extract(e.answer, '$.answer') AS answer_text"""

    def case_rows(self, db, batch, *, full=False, key=None):
        fields = "e.*" if full else self.SUMMARY_FIELDS
        return db.execute(f"""SELECT {fields}, c.score AS calibrated_score FROM evaluations e
            LEFT JOIN calibrations c ON c.rowid=(SELECT max(rowid) FROM calibrations
                WHERE batch=e.batch AND id=e.id) WHERE e.batch=? AND (? IS NULL OR e.id=?)
                ORDER BY position""", (batch, key, key)).fetchall()

    def batch(self, db, batch):
        row = db.execute("SELECT * FROM batches WHERE id=?", (batch,)).fetchone()
        if row is None:
            raise HTTPException(404, "评测批次不存在。")
        return row

    def summary(self, row, *, first_round=False, batch_active=False):
        if "spec" in row.keys():
            spec = json.loads(row["spec"])
            grade = json.loads(row["grade"]) if row["grade"] else {}
        else:
            spec = dict(group=row["group_name"], category=row["category"])
            grade = dict(score=row["original_score"], metrics=json.loads(row["metrics_json"] or "{}"))
        return dict(id=row["id"], group=spec["group"], category=spec["category"],
                    status=row["status"], error=row["error"], duration_ms=row["duration_ms"], run_id=row["run_id"],
                    grading_duration_ms=row["grading_duration_ms"] if row["grading_duration_ms"] is not None else grade.get("duration_ms"),
                    score=grade.get("score"), calibrated_score=row["calibrated_score"], metrics=grade.get("metrics", {}),
                    can_retry=(not batch_active) and row_can_retry(row, first_round=first_round),
                    can_rescore=(not batch_active) and row_can_rescore(row, first_round=first_round))

    def telemetry(self, db, batch, key=None):
        missing = db.execute("""SELECT id, spec, answer FROM evaluations WHERE batch=? AND answer IS NOT NULL
            AND json_extract(telemetry, '$.version') IS NOT ? AND (? IS NULL OR id=?)""",
                             (batch, TELEMETRY_VERSION, key, key)).fetchall()
        references = {item["id"]: item for item in (*cases(), *extension_cases())} if missing else {}
        for row in missing:
            spec = json.loads(row["spec"])
            reference = planning_reference(spec, references.get(row["id"]))
            data = observations(json.loads(row["answer"]), reference)
            db.execute("""UPDATE evaluations SET telemetry=? WHERE batch=? AND id=?
                AND json_extract(telemetry, '$.version') IS NOT ?""", (encode(data), batch, row["id"], TELEMETRY_VERSION))
        return {row["id"]: json.loads(row["telemetry"]) for row in db.execute(
            "SELECT id, telemetry FROM evaluations WHERE batch=? AND telemetry IS NOT NULL AND (? IS NULL OR id=?)",
            (batch, key, key),
        )}

    def detail(self, batch, *, include_metrics=True):
        with self.db() as db:
            run = self.batch(db, batch)
            telemetry = self.telemetry(db, batch) if include_metrics else None
            return self._details(db, [run], telemetry={batch: telemetry})[0]

    def history(self, suite, *, limit=100):
        """Run summaries for the listing page over one connection and a fixed number of queries."""
        with self.db() as db:
            runs = db.execute("SELECT * FROM batches WHERE suite=? ORDER BY created_at DESC LIMIT ?",
                              (suite, limit)).fetchall()
            return self._details(db, runs)

    def _details(self, db, runs, *, telemetry=None):
        """Build run details for several batches at once; telemetry maps batch -> metrics (None skips them)."""
        if not runs:
            return []
        telemetry = telemetry or {}
        ids = [run["id"] for run in runs]
        marks = ",".join("?" * len(ids))
        rows = {key: [] for key in ids}
        for row in db.execute(f"""SELECT e.batch AS batch_id, {self.SUMMARY_FIELDS}, c.score AS calibrated_score
                FROM evaluations e LEFT JOIN calibrations c ON c.rowid=(SELECT max(rowid) FROM calibrations
                    WHERE batch=e.batch AND id=e.id) WHERE e.batch IN ({marks})
                ORDER BY e.batch, e.position""", ids):
            rows[row["batch_id"]].append(row)
        usage = {row["batch"]: row for row in db.execute(f"""SELECT batch,
                COALESCE(SUM(deepseek_tokens), 0) AS total_tokens,
                MAX(deepseek_usage_incomplete OR
                    (status IN ('answer_failed','interrupted') AND run_id IS NOT NULL AND answer IS NULL)
                ) AS incomplete FROM evaluations WHERE batch IN ({marks}) GROUP BY batch""", ids)}
        # Ancestors are needed to find the batch that originally produced reused answers.
        chain = f"""WITH RECURSIVE chain(id) AS (
                SELECT id FROM batches WHERE id IN ({marks})
                UNION SELECT b.parent FROM batches b JOIN chain ON b.id=chain.id WHERE b.parent IS NOT NULL)"""
        known = {row["id"]: row for row in db.execute(
            chain + " SELECT id, parent, manifest FROM batches WHERE id IN (SELECT id FROM chain)", ids)}
        reused = {row["batch"] for row in db.execute(chain + """
            SELECT DISTINCT child.batch AS batch FROM evaluations child
            JOIN batches b ON b.id=child.batch
            JOIN evaluations parent ON parent.batch=b.parent AND parent.id=child.id AND parent.run_id=child.run_id
            WHERE child.batch IN (SELECT id FROM chain)""", ids)}
        result = []
        for run in runs:
            origin = run
            while origin["parent"] and origin["id"] in reused:
                if origin["parent"] not in known:
                    raise HTTPException(404, "评测批次不存在。")
                origin = known[origin["parent"]]
            total = usage.get(run["id"])
            result.append(self._run_detail(
                run, origin, rows[run["id"]],
                dict(total_tokens=total["total_tokens"] if total else 0,
                     incomplete=bool(total["incomplete"]) if total else False),
                telemetry.get(run["id"])))
        return result

    def _run_detail(self, run, origin, rows, usage, telemetry):
        include_metrics = telemetry is not None
        snapshot = json.loads(run["snapshot"]) if run["snapshot"] else {}
        manifest = json.loads(origin["manifest"])
        scoring_manifest = json.loads(run["manifest"])
        manifest["cases_hash"] = scoring_manifest.get("cases_hash")
        first_round = run["run_mode"] == "first_round"
        batch_active = any(row["status"] in ACTIVE for row in rows)
        case_summaries = [self.summary(row, first_round=first_round, batch_active=batch_active) for row in rows]
        return dict(id=run["id"], created_at=run["created_at"], parent=run["parent"], suite=run["suite"], run_mode=run["run_mode"],
                    manifest=manifest, scoring_manifest=scoring_manifest,
                    database_fingerprint=snapshot.get("fingerprint"),
                    deepseek_usage=usage,
                    can_retry=(not batch_active) and any(item["can_retry"] for item in case_summaries),
                    can_rescore=(not batch_active) and any(item["can_rescore"] for item in case_summaries),
                    cases=case_summaries, telemetry=breakdown(case_summaries, telemetry) if include_metrics else None)

    def detail_case(self, batch, key):
        with self.db() as db:
            run = self.batch(db, batch)
            row = next(iter(self.case_rows(db, batch, full=True, key=key)), None)
            if row is None:
                raise HTTPException(404, "本轮未运行该题。")
            batch_active = db.execute(
                "SELECT 1 FROM evaluations WHERE batch=? AND status IN ('queued','answering','scoring') LIMIT 1",
                (batch,),
            ).fetchone() is not None
            reviews = db.execute("SELECT timestamp,score,reason FROM calibrations WHERE batch=? AND id=? ORDER BY rowid",
                                 (batch, key)).fetchall()
            telemetry = self.telemetry(db, batch, key).get(key)
        spec = json.loads(row["spec"])
        snapshot = json.loads(run["snapshot"]) if run["snapshot"] else {}
        private = run["suite"] in {"holdout", "holdout_v2"}
        first_round = run["run_mode"] == "first_round"
        candidate = None if private or spec["reference"].get("intent_requirements") else next(
            (case for case in (*cases(), *extension_cases()) if case["id"] == key), None)
        return dict(**self.summary(row, first_round=first_round, batch_active=batch_active),
                    question=spec["question"], reference={} if private else planning_reference(spec, candidate),
                    reference_results=[] if private else snapshot.get("references", {}).get(key, []),
                    answer=json.loads(row["answer"]) if row["answer"] else None,
                    grade=json.loads(row["grade"]) if row["grade"] else None, calibrations=[dict(x) for x in reviews],
                    telemetry=telemetry)

    def rerun(self, batch, mode, ids=None, *, require_jev=None):
        with self.db() as db:
            parent = self.batch(db, batch)
            rows = self.case_rows(db, batch, full=True)
        if any(row["status"] in ACTIVE for row in rows):
            raise HTTPException(409, "本轮还在执行。")
        first_round = parent["run_mode"] == "first_round"
        if mode == "rescore":
            if first_round:
                raise HTTPException(422, "仅首轮评测无终稿评分可重跑。")
            if ids is not None:
                if isinstance(ids, (list, tuple)):
                    keys = set(ids)
                    if len(keys) != len(ids):
                        raise HTTPException(422, "题目编号重复。")
                else:
                    keys = set(ids)
                by_id = {row["id"]: row for row in rows}
                if not keys or not keys <= by_id.keys():
                    raise HTTPException(422, "题目编号不存在于该批次中。")
                selected_rows = [row for row in rows if row["id"] in keys]
                if any(not answer_complete(row["answer"], first_round=False) for row in selected_rows):
                    raise HTTPException(422, "所选题目包含尚未完成作答的记录，无法只重跑评分。")
                rows = selected_rows
            else:
                rows = [row for row in rows if answer_complete(row["answer"], first_round=False)]
        else:
            if first_round and (parent["suite"] not in {"regression", "extension"} or self.config.agent_architecture != "single"):
                raise HTTPException(422, "仅首轮评测适用于单 Agent 的开发回归或开发扩展题。")
            rows = [row for row in rows if row_can_retry(row, first_round=first_round)]
        if not rows:
            raise HTTPException(422, "没有符合条件的题目。")
        selected = [json.loads(row["spec"]) for row in rows]
        if self.config.agent_architecture != "single" and any(case["group"] == "intent" for case in selected):
            raise HTTPException(422, "意图与工具边界题需要使用单 Agent 架构。")
        if require_jev is not None and not first_round:
            require_jev()
        return self.create(selected, suite=parent["suite"], run_mode=parent["run_mode"], parent=batch,
                           copied={row["id"]: row for row in rows} if mode == "rescore" else None,
                           snapshot=parent["snapshot"] if mode == "rescore" else None)

    def update(self, row, **values):
        assignments = ", ".join(field + "=?" for field in values)
        with self.db(immediate=True) as db:
            db.execute(f"UPDATE evaluations SET {assignments} WHERE batch=? AND id=?",
                       (*values.values(), row["batch"], row["id"]))

    def claim_cases(self, limit):
        if limit <= 0 or self.stop.is_set():
            return []
        with self.db(immediate=True) as db:
            rows = db.execute("""SELECT e.*, b.manifest, b.snapshot, b.run_mode FROM evaluations e
                JOIN batches b ON b.id=e.batch WHERE e.status='queued'
                ORDER BY b.created_at, e.position LIMIT ?""", (limit,)).fetchall()
            claimed = []
            for row in rows:
                next_status = "scoring" if row["answer"] else "answering"
                updated = db.execute(
                    "UPDATE evaluations SET status=? WHERE batch=? AND id=? AND status='queued'",
                    (next_status, row["batch"], row["id"]),
                )
                if updated.rowcount == 1:
                    claimed.append(dict(row, status=next_status))
            return claimed

    def _release_unstarted(self, rows):
        if not rows:
            return
        try:
            with self.db(immediate=True) as db:
                for row in rows:
                    db.execute(
                        "UPDATE evaluations SET status='queued' WHERE batch=? AND id=? AND status=?",
                        (row["batch"], row["id"], row["status"]),
                    )
        except sqlite3.OperationalError as error:
            logger.error("Failed to release unstarted evaluation cases: %s", error)

    def _mark_interrupted(self, row, error_text):
        for attempt in range(5):
            try:
                self.update(row, status="interrupted", error=error_text)
                return True
            except sqlite3.OperationalError:
                if attempt < 4:
                    sleep(0.1 * (attempt + 1))
        with self._pending_interrupts_lock:
            self._pending_interrupts[(row["batch"], row["id"])] = (row, error_text)
        return False

    def _flush_pending_interrupts(self):
        with self._pending_interrupts_lock:
            pending = list(self._pending_interrupts.items())
        for key, (row, error_text) in pending:
            try:
                self.update(row, status="interrupted", error=error_text)
            except sqlite3.OperationalError:
                break
            with self._pending_interrupts_lock:
                self._pending_interrupts.pop(key, None)

    def work(self):
        while not self.stop.is_set():
            try:
                self.lock.acquire(timeout=0)
                break
            except Timeout:
                self.stop.wait(.5)
        else:
            return
        running = {}
        try:
            with self.db(immediate=True) as db:
                self.system.recover(db)
                stuck = db.execute(
                    "SELECT batch, id, status, answer FROM evaluations WHERE status IN ('answering','scoring')"
                ).fetchall()
                for item in stuck:
                    if item["status"] == "scoring" and answer_complete(item["answer"], first_round=False):
                        message = "评分期间工作进程重启，可只重跑评分。"
                    else:
                        message = "工作进程重启，请按需补跑。"
                    db.execute(
                        "UPDATE evaluations SET status='interrupted', error=? WHERE batch=? AND id=? AND status=?",
                        (message, item["batch"], item["id"], item["status"]),
                    )
            while not self.stop.is_set():
                self.wake.clear()
                self._flush_pending_interrupts()
                running = {key: work for key, work in running.items() if not work[1].is_set()}
                # Run timing probes alone, between question batches. Drain existing
                # work before measuring and leave pending questions in the queue.
                try:
                    if not running and self.system.run_next():
                        continue
                    if running:
                        with self.db() as db:
                            pending = db.execute("SELECT 1 FROM system_runs WHERE status='queued'").fetchone()
                        if pending:
                            self.wake.wait(1)
                            continue
                except sqlite3.OperationalError as exc:
                    logger.warning("System evaluation queue unavailable: %s", exc)
                    self.wake.wait(2)
                    continue
                slots = MAX_CONCURRENT_CASES - len(running)
                if slots > 0:
                    try:
                        claimed = self.claim_cases(slots)
                    except sqlite3.OperationalError as error:
                        logger.error("Evaluation queue claim failed: %s", error)
                        claimed = []
                    for index, row in enumerate(claimed):
                        if self.stop.is_set() or len(running) >= MAX_CONCURRENT_CASES:
                            self._release_unstarted(claimed[index:])
                            break
                        key = (row["batch"], row["id"])
                        if key in running:
                            continue
                        done = Event()
                        thread = Thread(target=self.run_work_item, args=(row, done),
                                        daemon=True, name="evaluation-case")
                        try:
                            thread.start()
                        except RuntimeError as error:
                            logger.error("Failed to start evaluation worker for %s/%s: %s", row["batch"], row["id"], error)
                            self._release_unstarted(claimed[index:])
                            break
                        running[key] = (thread, done)
                self.wake.wait(2)
        finally:
            for thread, _ in running.values():
                thread.join(timeout=3)
            self._flush_pending_interrupts()
            self.lock.release()

    def run_work_item(self, row, done):
        try:
            self.run_case(row)
        except Exception as error:
            logger.error("Evaluation case %s/%s failed: %s", row["batch"], row["id"], type(error).__name__)
            self._mark_interrupted(row, type(error).__name__)
        finally:
            done.set()
            self.wake.set()

    def prepare_snapshot(self, batch):
        with self.snapshot_lock:
            with self.db() as db:
                saved = self.batch(db, batch)["snapshot"]
                if saved:
                    return json.loads(saved)
                selected = [json.loads(item["spec"]) for item in
                            db.execute("SELECT spec FROM evaluations WHERE batch=? ORDER BY position", (batch,))]
            snapshot = self.snapshot(selected)
            with self.db(immediate=True) as db:
                db.execute("UPDATE batches SET snapshot=? WHERE id=?", (encode(snapshot), batch))
            return snapshot

    def run_case(self, row):
        first_round = "run_mode" in row.keys() and row["run_mode"] == "first_round"
        try:
            config = self.config
            spec = json.loads(row["spec"])
            uses_database = not first_round and (
                spec["group"] in {"sql", "mixed"}
                or bool(spec.get("reference", {}).get("reference_sql"))
                or bool(spec.get("reference", {}).get("sql_references"))
                or bool((spec.get("reference", {}).get("trace_rules") or {}).get("require_sql_catalog"))
            )
            frozen = json.loads(row["manifest"])
            manifest = runtime_manifest(config)
            if not runtime_matches(frozen, manifest):
                raise ValueError("Agent 或文献索引发生变化。请新建评测。")
            snapshot = json.loads(row["snapshot"]) if row["snapshot"] else None
            if uses_database and not row["answer"]:
                if snapshot is None:
                    snapshot = self.prepare_snapshot(row["batch"])
                if self.snapshot([])["fingerprint"] != snapshot["fingerprint"]:
                    raise ValueError("实验数据已变化。请新建评测。")
        except Exception as error:
            self.update(row, status="setup_failed", error=str(error) if isinstance(error, ValueError) else type(error).__name__)
            return

        if row["answer"]:
            result = json.loads(row["answer"])
        else:
            run_id = "eval-" + uuid4().hex
            self.update(row, status="answering", run_id=run_id)
            start = perf_counter()
            try:
                with self.trace(run_id, row["id"]), track_agent_processes(self._register_proc, self._unregister_proc):
                    options = {"first_round_only": True} if first_round else {}
                    record = self.answer(config, spec["prompt"], run_id=run_id, **options)
                result = dict(record["agent_run"], evidence=record["agent_evidence"],
                              tool_trace=record["agent_tool_trace"])
                link = ROOT / ".rag-data/agent-runs" / run_id / "langfuse.json"
                try:
                    if link.is_file():
                        result["langfuse"] = read_json(link)
                except (OSError, ValueError):
                    pass
                result.update(case_id=spec["id"], end_to_end_ms=round((perf_counter() - start) * 1000))
                if uses_database:
                    result["database_verified"] = False
                complete = answer_complete(result, first_round=first_round)
                # The first-round report measures the model request, excluding startup and trace flush.
                model_calls = result.get("model_calls", [])
                duration = (model_calls[0].get("duration_ms") if model_calls else None) if first_round else result["end_to_end_ms"]
                tokens, incomplete = deepseek_usage(result)
                self.update(row, answer=encode(result), duration_ms=duration,
                            telemetry=encode(observations(result, planning_reference(spec))),
                            deepseek_tokens=tokens, deepseek_usage_incomplete=incomplete,
                            status=("planned" if first_round else "scoring") if complete else "answer_failed",
                            error=None if complete else (result.get("stop_reason") or "Agent 未完成"))
                if first_round or not complete:
                    return
                if self.stop.is_set():
                    self.update(row, status="interrupted", error="评分期间工作进程重启，可只重跑评分。")
                    return
            except Exception as error:
                if self.stop.is_set():
                    self.update(row, status="interrupted", error="工作进程重启，请按需补跑。")
                else:
                    self.update(row, status="answer_failed", error=type(error).__name__,
                                duration_ms=None if first_round else round((perf_counter() - start) * 1000))
                return
        self.update(row, status="scoring")
        grading_started = None
        try:
            if result.get("database_verified") is False:
                if self.snapshot([])["fingerprint"] != snapshot["fingerprint"]:
                    result.update(status="failed", stop_reason="database_changed_during_run")
                    self.update(row, status="answer_failed", error=result["stop_reason"], answer=encode(result))
                    return
                result["database_verified"] = True
                self.update(row, answer=encode(result))
            references = (snapshot or {}).get("references", {}).get(spec["id"], [])
            grading_started = perf_counter()
            scored = self.grade(spec, result, references)
            grading_duration = round((perf_counter() - grading_started) * 1000)
            if "error" in scored:
                self.update(row, status="score_failed", error=scored["error"], grading_duration_ms=grading_duration)
            else:
                scored["duration_ms"] = grading_duration
                self.update(row, status="scored", grade=encode(scored), error=None, grading_duration_ms=grading_duration)
        except Exception as error:
            if self.stop.is_set():
                self.update(row, status="interrupted", error="评分期间工作进程重启，可只重跑评分。")
            else:
                self.update(row, status="score_failed", error=type(error).__name__,
                            grading_duration_ms=round((perf_counter() - grading_started) * 1000) if grading_started is not None else None)

    @staticmethod
    @contextmanager
    def trace(run_id, case_id):
        from .qa_tracing import step
        with step("evaluation.answer", run_id=run_id, case_id=case_id):
            yield

    def grade(self, spec, result, references):
        packet = {"case": spec, "result": result, "library": str(self.config.library_root), "references": references}
        completed = self.run_subprocess(
            [sys.executable, "-X", "utf8", str(ROOT / "backend/eval_runtime/evaluation_web_grade.py")],
            cwd=ROOT, input_text=encode(packet), timeout=620, check=True,
        )
        return json.loads(completed.stdout)


def router(config=None, admin_token=None):
    config = config or LiteratureSettings()
    from dotenv import dotenv_values

    options = dotenv_values(ROOT / "backend/.env", interpolate=False)
    holdout_dir = os.environ.get("FIBERSCOPE_HOLDOUT_DIR", options.get("FIBERSCOPE_HOLDOUT_DIR")) or ""
    holdout_v2_dir = os.environ.get("FIBERSCOPE_HOLDOUT_V2_DIR", options.get("FIBERSCOPE_HOLDOUT_V2_DIR")) or ""
    if admin_token is None:
        admin_token = os.environ.get("FIBERSCOPE_EVALUATION_TOKEN", options.get("FIBERSCOPE_EVALUATION_TOKEN", ""))
    queue = EvaluationQueue(config)

    def catalog_cases(suite):
        if suite == "regression":
            return list(cases())
        if suite == "extension":
            return list(extension_cases())
        if suite == "holdout_v2":
            if not holdout_v2_dir:
                raise HTTPException(404, "此部署未配置 Holdout v2 题库。")
            try:
                return list(holdout_v2_cases(Path(holdout_v2_dir)))
            except (OSError, ValueError, KeyError, TypeError):
                raise HTTPException(503, "Holdout v2 题库不可用或未通过封存校验。") from None
        if not holdout_dir:
            raise HTTPException(404, "此部署未配置 Holdout 题库。")
        try:
            return list(holdout_cases(Path(holdout_dir)))
        except (OSError, ValueError, KeyError, TypeError):
            raise HTTPException(503, "Holdout 题库不可用或未通过封存校验。") from None

    def authorize(request: Request):
        if not admin_token or not config.enabled or config.engine != "agent":
            raise HTTPException(404, "评测工作台未启用。")
        authorization = request.headers.get("Authorization", "")
        if not compare_digest(authorization.encode(), ("Bearer " + admin_token).encode()):
            raise HTTPException(401, "请输入评测工作台访问令牌。", headers={"WWW-Authenticate": "Bearer"})

    def require_jev_key():
        judge_key = os.environ.get("QA_JEV_API_KEY", dotenv_values(ROOT / "backend/.env.jev").get("QA_JEV_API_KEY", ""))
        if not (judge_key or "").strip():
            raise HTTPException(503, "服务端尚未配置 Jev 评分密钥。")

    @asynccontextmanager
    async def lifespan(_):
        if admin_token:
            queue.start()
        try:
            yield
        finally:
            queue.close()

    routes = APIRouter(prefix="/api/v1/evaluation", dependencies=[Depends(authorize)], lifespan=lifespan)

    @routes.get("/system-runs")
    def system_listing():
        return queue.system.dashboard()

    @routes.post("/system-runs", status_code=202)
    def system_start(selection: SystemSelection):
        return queue.system.enqueue(selection.category)

    @routes.get("/cases")
    def catalog(suite: Suite = "regression"):
        pool = catalog_cases(suite)
        available = ["regression", "extension"]
        if holdout_dir:
            available.append("holdout")
        if holdout_v2_dir:
            available.append("holdout_v2")
        return dict(groups={key: name for key, name in GROUPS.items() if any(case["group"] == key for case in pool)},
                    suite=suite, available_suites=available,
                    cases=[{k: case[k] for k in ("id", "group", "category", "question")} for case in pool],
                    manifest=runtime_manifest(config), max_concurrent_cases=MAX_CONCURRENT_CASES)

    @routes.post("/runs", status_code=202)
    def create(selection: RunSelection):
        if selection.run_mode == "first_round":
            if selection.suite not in {"regression", "extension"} or config.agent_architecture != "single":
                raise HTTPException(422, "仅首轮评测适用于单 Agent 的开发回归或开发扩展题。")
        else:
            require_jev_key()
        pool = catalog_cases(selection.suite)
        keys = set(selection.ids)
        if len(keys) != len(selection.ids) or not keys <= {case["id"] for case in pool}:
            raise HTTPException(422, "题目编号不存在或重复。")
        selected = [case for case in pool if case["id"] in keys]
        if config.agent_architecture != "single" and any(case["group"] == "intent" for case in selected):
            raise HTTPException(422, "意图与工具边界题需要使用单 Agent 架构。")
        return {"id": queue.create(selected, suite=selection.suite, run_mode=selection.run_mode)}

    @routes.get("/runs")
    def listing(suite: Suite = "regression"):
        return {"runs": queue.history(suite)}

    @routes.get("/runs/{batch}")
    def get_run(batch: str):
        return queue.detail(batch)

    @routes.get("/runs/{batch}/cases/{key}")
    def get_result(batch: str, key: str):
        return queue.detail_case(batch, key)

    @routes.post("/runs/{batch}/retry", status_code=202)
    def retry(batch: str):
        return {"id": queue.rerun(batch, "retry", require_jev=require_jev_key)}

    @routes.post("/runs/{batch}/rescore", status_code=202)
    def rescore(batch: str, selection: Selection):
        return {"id": queue.rerun(batch, "rescore", selection.ids, require_jev=require_jev_key)}

    @routes.post("/runs/{batch}/cases/{key}/calibration")
    def calibrate(batch: str, key: str, body: Calibration):
        with queue.db(immediate=True) as db:
            row = db.execute("SELECT status FROM evaluations WHERE batch=? AND id=?", (batch, key)).fetchone()
            if not row or row["status"] != "scored":
                raise HTTPException(422, "评分完成后才可校准。")
            db.execute("INSERT INTO calibrations VALUES(?,?,?,?,?)", (batch, key, now(), body.score, body.reason))
        return queue.detail_case(batch, key)

    return routes
