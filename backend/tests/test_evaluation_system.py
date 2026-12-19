"""Workbench integration for the fixed system scenarios. Never use the developer's reports."""
import json
import subprocess
from pathlib import Path
from threading import Event
from time import monotonic, sleep
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import evaluation_system as system
from app.evaluation import EvaluationQueue, router
from app.literature import LiteratureSettings

URL = "/api/v1/evaluation/system-runs"
AUTH = {"Authorization": "Bearer test-system"}


@pytest.fixture
def config(tmp_path, monkeypatch):
    exports = tmp_path / "exports"
    exports.mkdir()
    monkeypatch.setattr(system, "EXPORTS", exports)
    monkeypatch.setenv("QA_JEV_API_KEY", "")
    return LiteratureSettings(_env_file=None, enabled=True, engine="agent", data_dir=tmp_path)


def client(config):
    app = FastAPI()
    app.include_router(router(config, "test-system"))
    return TestClient(app)


def fixture_report(path, category="streaming", *, fail=False):
    rid = uuid4().hex
    lines = []
    for c in system.catalog():
        if c["category"] == category:
            failed = fail and not lines
            row = dict(suite=system.SUITE, run_id=rid, category=category, scenario_id=c["id"], title=c["title"],
                       status="failed" if failed else "passed", failures=["stream call failed"] if failed else [],
                       duration_ms=17.2, test_count=1, metrics={"stream": {"first_progress_ms": 3.4}})
            lines.append(json.dumps(row))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines), encoding="utf-8")
    return rid


def test_private_system_run_isolated_and_durable(config, monkeypatch):
    started, release = Event(), Event()

    def run(self, args, **kwargs):
        assert args[-2:] == ["--category", "streaming"]
        assert kwargs["timeout"] > 0 and "QA_JEV_API_KEY" not in kwargs["env"]
        started.set()
        assert release.wait(8)
        fixture_report(Path(args[args.index("--output") + 1]), fail=True)
        return subprocess.CompletedProcess(args, 1, "private_output", "private_error")

    monkeypatch.setattr(EvaluationQueue, "run_subprocess", run)
    with client(config) as api:
        assert api.get(URL).status_code == 401
        assert api.post(URL, json={}).status_code == 401
        api.headers.update(AUTH)
        for body in ({"category": "unknown"}, {"args": ["-h"]}, {"output": "/tmp/test"}):
            assert api.post(URL, json=body).status_code == 422
        assert len(api.get(URL).json()["scenarios"]) == 12
        response = api.post(URL, json={"category": "streaming"})
        assert response.status_code == 202
        try:
            assert started.wait(5)
            assert api.post(URL, json={}).status_code == 409
            assert api.get(URL).json()["runs"][0]["status"] == "running"
        finally:
            release.set()
        deadline = monotonic() + 5
        while monotonic() < deadline:
            batch, = api.get(URL).json()["runs"]
            if batch["status"] != "running":
                break
            sleep(.02)
        assert batch["id"] == response.json()["id"]
        assert batch["status"] == "failed" and batch["finished_at"]
        assert batch["results"][0]["failures"] == ["stream call failed"]
        assert "private_" not in json.dumps(batch)
        assert api.get("/api/v1/evaluation/runs").json()["runs"] == []
    with client(config) as api:
        assert api.get(URL, headers=AUTH).json()["runs"] == [batch]


def test_import_deduplicates_and_rejects_partial_reports(config):
    path = system.EXPORTS / "history.jsonl"
    rid = fixture_report(path)
    raw = path.read_text()
    (system.EXPORTS / "copy.jsonl").write_text(raw)
    incomplete = system.EXPORTS / "partial.jsonl"
    incomplete.write_text(raw.splitlines()[0])
    with client(config) as api:
        api.headers.update(AUTH)
        view = api.get(URL).json()
        batch, = view["runs"]
        assert batch["report_id"] == rid and batch["metadata"] == {} and view["ignored"] == 1
        assert batch["results"][0]["metrics"]["stream"]["first_progress_ms"] == 3.4
        fixture_report(incomplete, "multi_turn")
        fixture_report(system.EXPORTS / "ci-123" / "ci.jsonl")
        view = api.get(URL).json()
        assert view["ignored"] == 0 and sorted(r["source"] for r in view["runs"]) == ["ci", "cli", "cli"]
        assert len(api.get(URL).json()["runs"]) == 3


def test_timeout_interruption_and_next_submission(config, monkeypatch):
    queue = EvaluationQueue(config)
    queue.initialize()

    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired("private", 240)

    monkeypatch.setattr(queue, "run_subprocess", timeout)
    queue.system.enqueue("all")
    assert queue.system.run_next()
    result, = queue.system.dashboard()["runs"]
    assert result["status"] == "failed" and "240" in result["error"]
    second = queue.system.enqueue("pause_recovery")
    with queue.db() as db:
        db.execute("UPDATE system_runs SET status='running' WHERE id=?", (second["id"],))
        queue.system.recover(db)
    assert queue.system.dashboard()["runs"][0]["status"] == "interrupted"
    assert queue.system.enqueue("multi_turn")["id"] != second["id"]
