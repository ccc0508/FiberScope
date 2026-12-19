"""Private, single-worker system benchmarks with immutable JSONL snapshots."""
import json
import logging
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock
from typing import Literal
from uuid import uuid4

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, JsonValue

from eval_runtime.system_closure import ROOT, SUITE, load_scenarios, run_metadata

logger = logging.getLogger(__name__)
Category = Literal["multi_turn", "streaming", "pause_recovery", "cache_performance"]
EXPORTS = ROOT / "output" / SUITE
RUNNER = ROOT / "backend/eval_runtime/system_closure.py"


class SystemSelection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    category: Literal["all"] | Category = "all"


class Environment(BaseModel):
    runner: Literal["CI", "local"]
    os: str
    arch: str
    python: str


class Metadata(BaseModel):
    started_at: datetime
    commit: str | None = Field(pattern=r"^[a-f0-9]{40,64}$")
    environment: Environment


class ScenarioResult(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False, strict=True)
    suite: str
    run_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    metadata: Metadata | None = None
    scenario_id: str
    category: Category
    title: str
    status: Literal["passed", "failed"]
    duration_ms: float = Field(ge=0)
    test_count: int = Field(ge=0)
    metrics: dict[str, dict[str, JsonValue]]
    failures: list[str]


def now():
    return datetime.now(timezone.utc).isoformat()


def catalog():
    return [{key: case[key] for key in ("id", "category", "title")} for case in load_scenarios()]


def read_report(path: Path, expected=None):
    if path.stat().st_size > 1_000_000:
        raise ValueError("Report too large")
    rows = [ScenarioResult.model_validate_json(line) for line in path.read_text("utf-8").splitlines()]
    if not rows:
        raise ValueError("Empty report")
    first = rows[0]
    category = first.category if all(row.category == first.category for row in rows) else "all"
    if expected and expected != category:
        raise ValueError("Unexpected category")
    cases = {c["id"]: c["category"] for c in catalog() if category in ("all", c["category"])}
    for row in rows:
        if (row.suite != SUITE or row.run_id != first.run_id or row.metadata != first.metadata
                or cases.pop(row.scenario_id, None) != row.category
                or (row.status == "passed") != (not row.failures)
                or row.test_count != len(row.metrics) or (row.status == "passed" and not row.test_count)):
            raise ValueError("Inconsistent scenario")
    if cases:
        raise ValueError("Incomplete report")
    metadata = first.metadata.model_dump(mode="json") if first.metadata else {}
    results = [row.model_dump(exclude={"run_id", "suite", "metadata"}) for row in rows]
    status = "passed" if all(row.status == "passed" for row in rows) else "failed"
    return (first.run_id, category, status, json.dumps(metadata),
            json.dumps(results, ensure_ascii=False, allow_nan=False))


class SystemRuns:
    def __init__(self, queue):
        self.queue = queue
        self.seen = {}
        self.import_lock = Lock()

    @staticmethod
    def initialize(db):
        db.execute("""CREATE TABLE IF NOT EXISTS system_runs(
            id TEXT PRIMARY KEY, category TEXT NOT NULL, status TEXT NOT NULL,
            created_at TEXT NOT NULL, finished_at TEXT, source TEXT NOT NULL,
            report_id TEXT UNIQUE, metadata TEXT NOT NULL DEFAULT '{}',
            results TEXT NOT NULL DEFAULT '[]', error TEXT
        )""")

    @staticmethod
    def recover(db):
        db.execute("""UPDATE system_runs SET status='interrupted',finished_at=?,error=?
                      WHERE status='running'""", (now(), "工作进程已重启，请重新运行。"))

    def enqueue(self, category):
        if not RUNNER.is_file() or not (ROOT / "backend/tests/test_system_closure.py").is_file():
            raise HTTPException(503, "该部署未包含系统评测脚本和测试文件。")
        key = uuid4().hex
        with self.queue.db(immediate=True) as db:
            if db.execute("SELECT 1 FROM system_runs WHERE status IN ('queued','running')").fetchone():
                raise HTTPException(409, "已有系统评测排队或运行中，请等待结束。")
            db.execute("""INSERT INTO system_runs(id,category,status,created_at,source)
                          VALUES(?,?,'queued',?,'workbench')""", (key, category, now()))
        self.queue.wake.set()
        return {"id": key}

    def run_next(self):
        with self.queue.db(immediate=True) as db:
            row = db.execute("SELECT * FROM system_runs WHERE status='queued' LIMIT 1").fetchone()
            if not row:
                return False
            db.execute("UPDATE system_runs SET status='running' WHERE id=?", (row["id"],))
        key = row["id"]
        path = self.queue.path.parent / SUITE / f"{key}.jsonl"
        args = [sys.executable, "-I", "-X", "utf8", str(RUNNER), "--output", str(path.resolve())]
        if row["category"] != "all":
            args += ["--category", row["category"]]
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(("PYTEST_", "RAG_", "QA_", "LANGFUSE_", "FIBERSCOPE_"))
               and k != "TEST_DB_ENV"}
        env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
        status, error, report_id, results = "failed", None, None, "[]"
        metadata = json.dumps(run_metadata())
        try:
            completed = self.queue.run_subprocess(args, cwd=ROOT, env=env, timeout=240)
            if not path.is_file():
                error = f"评测进程未生成报告（退出码 {completed.returncode}），请检查测试依赖和文件权限。"
            else:
                report_id, _, status, metadata, results = read_report(path, row["category"])
                if completed.returncode != (0 if status == "passed" else 1):
                    status, error = "failed", f"评测进程异常退出（退出码 {completed.returncode}），请核对场景结果。"
        except subprocess.TimeoutExpired:
            error = "评测超过 240 秒，已结束工作进程，请检查本机负载。"
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
            logger.warning("System evaluation %s failed (%s)", key, type(exc).__name__)
            error = "评测启动失败或报告不完整，请检查测试环境并重新运行。"
        if self.queue.stop.is_set() and error:
            status, error = "interrupted", "服务已停止，请重新运行。"
        with self.queue.db(immediate=True) as db:
            db.execute("""UPDATE system_runs SET status=?,finished_at=?,report_id=?,metadata=?,
                          results=?,error=? WHERE id=?""", (status, now(), report_id, metadata, results, error, key))
        return True

    def sync_exports(self):
        # Only the fixed local export folder, never paths supplied by a browser.
        ignored = 0
        with self.import_lock:
            for path in [*EXPORTS.glob("*.jsonl"), *EXPORTS.glob("ci-*/ci.jsonl")]:
                try:
                    if path.is_symlink() or path.parent.is_symlink() or not path.is_file():
                        continue
                    stamp = path.stat()
                    version = (stamp.st_mtime_ns, stamp.st_size)
                    if self.seen.get(path) == version:
                        continue
                    rid, category, status, metadata, results = read_report(path)
                    start = json.loads(metadata).get("started_at")
                    created = (datetime.fromisoformat(start) if start else
                               datetime.fromtimestamp(stamp.st_mtime, timezone.utc))
                    source = "ci" if path.parent != EXPORTS else "cli"
                    with self.queue.db() as db:
                        db.execute("""INSERT OR IGNORE INTO system_runs
                            (id,category,status,created_at,source,report_id,metadata,results)
                            VALUES(?,?,?,?,?,?,?,?)""",
                                   (rid, category, status, created.astimezone(timezone.utc).isoformat(),
                                    source, rid, metadata, results))
                    self.seen[path] = version
                except (ValueError, OSError, OverflowError):
                    ignored += 1
        return ignored

    def dashboard(self):
        try:
            scenarios = catalog()
        except (OSError, KeyError, TypeError, ValueError):
            raise HTTPException(503, "当前部署缺少有效的系统评测清单。") from None
        ignored = self.sync_exports()
        with self.queue.db() as db:
            rows = db.execute("""SELECT * FROM system_runs
                              ORDER BY status IN ('queued','running') DESC,created_at DESC LIMIT 50""").fetchall()
        return dict(suite=SUITE, scenarios=scenarios, ignored=ignored,
                    runs=[dict(row, metadata=json.loads(row["metadata"]), results=json.loads(row["results"]))
                          for row in rows])
