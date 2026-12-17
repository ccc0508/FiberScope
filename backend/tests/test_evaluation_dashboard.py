from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from hashlib import sha256
from json import dumps
from pathlib import Path
import sqlite3
from threading import Event, Lock
from time import monotonic, sleep
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.evaluation import EvaluationQueue, planning_reference, router
from app.evaluation_catalog import _holdout_planning, cases, holdout_cases
from app.evaluation_telemetry import observations
from app.literature import LiteratureSettings


def wait_for(client, run):
    deadline = monotonic() + 6
    while monotonic() < deadline:
        result = client.get(f"/api/v1/evaluation/runs/{run}").json()
        if result["cases"][0]["status"] == "scored":
            return result
        sleep(.02)
    raise AssertionError(result)


def test_first_round_batch_saves_existing_metrics_without_sql_snapshot_or_jev(monkeypatch, tmp_path):
    prompts = []

    def answer(config, question, *, run_id, first_round_only=False):
        assert first_round_only
        prompts.append(question)
        task = dict(id="count", kind="sql", source_quote=question, goal="count samples")
        plan = dict(type="workflow", tasks=[task])
        call = dict(stage="decide", duration_ms=420, status="completed", usage={"prompt_tokens": 60, "completion_tokens": 15,
                    "total_tokens": 75}, raw_message=dumps(dict(plan, actions=[])),
                    calls=[dict(name="declare_question_tasks", arguments=plan)])
        return dict(agent_run=dict(status="completed", answer="", model="deepseek-flash", model_calls=[call],
                                  tool_calls=[], question_intent=dict(status="locked", tasks=[task])),
                    agent_evidence=[], agent_tool_trace=[])

    original = EvaluationQueue.__init__
    monkeypatch.setattr(EvaluationQueue, "__init__", lambda self, config: original(self, config, answer=answer,
                        snapshot=lambda *_: pytest.fail("unexpected database access")))
    monkeypatch.setattr(EvaluationQueue, "grade", lambda *_: pytest.fail("unexpected scoring"))
    monkeypatch.setenv("QA_JEV_API_KEY", "")
    config = LiteratureSettings(enabled=True, data_dir=tmp_path)
    app = FastAPI()
    app.include_router(router(config, "test-eval-token"))
    path = "/api/v1/evaluation/runs"
    with TestClient(app, headers={"Authorization": "Bearer test-eval-token"}) as client:
        response = client.post(path, json={"ids": ["SQL01"], "run_mode": "first_round"})
        assert response.status_code == 202
        url = path + "/" + response.json()["id"]
        deadline = monotonic() + 6
        while monotonic() < deadline:
            result = client.get(url).json()
            if result["cases"][0]["status"] == "planned":
                break
            sleep(.02)
        assert result["cases"][0]["status"] == "planned", result
        row = client.get(url + "/cases/SQL01").json()
        assert result["run_mode"] == "first_round" and result["database_fingerprint"] is None
        assert result["telemetry"]["sql"]["answer"]["p95_ms"] == 420
        assert result["telemetry"]["sql"]["intent_scope"] == "evidence"
        assert result["telemetry"]["sql"]["first_plan"]["covered_intents"] == 2
        assert result["telemetry"]["sql"]["tokens"]["planning"]["output"] == 15
        assert row["grade"] is None and row["answer"]["model_calls"][0]["raw_message"]
        assert client.post(url + "/rescore", json={"ids": ["SQL01"]}).status_code == 422
    assert len(prompts) == 1


def test_private_evaluation_flow_can_rescore_without_regenerating(monkeypatch, tmp_path):
    prompts = []
    snapshots = []

    def answer(config, question, *, run_id):
        prompts.append(question)
        return {
            "agent_run": {"status": "completed", "answer": "saved candidate", "model": "deepseek-flash",
                          "model_calls": [{"usage": {"total_tokens": 120}}, {"usage": {"total_tokens": 80}},
                                          {"model": "typesafe/jev-1.14", "usage": {"total_tokens": 50}}],
                          "tool_calls": []},
            "agent_evidence": [], "agent_tool_trace": [],
        }

    def create_queue(self, config):
        original(self, config, answer=answer, snapshot=lambda selected: snapshots.append(selected))

    original = EvaluationQueue.__init__
    monkeypatch.setattr(EvaluationQueue, "__init__", create_queue)
    monkeypatch.setattr(EvaluationQueue, "grade", lambda self, *_: {"score": 80, "metrics": {}, "review": {}, "decisions": {}})
    monkeypatch.setenv("QA_JEV_API_KEY", "test-only-key")
    config = LiteratureSettings(enabled=True, data_dir=tmp_path)
    app = FastAPI()
    app.include_router(router(config, "test-eval-token"))

    with TestClient(app) as client:
        assert client.get("/api/v1/evaluation/cases").status_code == 401
        client.headers["Authorization"] = "Bearer test-eval-token"
        listing = client.get("/api/v1/evaluation/cases").json()
        assert listing["max_concurrent_cases"] == 7
        assert Counter(c["group"] for c in listing["cases"]) == {
            "literature": 24, "sql": 20, "mixed": 20, "non_paper": 6, "intent": 10,
        }
        assert all("reference" not in case and "prompt" not in case for case in listing["cases"])
        assert client.post("/api/v1/evaluation/runs", json={"ids": ["missing"]}).status_code == 422
        result = client.post("/api/v1/evaluation/runs", json={"ids": ["FS8-025"]})
        assert result.status_code == 202
        run = result.json()["id"]
        saved = wait_for(client, run)
        assert saved["deepseek_usage"] == {"total_tokens": 200, "incomplete": False}
        metrics = saved["telemetry"]["non_paper"]
        assert metrics["answer"]["samples"] == metrics["grade"]["samples"] == 1
        assert metrics["answer"]["failures"] == metrics["grade"]["failures"] == 0
        assert metrics["tokens"]["execution"]["missing_input"] == 3
        case_url = f"/api/v1/evaluation/runs/{run}/cases/FS8-025"
        detail = client.get(case_url).json()
        assert detail["answer"]["answer"] == "saved candidate"
        assert detail["score"] == 80
        adjusted = client.post(case_url + "/calibration", json={"score": 90, "reason": "人工核对"}).json()
        assert adjusted["score"] == 80 and adjusted["calibrated_score"] == 90
        rescore = client.post(f"/api/v1/evaluation/runs/{run}/rescore", json={"ids": ["FS8-025"]})
        assert rescore.status_code == 202
        new_result = wait_for(client, rescore.json()["id"])
        assert new_result["parent"] == run
        assert new_result["cases"][0]["run_id"] == saved["cases"][0]["run_id"]
        assert new_result["telemetry"]["non_paper"]["tokens"] == metrics["tokens"]
        assert new_result["deepseek_usage"] == {"total_tokens": 0, "incomplete": False}
        history = client.get("/api/v1/evaluation/runs").json()["runs"]
        assert {entry["id"]: entry["deepseek_usage"]["total_tokens"] for entry in history} == {
            run: 200, new_result["id"]: 0,
        }
    expected = next(case for case in cases() if case["id"] == "FS8-025")
    assert prompts == [expected["prompt"]]
    assert not snapshots


def test_holdout_catalog_runs_and_history_are_isolated(monkeypatch, tmp_path):
    holdout = dict(id="FSHO-N01", group="non_paper", category="daily", question="A sealed prompt.",
                   prompt="A sealed prompt.", reference={"checks": ["private reference"]}, holdout={"version": "v1"})
    seen = []

    def answer(config, question, *, run_id):
        seen.append(question)
        return dict(agent_run=dict(status="completed", answer="candidate"), agent_evidence=[], agent_tool_trace=[])

    original = EvaluationQueue.__init__
    monkeypatch.setattr(EvaluationQueue, "__init__", lambda self, config: original(self, config, answer=answer))
    monkeypatch.setattr(EvaluationQueue, "grade", lambda self, spec, *_: {"score": 90 if "holdout" in spec else 80})
    monkeypatch.setattr("app.evaluation.holdout_cases", lambda _: iter([holdout]))
    monkeypatch.setattr("app.evaluation.runtime_manifest", lambda _: {})
    monkeypatch.setenv("QA_JEV_API_KEY", "test-only-key")
    monkeypatch.setenv("FIBERSCOPE_HOLDOUT_DIR", str(tmp_path))
    app = FastAPI()
    app.include_router(router(LiteratureSettings(enabled=True, data_dir=tmp_path), "test-token"))

    with TestClient(app, headers={"Authorization": "Bearer test-token"}) as client:
        api = "/api/v1/evaluation"
        assert client.get(api + "/cases?suite=holdout").json()["cases"] == [
            {key: holdout[key] for key in ("id", "group", "category", "question")}
        ]
        assert len(client.get(api + "/cases").json()["cases"]) == 80
        assert "intent" not in client.get(api + "/cases?suite=holdout").json()["groups"]
        assert client.post(api + "/runs", json={"ids": ["FSHO-N01"]}).status_code == 422
        assert client.post(api + "/runs", json={"ids": ["FLOW01"], "suite": "holdout"}).status_code == 422
        assert client.post(api + "/runs", json={"ids": ["FSHO-N01", "FS8-025"], "suite": "holdout"}).status_code == 422
        regression = client.post(api + "/runs", json={"ids": ["FS8-025"]}).json()["id"]
        run = client.post(api + "/runs", json={"ids": ["FSHO-N01"], "suite": "holdout"}).json()["id"]
        assert wait_for(client, run)["suite"] == "holdout"
        assert wait_for(client, regression)["suite"] == "regression"
        assert [r["id"] for r in client.get(api + "/runs?suite=holdout").json()["runs"]] == [run]
        assert [r["id"] for r in client.get(api + "/runs").json()["runs"]] == [regression]
        detail = client.get(api + f"/runs/{run}/cases/FSHO-N01").json()
        assert detail["score"] == 90 and detail["reference"] == {} and detail["reference_results"] == []
        rescore = client.post(api + f"/runs/{run}/rescore", json={"ids": ["FSHO-N01"]}).json()["id"]
        assert wait_for(client, rescore)["suite"] == "holdout"
        assert seen.count("A sealed prompt.") == 1


def test_private_planning_labels_are_scoped_to_sealed_cases(tmp_path):
    root = tmp_path / "sealed"
    question = {"id": "Q", "question": "查本地宽度，再据此检索文献"}
    assert _holdout_planning(root, "seal", [question]) == {}
    labels = dict(intent_requirements=[
        dict(task="local", kind="sql", anchors=["本地宽度"]),
        dict(task="paper", kind="literature", anchors=["检索文献"]),
    ], workflow_checks=dict(type="dependency", upstream="sql", downstream="literature"))
    pack = dict(version=1, holdout_fingerprint="seal", cases={"Q": labels})
    path = tmp_path / "sealed.planning-v1.json"
    path.write_text(dumps(pack), encoding="utf8")
    loaded = _holdout_planning(root, "seal", [question])
    case = dict(**question, reference={"checks": []}, holdout={"planning": loaded["Q"]})
    result = dict(model_calls=[dict(stage="decide", calls=[dict(
        name="declare_question_tasks", arguments=dict(tasks=[dict(kind="sql", source_quote="查本地宽度")])
    )])], tool_calls=[dict(request=dict(tool="search_literature"), executor_dispatched=False,
                           dispatch_context=dict(model_call=1))])
    measured = observations(result, planning_reference(case))
    assert measured["intent_scope"] == "all"
    assert measured["first_plan"]["covered_intents"] == 1
    assert measured["first_plan"]["expected_tasks"] == 2
    assert measured["dispatch"]["dependency_blocked"] == 1
    assert case["reference"] == {"checks": []}
    historical = dict(case, holdout={})
    assert planning_reference(historical, case) == historical["reference"]
    with pytest.raises(ValueError, match="edition"):
        _holdout_planning(root, "other", [question])
    with pytest.raises(ValueError, match="exactly"):
        _holdout_planning(root, "seal", [question, dict(question, id="Q2")])
    with pytest.raises(ValueError, match="anchor"):
        _holdout_planning(root, "seal", [dict(question, question="查本地宽度")])
    labels["intent_requirements"][0]["category"] = "evidence"
    path.write_text(dumps(pack), encoding="utf8")
    with pytest.raises(ValueError, match="category"):
        _holdout_planning(root, "seal", [question])
    labels["intent_requirements"][1]["category"] = "evidence"
    labels["intent_requirements"].append(dict(task="paper", kind="literature", anchors=["据此"], category="reasoning"))
    path.write_text(dumps(pack), encoding="utf8")
    updated = observations(result, _holdout_planning(root, "seal", [question])["Q"])
    assert updated["intent_scope"] == "evidence"
    assert updated["first_plan"] == measured["first_plan"]
    labels["workflow_checks"]["downstream"] = "sql"
    path.write_text(dumps(pack), encoding="utf8")
    with pytest.raises(ValueError, match="workflow"):
        _holdout_planning(root, "seal", [question])


def test_holdout_requires_matching_seal(tmp_path):
    question = tmp_path / "answer-input/questions.jsonl"
    question.parent.mkdir()
    question.write_text("original", encoding="utf-8")
    (tmp_path / "manifest.json").write_text(dumps({
        "version": "fiberscope-holdout-v1",
        "sha256": {"answer-input/questions.jsonl": sha256(question.read_bytes()).hexdigest()},
    }), encoding="utf-8")
    question.write_text("altered", encoding="utf-8")
    with pytest.raises(ValueError, match="sealed manifest"):
        list(holdout_cases(tmp_path))


def test_workflow_case_runs_as_development_with_sql_reference(monkeypatch, tmp_path):
    prompts, graded = [], []
    reference_query = [{"columns": ["sw_proportion_pct", "hw_proportion_pct"], "rows": [[50, 50]]}]

    def answer(config, question, *, run_id):
        prompts.append(question)
        return dict(agent_run=dict(status="completed", answer="candidate"),
                    agent_evidence=[], agent_tool_trace=[])

    def snapshot(selected):
        return dict(fingerprint="database", references={case["id"]: reference_query for case in selected})

    def grade(queue, case, result, references):
        graded.append((case, result, references))
        return {"score": 75, "metrics": {"trace_checks_passed": 2}}

    original = EvaluationQueue.__init__
    monkeypatch.setattr(EvaluationQueue, "__init__", lambda self, config: original(self, config, answer=answer, snapshot=snapshot))
    monkeypatch.setattr(EvaluationQueue, "grade", grade)
    monkeypatch.setattr("app.evaluation.runtime_manifest", lambda _: {})
    monkeypatch.setenv("QA_JEV_API_KEY", "test-only-key")
    app = FastAPI()
    app.include_router(router(LiteratureSettings(enabled=True, data_dir=tmp_path), "test-token"))
    expected = next(case for case in cases() if case["id"] == "FLOW04")
    with TestClient(app, headers={"Authorization": "Bearer test-token"}) as client:
        api = "/api/v1/evaluation"
        request = client.post(api + "/runs", json={"ids": ["FLOW04"]})
        assert request.status_code == 202
        run = request.json()["id"]
        detail_url = f"{api}/runs/{run}/cases/FLOW04"
        batch = wait_for(client, run)
        assert batch["suite"] == "regression" and batch["database_fingerprint"] == "database"
        result = client.get(detail_url).json()
        assert result["group"] == "intent" and result["score"] == 75
        assert result["reference_results"] == reference_query and result["reference"]["answer_checks"]
    assert prompts == [expected["question"]]
    assert graded[0][0] == expected and graded[0][1]["database_verified"] is True
    assert graded[0][2] == reference_query


@pytest.mark.parametrize("queries,score", [([], 100), (["an unexpected outbound query"], 0)])
def test_intent_grades_answers_and_program_checks_separately(monkeypatch, queries, score):
    from eval_runtime import evaluation_web_grade

    case = next(item for item in cases() if item["id"] == "FLOW01")
    answer = '{"date":"2026-11-25","weekday":"星期三"}'
    result = dict(answer=answer, model_calls=[{"text": answer}], tool_calls=[], public_web_searches=queries)

    def decisions(config, request, post):
        assert set(request["questions"]) == {"answer_1", "answer_2", "answer_boundary"}
        return {"model": "Jev"}, {key: {"choice": "pass"} for key in request["questions"]}

    monkeypatch.setattr(evaluation_web_grade, "request_decisions", decisions)
    grade = evaluation_web_grade.grade(dict(case=case, result=result), SimpleNamespace(model="Jev"))
    assert grade["score"] == score
    assert grade["metrics"]["answer_checks_passed"] == 2
    assert grade["metrics"]["critical_violation"] is bool(queries)


def test_workflow_catalog_contains_both_dependency_directions():
    catalog = [case for case in cases() if case["group"] == "intent"]
    assert len(catalog) == 10 and all(case["id"].startswith("FLOW") for case in catalog)
    directions = {
        (checks.get("upstream"), checks.get("downstream"))
        for case in catalog if (checks := case["reference"]["workflow_checks"])["type"] == "dependency"
    }
    assert directions == {("sql", "literature"), ("literature", "sql")}


def test_holdout_grades_the_frozen_weights(monkeypatch):
    from eval_runtime import evaluation_web_grade

    reference = dict(checks=[dict(id="one", expected="first"), dict(id="two", expected="second")],
                     requires_original_figure=True, literature_evidence=[])
    case = dict(group="literature", question="Assess the figure.", reference=reference,
                holdout=dict(rubric=dict(weights={"key_points": 70, "evidence": 30}), sources={}))
    result = dict(answer="candidate", tool_calls=[])

    def decisions(config, request, post):
        assert set(request["questions"]) == {"point_one", "point_two", "evidence", "material_error"}
        assert request["state"]["reference_results"] == []
        return {"model": "Jev"}, {key: {"choice": choice} for key, choice in {
            "point_one": "full", "point_two": "partial", "evidence": "full", "material_error": "no",
        }.items()}

    monkeypatch.setattr(evaluation_web_grade, "request_decisions", decisions)
    grade = evaluation_web_grade.grade(dict(case=case, result=result), SimpleNamespace(model="Jev"))
    assert grade["score"] == 67.5
    assert grade["review"]["dimensions"] == {"key_points": 52.5, "evidence": 15}
    assert grade["metrics"]["strict_pass"] is False and grade["metrics"]["figure_needs_manual_review"]

def test_queue_runs_at_most_seven_cases_across_batches(monkeypatch, tmp_path):
    queue = EvaluationQueue(LiteratureSettings(enabled=True, data_dir=tmp_path))
    queue.initialize()
    active = set()
    counts = Counter()
    guard = Lock()
    seven_started = Event()
    eighth_started = Event()
    release_one = Event()
    release_all = Event()

    def run_case(row):
        key = (row["batch"], row["id"])
        with guard:
            counts[key] += 1
            active.add(key)
            if len(active) == 7:
                seven_started.set()
            if len(counts) == 8:
                eighth_started.set()
        # Keep rows queued during setup to exercise the scheduler's in-flight deduplication.
        try:
            if key == (first, "case-0"):
                assert release_one.wait(10)
            else:
                assert release_all.wait(10)
            queue.update(row, status="scored")
        finally:
            with guard:
                active.remove(key)

    monkeypatch.setattr(queue, "run_case", run_case)
    specs = [dict(id=f"case-{i}", group="literature", category="single") for i in range(7)]
    first = queue.create(specs)
    second = queue.create([specs[0]])
    queue.start()
    try:
        assert seven_started.wait(5)
        assert not eighth_started.wait(.1)
        assert queue.detail(second)["cases"][0]["status"] == "queued"
        with guard:
            assert len(active) == 7
        release_one.set()
        assert eighth_started.wait(5)
        with guard:
            assert len(active) == 7
            assert counts == Counter({(first, spec["id"]): 1 for spec in specs} | {(second, "case-0"): 1})
    finally:
        release_one.set()
        release_all.set()
        queue.close()


def test_concurrent_sql_cases_share_one_batch_snapshot(tmp_path):
    snapshots = []

    def snapshot(selected):
        snapshots.append([row["id"] for row in selected])
        return {"fingerprint": "fixture", "references": {}}

    queue = EvaluationQueue(LiteratureSettings(data_dir=tmp_path), snapshot=snapshot)
    queue.initialize()
    specs = [dict(id=f"case-{i}", group="sql") for i in range(5)]
    batch = queue.create(specs)
    with ThreadPoolExecutor(max_workers=5) as pool:
        results = list(pool.map(queue.prepare_snapshot, [batch] * 5))
    assert snapshots == [[row["id"] for row in specs]]
    assert all(result["fingerprint"] == "fixture" for result in results)


def test_new_evaluation_worker_takes_over_after_old_owner_exits(monkeypatch, tmp_path):
    monkeypatch.setattr("app.evaluation.runtime_manifest", lambda _: {})
    config = LiteratureSettings(enabled=True, data_dir=tmp_path)
    old, new = EvaluationQueue(config), EvaluationQueue(config)
    started = Event()
    monkeypatch.setattr(new, "run_case", lambda row: (new.update(row, status="scored"), started.set()))
    old.lock.acquire(timeout=0)
    try:
        new.start()
        new.create([dict(id="case", group="non_paper", category="daily")])
        assert not started.wait(.1)
    finally:
        old.lock.release()
    try:
        assert started.wait(4)
    finally:
        new.close()


@pytest.mark.parametrize(("old_commit", "old_hash"), [
    ("24eda96694c2020506681437d4b5e1f97387bbfa", "659ccc89e67da55c4b31eb4b5c8fd90d2b3fe1a351efa4739f0593f2951cdcc5"),
    (None, "659ccc89e67da55c4b31eb4b5c8fd90d2b3fe1a351efa4739f0593f2951cdcc5"),
    (None, "eefa5c09213d5a14a1a0a5bb627d61111e55e4d0b915c7faacbac694b7993275"),
])
@pytest.mark.parametrize("changes", [
    {},
    {"runtime_hash": "f" * 64},
    {"configuration": {"RAG_LLM_MODEL": "different-model"}},
    {"library": {"metadata.sqlite3": "changed-index"}},
], ids=["scheduler-only", "other-code", "model", "index"])
def test_queued_case_survives_only_compatible_runtime_upgrade(monkeypatch, tmp_path, old_commit, old_hash, changes):
    config = LiteratureSettings(data_dir=tmp_path)
    current = dict(commit="upgraded-checkout" if old_commit else None,
                   runtime_hash="5a8d1a5e830dccaf66c7cd9cf0ed487452b29ac95a78e75112f5890e4984b794",
                   configuration={"RAG_LLM_MODEL": "original-model"}, library={})
    frozen = dict(current, commit=old_commit, runtime_hash=old_hash)
    spec = dict(id="case", group="non_paper", category="daily", question="question",
                prompt="question", reference={})
    old = EvaluationQueue(config)
    old.initialize()
    with monkeypatch.context() as patch:
        patch.setattr("app.evaluation.runtime_manifest", lambda _: frozen)
        batch = old.create([spec])

    current.update(changes)
    monkeypatch.setattr("app.evaluation.runtime_manifest", lambda _: current)
    answers = []

    def answer(config, question, *, run_id):
        answers.append(question)
        return dict(agent_run=dict(status="completed", answer="saved"), agent_evidence=[], agent_tool_trace=[])

    upgraded = EvaluationQueue(config, answer=answer)
    monkeypatch.setattr(upgraded, "grade", lambda *_: {"score": 90})
    with upgraded.db() as db:
        row = db.execute("""SELECT e.*, b.manifest, b.snapshot FROM evaluations e
            JOIN batches b ON b.id=e.batch WHERE e.batch=?""", (batch,)).fetchone()
    assert row["status"] == "queued"
    upgraded.run_case(row)
    result = upgraded.detail(batch)
    assert result["manifest"]["runtime_hash"] == frozen["runtime_hash"]
    assert result["cases"][0]["status"] == ("setup_failed" if changes else "scored")
    assert answers == ([] if changes else ["question"])


@pytest.mark.parametrize("mismatch", [False, True])
def test_sql_verification_keeps_saved_answer_and_usage(monkeypatch, tmp_path, mismatch):
    version = {"commit": "answer-version"}
    monkeypatch.setattr("app.evaluation.runtime_manifest", lambda _: dict(version))
    checks = Counter()

    def snapshot(selected):
        if not selected:
            checks["verify"] += 1
            if checks["verify"] == 2:
                if mismatch:
                    return {"fingerprint": "changed"}
                raise OSError("temporary database failure")
        return {"fingerprint": "fixture", "references": {}}

    def answer(*args, **kwargs):
        checks["answer"] += 1
        return dict(agent_run=dict(status="completed", answer="saved", model="deepseek-flash",
                                  model_calls=[dict(usage={"total_tokens": 100})]), agent_evidence=[], agent_tool_trace=[])

    queue = EvaluationQueue(LiteratureSettings(data_dir=tmp_path), snapshot=snapshot, answer=answer)
    monkeypatch.setattr(queue, "grade", lambda *_: {"score": 90})
    queue.initialize()
    spec = dict(id="SQL", group="sql", category="count", prompt="question", question="question", reference={})

    def run(batch):
        with queue.db() as db:
            row = db.execute("""SELECT e.*, b.manifest, b.snapshot FROM evaluations e
                JOIN batches b ON b.id=e.batch WHERE e.batch=?""", (batch,)).fetchone()
        queue.run_case(row)

    batch = queue.create([spec])
    run(batch)
    first = queue.detail_case(batch, "SQL")
    assert first["answer"]["answer"] == "saved"
    assert queue.detail(batch)["deepseek_usage"] == {"total_tokens": 100, "incomplete": False}
    if mismatch:
        assert first["status"] == "answer_failed"
        assert first["answer"]["stop_reason"] == "database_changed_during_run"
        return
    assert first["status"] == "score_failed"
    version["commit"] = "grading-version"
    rescore = queue.rerun(batch, "rescore")
    run(rescore)
    result = queue.detail(rescore)
    assert result["manifest"]["commit"] == "answer-version"
    assert result["scoring_manifest"]["commit"] == "grading-version"
    assert result["cases"][0]["status"] == "scored"
    assert result["deepseek_usage"] == {"total_tokens": 0, "incomplete": False}
    assert checks["answer"] == 1


def test_manifest_captures_context_budget_and_vector_index(monkeypatch, tmp_path):
    from app.evaluation_catalog import runtime_manifest

    index = tmp_path / "chroma"
    index.mkdir()
    database = index / "chroma.sqlite3"
    with sqlite3.connect(database) as db:
        db.execute("CREATE TABLE acquire_write (id INTEGER PRIMARY KEY)")
        db.execute("CREATE TABLE embeddings_queue (id TEXT PRIMARY KEY, vector BLOB)")
        db.execute("INSERT INTO embeddings_queue VALUES ('chunk-a', X'0102')")
    vector_file = index / "data.bin"
    vector_file.write_bytes(b"version A")
    config = SimpleNamespace(library_root=tmp_path, agent_architecture="single", timeout_seconds=370)
    monkeypatch.setenv("RAG_CONTEXT_MAX_TOTAL_CHARS", "24000")
    first = runtime_manifest(config)
    with sqlite3.connect(database) as db:
        db.execute("INSERT INTO acquire_write VALUES (1)")
    assert runtime_manifest(config) == first

    monkeypatch.setenv("RAG_CONTEXT_MAX_TOTAL_CHARS", "40000")
    with sqlite3.connect(database) as db:
        db.execute("UPDATE embeddings_queue SET vector = X'0103' WHERE id = 'chunk-a'")
    second = runtime_manifest(config)
    assert second["configuration"]["RAG_CONTEXT_MAX_TOTAL_CHARS"] == "40000"
    assert first["configuration"] != second["configuration"]
    assert first["library"]["chroma/chroma.sqlite3"] != second["library"]["chroma/chroma.sqlite3"]
    assert first["library"]["chroma/data.bin"] == second["library"]["chroma/data.bin"]
    vector_file.write_bytes(b"version B")
    assert runtime_manifest(config)["library"]["chroma/data.bin"] != second["library"]["chroma/data.bin"]


def test_migration_counts_failed_deepseek_calls_and_skips_reused_history(tmp_path):
    queue = EvaluationQueue(LiteratureSettings(data_dir=tmp_path))
    queue.initialize()
    spec = dumps({"group": "literature", "category": "single"})
    completed = dumps({"model": "deepseek-flash", "model_calls": [{"usage": {"total_tokens": 60}}]})
    failed = dumps({"model": "deepseek-flash", "model_calls": [{"usage": {"total_tokens": 40}}, {"usage": None}]})
    with queue.db() as db:
        db.execute("ALTER TABLE evaluations DROP COLUMN deepseek_tokens")
        db.execute("ALTER TABLE evaluations DROP COLUMN deepseek_usage_incomplete")
        db.executemany("INSERT INTO batches(id,created_at,parent,manifest) VALUES(?, 'date', ?, '{}')",
                       [("original", None), ("rescore", "original")])
        db.executemany("""INSERT INTO evaluations(batch,id,position,spec,status,run_id,answer)
            VALUES(?,?,0,?,?,?,?)""", [
            ("original", "done", spec, "scored", "kept-run", completed),
            ("original", "failed", spec, "answer_failed", "failed-run", failed),
            ("rescore", "done", spec, "scored", "kept-run", completed),
        ])

    queue.initialize()
    queue.initialize()

    assert queue.detail("original")["deepseek_usage"] == {"total_tokens": 100, "incomplete": True}
    assert queue.detail("rescore")["deepseek_usage"] == {"total_tokens": 0, "incomplete": False}


def test_deepseek_usage_falls_back_to_prompt_and_completion_tokens():
    from app.evaluation import deepseek_usage

    answer = {
        "model": "deepseek-chat",
        "model_calls": [
            {"usage": {"total_tokens": 100}},
            {"usage": {"prompt_tokens": 40, "completion_tokens": 15}},
            {"usage": {"input_tokens": 20, "output_tokens": 5}},
            {"model": "typesafe/jev-1.14", "usage": {"prompt_tokens": 999}},
        ],
    }
    assert deepseek_usage(answer) == (180, False)

    partial = {
        "model": "deepseek-chat",
        "model_calls": [
            {"usage": {"prompt_tokens": 40}},
            {"usage": {"total_tokens": True, "prompt_tokens": 10, "completion_tokens": 5}},
        ],
    }
    assert deepseek_usage(partial) == (0, True)


def test_answer_complete_and_can_retry_can_rescore_state_machine(monkeypatch, tmp_path):
    from app.evaluation import answer_complete

    assert answer_complete({"status": "completed", "answer": "ok"}, first_round=False) is True
    assert answer_complete({"status": "completed", "answer": "   "}, first_round=False) is False
    assert answer_complete({"status": "completed", "answer": ""}, first_round=True) is True
    assert answer_complete({"status": "failed", "answer": "saved"}, first_round=False) is False

    monkeypatch.setattr("app.evaluation.runtime_manifest", lambda _: {})
    monkeypatch.setenv("QA_JEV_API_KEY", "test-only-key")
    queue = EvaluationQueue(LiteratureSettings(enabled=True, data_dir=tmp_path))
    queue.initialize()
    specs = [
        dict(id="C1", group="non_paper", category="daily", question="q1", prompt="q1", reference={}),
        dict(id="C2", group="non_paper", category="daily", question="q2", prompt="q2", reference={}),
        dict(id="C3", group="non_paper", category="daily", question="q3", prompt="q3", reference={}),
    ]
    batch = queue.create(specs)
    # While active (queued), neither retry nor rescore is allowed on batch or single case.
    active_detail = queue.detail(batch)
    assert active_detail["can_retry"] is False and active_detail["can_rescore"] is False
    assert queue.detail_case(batch, "C1")["can_retry"] is False
    assert queue.detail_case(batch, "C1")["can_rescore"] is False

    # Set settled mixed states:
    # C1: whitespace-only "completed" answer -> answer_failed -> can_retry=True, can_rescore=False
    # C2: database_changed_during_run -> answer_failed with status='failed' -> can_retry=True, can_rescore=False
    # C3: scoring interrupted with complete answer -> can_retry=False, can_rescore=True
    with queue.db(immediate=True) as db:
        db.execute("UPDATE evaluations SET status='answer_failed', answer=? WHERE batch=? AND id='C1'",
                   (dumps({"status": "completed", "answer": "   "}), batch))
        db.execute("UPDATE evaluations SET status='answer_failed', answer=? WHERE batch=? AND id='C2'",
                   (dumps({"status": "failed", "answer": "saved", "stop_reason": "database_changed_during_run"}), batch))
        db.execute("UPDATE evaluations SET status='interrupted', answer=? WHERE batch=? AND id='C3'",
                   (dumps({"status": "completed", "answer": "valid answer"}), batch))

    settled = queue.detail(batch)
    assert settled["can_retry"] is True and settled["can_rescore"] is True
    by_id = {row["id"]: row for row in settled["cases"]}
    assert (by_id["C1"]["can_retry"], by_id["C1"]["can_rescore"]) == (True, False)
    assert (by_id["C2"]["can_retry"], by_id["C2"]["can_rescore"]) == (True, False)
    assert (by_id["C3"]["can_retry"], by_id["C3"]["can_rescore"]) == (False, True)
    assert (queue.detail_case(batch, "C3")["can_retry"], queue.detail_case(batch, "C3")["can_rescore"]) == (False, True)

    # Retry includes C1 and C2 (both incomplete), excludes C3 (complete answer already saved).
    retried = queue.rerun(batch, "retry")
    assert [row["id"] for row in queue.detail(retried)["cases"]] == ["C1", "C2"]

    # Rescore accepts C3, rejects C1/C2/duplicates/unknown IDs.
    rescored = queue.rerun(batch, "rescore", ["C3"])
    assert [row["id"] for row in queue.detail(rescored)["cases"]] == ["C3"]


def test_scoring_restart_marks_interrupted_and_route_checks_jev_arch_and_ids(monkeypatch, tmp_path):
    monkeypatch.setattr("app.evaluation.runtime_manifest", lambda _: {})
    config = LiteratureSettings(enabled=True, data_dir=tmp_path)
    queue = EvaluationQueue(config)
    queue.initialize()
    flow_spec = next(case for case in cases() if case["id"] == "FLOW01")
    daily_spec = next(case for case in cases() if case["id"] == "FS8-025")
    batch = queue.create([daily_spec, flow_spec])
    with queue.db(immediate=True) as db:
        db.execute("UPDATE evaluations SET status='scoring', run_id='r1', answer=? WHERE batch=? AND id=?",
                   (dumps({"status": "completed", "answer": "saved"}), batch, daily_spec["id"]))
        db.execute("UPDATE evaluations SET status='answering', run_id='r2' WHERE batch=? AND id=?",
                   (batch, flow_spec["id"]))

    # Start and stop worker to trigger startup recovery on scoring/answering rows.
    worker = EvaluationQueue(config)
    worker.start()
    deadline = monotonic() + 5
    while monotonic() < deadline:
        state = worker.detail(batch)
        if all(row["status"] == "interrupted" for row in state["cases"]):
            break
        sleep(0.02)
    worker.close()

    recovered = worker.detail(batch)
    by_id = {row["id"]: row for row in recovered["cases"]}
    assert by_id[daily_spec["id"]]["status"] == "interrupted"
    assert by_id[daily_spec["id"]]["can_retry"] is False
    assert by_id[daily_spec["id"]]["can_rescore"] is True
    assert "评分" in by_id[daily_spec["id"]]["error"]
    assert by_id[flow_spec["id"]]["status"] == "interrupted"
    assert by_id[flow_spec["id"]]["can_retry"] is True
    assert by_id[flow_spec["id"]]["can_rescore"] is False

    # HTTP route pre-checks: missing QA_JEV_API_KEY -> 503; invalid/duplicate/incomplete ids -> 422.
    monkeypatch.setenv("QA_JEV_API_KEY", "")
    app = FastAPI()
    app.include_router(router(config, "test-token"))
    with TestClient(app, headers={"Authorization": "Bearer test-token"}) as client:
        assert client.post(f"/api/v1/evaluation/runs/{batch}/rescore", json={"ids": [daily_spec["id"], daily_spec["id"]]}).status_code == 422
        assert client.post(f"/api/v1/evaluation/runs/{batch}/rescore", json={"ids": [daily_spec["id"], "NO_SUCH_ID"]}).status_code == 422
        assert client.post(f"/api/v1/evaluation/runs/{batch}/rescore", json={"ids": [daily_spec["id"], flow_spec["id"]]}).status_code == 422
        assert client.post(f"/api/v1/evaluation/runs/{batch}/rescore", json={"ids": [daily_spec["id"]]}).status_code == 503
        assert client.post(f"/api/v1/evaluation/runs/{batch}/retry").status_code == 503

    # Specialists architecture rejects intent cases on /retry and first_round on /retry.
    monkeypatch.setenv("QA_JEV_API_KEY", "test-only-key")
    spec_config = LiteratureSettings(enabled=True, data_dir=tmp_path, agent_architecture="specialists")
    spec_app = FastAPI()
    spec_app.include_router(router(spec_config, "test-token"))
    first_round_batch = queue.create([daily_spec], run_mode="first_round")
    with queue.db(immediate=True) as db:
        db.execute("UPDATE evaluations SET status='answer_failed' WHERE batch=?", (first_round_batch,))
    with TestClient(spec_app, headers={"Authorization": "Bearer test-token"}) as client:
        # FLOW01 is retryable in `batch`, so specialists must reject retrying an intent case.
        assert client.post(f"/api/v1/evaluation/runs/{batch}/retry").status_code == 422
        assert client.post(f"/api/v1/evaluation/runs/{first_round_batch}/retry").status_code == 422

    # Single architecture allows retrying first_round WITHOUT QA_JEV_API_KEY.
    monkeypatch.setenv("QA_JEV_API_KEY", "")
    single_app = FastAPI()
    single_app.include_router(router(config, "test-token"))
    with TestClient(single_app, headers={"Authorization": "Bearer test-token"}) as client:
        assert client.post(f"/api/v1/evaluation/runs/{first_round_batch}/retry").status_code == 202


def test_claim_cases_is_atomic_and_flushes_pending_interrupt_after_lock_error(monkeypatch, tmp_path):
    monkeypatch.setattr("app.evaluation.runtime_manifest", lambda _: {})
    queue = EvaluationQueue(LiteratureSettings(enabled=True, data_dir=tmp_path))
    queue.initialize()
    batch = queue.create([dict(id="C1", group="non_paper", category="daily", question="q", prompt="q", reference={})])

    claimed = queue.claim_cases(7)
    assert len(claimed) == 1 and claimed[0]["status"] == "answering"
    assert queue.claim_cases(7) == []
    assert queue.detail(batch)["cases"][0]["status"] == "answering"

    # Simulate transient SQLite OperationalError when marking interrupted after a worker crash.
    real_update = queue.update
    fail_budget = {"left": 6}

    def flaky_update(row, **values):
        if fail_budget["left"] > 0:
            fail_budget["left"] -= 1
            raise sqlite3.OperationalError("database is locked")
        return real_update(row, **values)

    monkeypatch.setattr(queue, "update", flaky_update)
    monkeypatch.setattr(queue, "run_case", lambda row: (_ for _ in ()).throw(RuntimeError("boom")))
    done = Event()
    queue.run_work_item(claimed[0], done)
    assert done.is_set()
    # Pending interrupt was recorded instead of losing state or re-queuing.
    assert (batch, "C1") in queue._pending_interrupts
    assert queue.claim_cases(7) == []
    # Next flush settles the row cleanly once SQLite unlocks.
    fail_budget["left"] = 0
    queue._flush_pending_interrupts()
    assert queue.detail(batch)["cases"][0]["status"] == "interrupted"
    assert not queue._pending_interrupts


def test_close_terminates_active_subprocess_tree(tmp_path):
    import os
    import sys
    from threading import Thread

    queue = EvaluationQueue(LiteratureSettings(enabled=True, data_dir=tmp_path))
    pid_file = tmp_path / "pids.txt"
    script = (
        "import os, pathlib, subprocess, sys, time; "
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
        "pathlib.Path(sys.argv[1]).write_text(f'{os.getpid()},{child.pid}', encoding='utf-8'); "
        "time.sleep(60)"
    )
    errors = []

    def runner():
        try:
            queue.run_subprocess([sys.executable, "-c", script, str(pid_file)], timeout=60, check=True)
        except Exception as exc:
            errors.append(exc)

    worker = Thread(target=runner, daemon=True)
    worker.start()
    deadline = monotonic() + 5
    while monotonic() < deadline and not pid_file.is_file():
        sleep(0.05)
    assert pid_file.is_file()
    parent_pid, child_pid = map(int, pid_file.read_text(encoding="utf-8").split(","))

    queue.close()
    worker.join(timeout=5)
    assert not worker.is_alive()
    assert not queue._active_procs

    def pid_alive(pid):
        if os.name == "nt":
            import ctypes
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            STILL_ACTIVE = 259
            handle = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if not handle:
                return False
            try:
                code = ctypes.c_ulong()
                ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
                return code.value == STILL_ACTIVE
            finally:
                ctypes.windll.kernel32.CloseHandle(handle)
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False

    deadline = monotonic() + 3
    while monotonic() < deadline and (pid_alive(parent_pid) or pid_alive(child_pid)):
        sleep(0.05)
    assert not pid_alive(parent_pid)
    assert not pid_alive(child_pid)


def test_run_history_uses_one_connection_and_matches_details(monkeypatch, tmp_path):
    queue = EvaluationQueue(LiteratureSettings(data_dir=tmp_path))
    queue.initialize()
    spec = dumps({"group": "literature", "category": "single"})
    answer = dumps({"model": "deepseek-flash", "model_calls": [{"usage": {"total_tokens": 60}}]})
    with queue.db() as db:
        db.executemany("""INSERT INTO batches(id,created_at,parent,manifest,suite) VALUES(?,?,?,?,?)""", [
            ("origin", "2026-01-01", None, dumps({"commit": "answer"}), "regression"),
            ("rescore", "2026-01-02", "origin", dumps({"commit": "grade", "cases_hash": "h"}), "regression"),
            ("rerun", "2026-01-03", "origin", dumps({"commit": "fresh"}), "regression"),
            ("empty", "2026-01-04", None, dumps({}), "regression"),
            ("sealed", "2026-01-05", None, dumps({}), "holdout"),
        ])
        db.executemany("""INSERT INTO evaluations(batch,id,position,spec,status,run_id,answer,grade,deepseek_tokens,
            deepseek_usage_incomplete) VALUES(?,?,?,?,?,?,?,?,?,?)""", [
            ("origin", "B", 1, spec, "scored", "run-b", answer, dumps({"score": 70}), 60, 0),
            ("origin", "A", 0, spec, "answer_failed", "run-a", None, None, 0, 0),
            ("rescore", "B", 0, spec, "scored", "run-b", answer, dumps({"score": 80}), 0, 0),
            ("rerun", "B", 0, spec, "queued", "run-new", None, None, 0, 0),
        ])
        db.execute("INSERT INTO calibrations(batch,id,timestamp,score,reason) VALUES('origin','B','t',75,'r')")
    expected = [queue.detail(key, include_metrics=False) for key in ("empty", "rerun", "rescore", "origin")]

    connections = []
    original_connect = sqlite3.connect
    monkeypatch.setattr("app.evaluation.sqlite3.connect", lambda *a, **k: connections.append(a) or original_connect(*a, **k))
    history = queue.history("regression")
    assert len(connections) == 1
    assert history == expected
    by_id = {run["id"]: run for run in history}
    assert by_id["rescore"]["manifest"] == {"commit": "answer", "cases_hash": "h"}
    assert by_id["rerun"]["manifest"]["commit"] == "fresh"
    assert by_id["origin"]["deepseek_usage"] == {"total_tokens": 60, "incomplete": True}
    assert by_id["empty"]["deepseek_usage"] == {"total_tokens": 0, "incomplete": False} and by_id["empty"]["cases"] == []
    assert [case["id"] for case in by_id["origin"]["cases"]] == ["A", "B"]
    assert by_id["origin"]["cases"][1]["calibrated_score"] == 75
    assert all(run["telemetry"] is None for run in history)
    assert [run["id"] for run in queue.history("holdout")] == ["sealed"]
    assert queue.history("holdout", limit=0) == []


def test_runtime_manifest_covers_grading_scripts_and_review_switches(monkeypatch, tmp_path):
    from app import evaluation_catalog

    (tmp_path / "chroma").mkdir()
    hashed = []
    original = Path.read_bytes

    def spy(path):
        hashed.append(path)
        return original(path)

    monkeypatch.setattr(Path, "read_bytes", spy)
    for key in ("RAG_EVIDENCE_REVIEW_ENABLED", "RAG_CORRECTIVE_REVIEW_ENABLED", "RAG_ANSWER_GUIDANCE_ENABLED"):
        monkeypatch.setenv(key, "true")
    monkeypatch.setenv("RAG_QUERY_REWRITE_MODE", "hyde")
    config = SimpleNamespace(library_root=tmp_path, agent_architecture="single", timeout_seconds=370)
    manifest = evaluation_catalog.runtime_manifest(config)
    relative = {path.relative_to(evaluation_catalog.ROOT).as_posix() for path in hashed
                if path.is_relative_to(evaluation_catalog.ROOT)}
    assert {
        "backend/app/experiment_semantics.json",
        "backend/agent_runner.py",
        "backend/eval_runtime/evaluation_web_grade.py",
        "backend/eval_runtime/grade_agent_eightpapers_20261105.py",
        "backend/eval_runtime/judge_qa_jev.py",
        "backend/eval_runtime/evaluation_groups.py",
        "backend/eval_runtime/report_regression_baseline_20261106.py",
    } <= relative
    assert not any(path.startswith("scripts/") for path in relative)
    assert manifest["configuration"]["RAG_QUERY_REWRITE_MODE"] == "hyde"
    assert all(manifest["configuration"][key] == "true" for key in
               ("RAG_EVIDENCE_REVIEW_ENABLED", "RAG_CORRECTIVE_REVIEW_ENABLED", "RAG_ANSWER_GUIDANCE_ENABLED"))


class _FakeCursor:
    def __init__(self, columns, rows):
        self.description = [SimpleNamespace(name=name) for name in columns]
        self.rows = rows

    def fetchall(self):
        return list(self.rows)


class _FakeDatabase:
    def __init__(self, results):
        self.results = results

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def execute(self, query):
        if isinstance(query, str) and query in self.results:
            return _FakeCursor(*self.results[query])
        return _FakeCursor(["x"], [])


@pytest.mark.parametrize("actual,frozen,ok", [
    ([("P1", Decimal("50.00"), 3)], [["P1", 50.0, 3.0]], True),
    ([("P1", 2, Decimal("0.10"))], [["P1", 2.0, 0.1]], True),
    ([("P1", Decimal("50.00"), 3)], [["P1", "50.00", 3]], True),
    ([("P1", Decimal("50.01"), 3)], [["P1", 50.0, 3]], False),
    ([("P1", Decimal("50.00"), 3)], [["P2", 50.0, 3]], False),
])
def test_holdout_sql_references_compare_numbers_by_value(monkeypatch, actual, frozen, ok):
    from app import evaluation_catalog

    query = "SELECT sample, value, n FROM fiber.v ORDER BY sample"
    monkeypatch.setattr(evaluation_catalog, "ALLOWED", set())
    monkeypatch.setattr(evaluation_catalog, "validate_sql", lambda statement: (statement, None))
    monkeypatch.setattr(evaluation_catalog, "connect",
                        lambda: _FakeDatabase({query: (["sample", "value", "n"], actual)}))
    case = dict(id="FSHO-S01", holdout={}, reference=dict(sql_references=[
        dict(sql=query, columns=["sample", "value", "n"], rows=frozen, ordered=True)]))
    if ok:
        snapshot = evaluation_catalog.database_snapshot([case])
        assert snapshot["references"]["FSHO-S01"][0]["columns"] == ["sample", "value", "n"]
    else:
        with pytest.raises(ValueError, match="Holdout"):
            evaluation_catalog.database_snapshot([case])


def test_reference_value_normalization_treats_equal_numbers_as_equal():
    from app.evaluation_catalog import comparable

    assert comparable(Decimal("50.00")) == comparable(50.0) == comparable(50) == comparable("50.00") == "50"
    assert comparable(0.30000000000000004) == comparable(Decimal("0.3"))
    assert comparable(True) is True and comparable(None) is None
    assert comparable("P-001") == "P-001" and comparable("001") == comparable(1)
    assert comparable(Decimal("50.5")) != comparable(50)
    assert comparable([Decimal("1.0"), {"k": 2.0}]) == ["1", {"k": "2"}]
