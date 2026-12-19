"""Offline scenarios exercising the website, Agent checkpoints and actual tool processes."""
import json
import socket
from hashlib import sha256
from math import ceil
from statistics import median
from threading import Event, Thread
from time import monotonic, sleep
from types import SimpleNamespace

import httpx
import pytest
import uvicorn
from fastapi import FastAPI
from fastapi.testclient import TestClient

import agent_runner
from app import agent_answer, literature
from eval_runtime.system_closure import ClosureReport, load_scenarios
from literature_rag.application.agent_checkpoint import PauseController, read_snapshot
from literature_rag.application.tools import ToolTraceStore
from literature_rag.state_io import save_state
from tests import test_question_intent as workflow
from tests.test_literature_api import finished
from tests.test_qa_progress import _parse_sse
from tests.test_worker_session import isolated_worker

BASE = "/api/v1/literature"


def test_system_report_rejects_missing_and_skipped_tests(tmp_path):
    cases = load_scenarios()
    assert len(cases) == 12 and len({case["category"] for case in cases}) == 4
    path = tmp_path / "reports" / "run.jsonl"
    report = ClosureReport(cases[:2], path)
    node = cases[0]["tests"][0]
    for suffix, outcome in (("[a]", "passed"), ("[b]", "skipped")):
        for phase in ("setup", "call", "teardown"):
            status = outcome if phase == "call" else "passed"
            report.pytest_runtest_logreport(SimpleNamespace(
                nodeid=node + suffix, when=phase, duration=.01, outcome=status, passed=status == "passed",
                user_properties=[("closure", {"count": 1}), ("private", "not_exported")],
            ))
    config = SimpleNamespace(pluginmanager=SimpleNamespace(get_plugin=lambda _: None))
    session = SimpleNamespace(config=config, exitstatus=0)
    report.pytest_sessionfinish(session, 0)
    assert session.exitstatus == pytest.ExitCode.TESTS_FAILED
    raw = path.read_text(encoding="utf-8")
    assert "not_exported" not in raw
    skipped, missing = map(json.loads, raw.splitlines())
    assert skipped["status"] == missing["status"] == "failed"
    assert skipped["test_count"] == 2 and skipped["metrics"][node + "[a]"] == {"count": 1}
    assert skipped["failures"] == [node + "[b] call skipped"]
    assert missing["test_count"] == 0 and "not collected" in missing["failures"][0]


@pytest.fixture
def app_factory(tmp_path, monkeypatch):
    monkeypatch.setattr(agent_answer, "ROOT", tmp_path)
    config = literature.LiteratureSettings(
        _env_file=None, enabled=True, data_dir=tmp_path / ".rag-data", library_dir=tmp_path,
        engine="agent", agent_architecture="single",
    )

    def create():
        app = FastAPI()
        app.include_router(literature.router(config))
        return app

    return create


def test_turns_across_restart(app_factory, monkeypatch, record_property):
    prompts = []
    turns = [
        ("记下筛选条件：针叶木，4000 转。", "针叶木，4000 转。"),
        ("把转数改为 8000，其他不变。", "针叶木，8000 转。"),
        ("浆种改为阔叶木。", "阔叶木，8000 转。"),
        ("这是一段新对话。", "你好。"),
    ]

    def answer(config, question):
        expected = dict(turns)[question]
        state, calls, tools = workflow.run(
            question, dict(type="answer", answer=expected),
            run_id=agent_answer._CURRENT_RUN_ID.get(),
            conversation_history=agent_answer._CONVERSATION_HISTORY.get(),
        )
        prompts.append([(m["role"], m["content"]) for m in calls[0]["messages"][1:]])
        assert state["status"] == "completed" and not tools
        return dict(status="answered", answer=state["answer"], citations=[])

    monkeypatch.setattr(literature, "run_answer", answer)
    ids = []
    # Recreate the API before the third turn. The model stub only supplies the
    # reply. Compare the actual inputs at the adapter boundary, including roles.
    for indexes in ((0, 1), (2, 3)):
        with TestClient(app_factory()) as client:
            for i in indexes:
                body = dict(question=turns[i][0])
                if i in (1, 2):
                    body["conversation_id"] = ids[0]
                response = client.post(BASE + "/ask", json=body)
                assert response.status_code == 202
                ids.append(response.json()["id"])
                record = finished(client, ids[-1])
                assert record["status"] == "answered" and record["result"]["answer"] == turns[i][1]
                if i == 3:
                    assert record["conversation_id"] == ids[3] != ids[0]
                    assert record["turn_index"] == 1 and record["parent_id"] is None
            thread = client.get(BASE + "/conversations/" + ids[0]).json()["turns"]
    assert [t["id"] for t in thread] == ids[:3]
    assert [t["turn_index"] for t in thread] == [1, 2, 3]
    assert [t["parent_id"] for t in thread] == [None, *ids[:2]]
    assert len(prompts) == 4
    matches = []
    for i, messages in enumerate(prompts):
        prior = turns[:i] if i < 3 else []
        expected = [pair for q, a in prior for pair in (("user", q), ("assistant", a))]
        assert messages[-1] == ("user", turns[i][0])
        # Historical turns include a label and instructions on citation scope.
        matches.append([(role, text.rsplit("\n", 1)[-1]) for role, text in messages[:-1]] == expected)
    record_property("closure", dict(history_turns=[len(m) // 2 for m in prompts], saved_turns=len(thread),
                                    context_matches=sum(matches[1:3]), context_checks=2,
                                    isolated_sessions=int(matches[3]), session_checks=1))
    assert all(matches)


@pytest.fixture
def live_api(app_factory):
    # TestClient buffers the entire stream. Measure on loopback with an actual
    # HTTP client and let receipt of each frame release the next state change.
    server = uvicorn.Server(uvicorn.Config(app_factory(), log_level="error", http="h11"))
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{sock.getsockname()[1]}{BASE}/"
        thread = Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            deadline = monotonic() + 10
            while not server.started and thread.is_alive() and monotonic() < deadline:
                sleep(.01)
            assert server.started
            with httpx.Client(base_url=url, timeout=8, trust_env=False) as client:
                yield client
        finally:
            server.should_exit = True
            thread.join(timeout=10)
            assert not thread.is_alive()


def _frames(response):
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    lines = []
    for line in response.iter_lines():
        if line:
            lines.append(line)
        else:
            yield from _parse_sse("\n".join(lines))
            lines = []
    assert not lines, "truncated SSE frame"


def _stream_case(client, monkeypatch, record_property, *, reconnect=False, fail=False):
    started, release, runs = Event(), Event(), []

    def answer(config, question):
        runs.append(agent_answer._CURRENT_RUN_ID.get())
        started.set()
        assert release.wait(15)
        if fail:
            raise literature.HTTPException(503, "private_fixture_error")
        return dict(status="answered", answer="完成核对", citations=[])

    monkeypatch.setattr(literature, "run_answer", answer)
    start = monotonic()
    try:
        response = client.post("ask", json={"question": "核对实验样本"})
        assert response.status_code == 202
        record_id = response.json()["id"]
        url = "history/" + record_id
        with client.stream("GET", url + "/stream") as stream:
            frames = _frames(stream)
            name, first = next(frames)
            first_ms = (monotonic() - start) * 1000
            assert name == "progress" and first["phase"] == "planning"
            phases = [first["phase"]]
            if not reconnect:
                if not fail:
                    # The record has already been accepted, but the background
                    # job may not yet have bound its run ID on a busy machine.
                    assert started.wait(5)
                    folder = agent_answer.web_run_folder(runs[0])
                    folder.mkdir(parents=True, exist_ok=True)
                    tool = dict(status="running", request={"tool": "describe_experiment_data"})
                    state = dict(status="running", tool_calls=[tool], model_calls=[dict(stage="decide")])
                    save_state(folder / "state.json", state)
                    name, current = next(frames)
                    assert name == "progress" and current["phase"] == "investigating"
                    phases.append(current["phase"])
                    tool["status"] = "completed"
                    state["model_calls"].append(dict(stage="finalize"))
                    save_state(folder / "state.json", state)
                    name, current = next(frames)
                    assert name == "progress" and current["phase"] == "finalizing"
                    phases.append(current["phase"])
                release.set()
                tail = list(frames)
        if reconnect:
            assert client.get(url).json()["status"] == "processing"
            with client.stream("GET", url + "/stream") as stream:
                frames = _frames(stream)
                name, current = next(frames)
                assert name == "progress" and current["phase"] == first["phase"]
                release.set()
                tail = list(frames)
        complete_ms = (monotonic() - start) * 1000
    finally:
        release.set()
    assert len(runs) == 1
    assert [name for name, _ in tail] == ["complete"]
    final = tail[0][1]
    assert final["id"] == record_id and final == client.get(url).json()
    assert _parse_sse(client.get(url + "/stream").text) == tail
    if fail:
        assert final["status"] == "failed" and final["reason_code"] == "worker_error"
        assert "private_fixture_error" not in str(final)
    else:
        assert final["status"] == "answered" and final["result"]["answer"] == "完成核对"
    record_property("closure", dict(first_progress_ms=round(first_ms, 2), complete_ms=round(complete_ms, 2),
                                    phases=phases, connections=2 if reconnect else 1,
                                    terminal_status=final["status"], worker_runs=len(runs)))


def test_stream_over_http(live_api, monkeypatch, record_property):
    _stream_case(live_api, monkeypatch, record_property)


def test_stream_reconnect(live_api, monkeypatch, record_property):
    _stream_case(live_api, monkeypatch, record_property, reconnect=True)


def test_stream_failure(live_api, monkeypatch, record_property):
    _stream_case(live_api, monkeypatch, record_property, fail=True)


def test_pause_at_dependency_boundary(tmp_path, app_factory, monkeypatch, record_property):
    sql, paper = "查本地最高样本打浆转数", "按实际转数查论文"
    question = f"{sql}；{paper}"
    replies = [
        workflow.decision(
            workflow.task("sample", "sql", sql),
            workflow.task("paper", "literature", paper, parent="sample", keys=["beating_revolutions"]),
            actions=[workflow.propose("sample", workflow.directory())],
        ),
        [workflow.action("query_experiment_data", task_id="sample", reason="Read actual result", sql=workflow.SQL)],
        [workflow.action("search_literature", task_id="paper", reason="Use actual value", query="8000 revolutions PFI")],
        workflow.finish("库内样本为 8000 转 [1]。论文讨论该档位 [2]。"),
    ]
    store = ToolTraceStore(tmp_path / ".rag-data/tool-traces.sqlite3")
    entered, release = Event(), Event()
    runs, tools, states = [], [], []

    def execute(request):
        tool = request["tool"]
        tools.append(tool)
        if tool == "describe_experiment_data":
            result = dict(views=[dict(name=workflow.VIEW)])
        elif tool == "query_experiment_data":
            entered.set()
            assert release.wait(12)
            result = dict(view=workflow.VIEW, columns=["beating_revolutions"], rows=[[8000]])
        else:
            assert tool == "search_literature"
            result = dict(evidence=[dict(ref="[1]", document_id=workflow.PAPER, filename="test.pdf",
                                         page_start=1, page_end=1, chunk_id="c",
                                         text="8000 revolutions measured in the paper.")])
        record = dict(call_id=f"call-{len(tools)}", run_id=runs[-1], status="completed", input=request, result=result)
        store.complete(record)
        return dict(status="completed", call_id=record["call_id"], result=record["result"])

    def worker(args, env, payload, hard_timeout):
        rid = args[args.index("--run-id") + 1]
        runs.append(rid)
        folder = agent_answer.web_run_folder(rid)
        folder.mkdir(parents=True, exist_ok=True)
        digest = args[args.index("--resume-digest") + 1] if "--resume-digest" in args else None
        controller = PauseController(folder, {}, store.evidence, digest)
        state, prompts, _ = workflow.run(
            json.loads(payload)["question"], *replies[2 if digest else 0:],
            run_id=rid, pause_controller=controller, executor=execute,
        )
        states.append((state, prompts))
        save_state(folder / "state.json", state)
        return 0, ""

    monkeypatch.setattr(agent_answer, "run_tracked_worker", worker)
    with TestClient(app_factory()) as client:
        response = client.post(BASE + "/ask", json=dict(question=question))
        assert response.status_code == 202
        record_id = response.json()["id"]
        url = BASE + "/history/" + record_id
        try:
            assert entered.wait(5)
            assert client.post(url + "/pause").json()["pausing"]
        finally:
            release.set()
        assert finished(client, record_id)["status"] == "paused"
        before = list(tools)
        assert before == ["describe_experiment_data", "query_experiment_data"]
        checkpoint = agent_answer.web_run_folder(runs[0]) / "checkpoint.json"
        snapshot = read_snapshot(checkpoint, sha256(checkpoint.read_bytes()).hexdigest(), runs[0], question)
        assert snapshot.stage == "collect"
    with TestClient(app_factory()) as client:
        assert client.get(url).json()["status"] == "paused"
        assert client.post(url + "/resume").status_code == 202
        done = finished(client, record_id)
        assert done["status"] == "answered"
        assert [c["ref"] for c in done["result"]["citations"]] == ["[1]", "[2]"]
    assert runs == [runs[0], runs[0]]
    after = tools[len(before):]
    record_property("closure", dict(stage=snapshot.stage, before=before, after=after,
                                    repeated_tools=sum(tool in before for tool in after),
                                    model_calls=len(states[1][0]["model_calls"]),
                                    citations=len(done["result"]["citations"])))
    assert tools == before + ["search_literature"]
    assert not checkpoint.exists()
    state, prompts = states[1]
    assert len(states[0][1]) == len(prompts) == 2
    assert len(state["model_calls"]) == 4 and state["budget_usage"]["tools"] == 3
    assert [item["stage"] for item in state["resumptions"]] == [snapshot.stage]
    assert state["tool_calls"][-1]["workflow_inputs"]["sample"]["beating_revolutions"]["value"] == 8000
    assert '"value": 8000' in str(prompts[0]["messages"])


def test_worker_cold_warm(tmp_path, monkeypatch, record_property):
    library, chunks, store = isolated_worker(tmp_path, monkeypatch)
    table = dict(tool="read_table", document_id="paper", chunk_id=chunks[2].id, reason="核对表格")

    def measure(run_id, call):
        body = dict(tool_call=table, run_id=run_id, data_dir=str(library))
        start = monotonic()
        response = call(body, 15)
        ms = (monotonic() - start) * 1000
        assert response["status"] == "completed"
        call_id = response.pop("call_id")
        assert response["result"]["evidence_scope"].pop("run_id") == run_id
        return response, call_id, ms

    baseline, first_id, once_ms = measure("baseline", agent_runner.run_tool_worker)
    reference, = store.evidence("baseline")
    assert reference.pop("call_ids") == [first_id]
    assert reference["ref"] == "[1]"
    all_ids = {first_id}
    cold, warm = [], []
    for rid in ("question-a", "question-b"):
        pool = agent_runner.QuestionWorkerPool(rid)
        ids = []
        try:
            for i in range(11):
                actual, call_id, ms = measure(rid, pool.call)
                assert actual == baseline
                assert call_id not in all_ids
                all_ids.add(call_id)
                ids.append(call_id)
                (warm if i else cold).append(ms)
                current, = [w.process for w in pool._workers if w.process]
                if i == 0:
                    proc = current
                assert current is proc
        finally:
            pool.close()
        assert proc.poll() is not None
        assert [record["call_id"] for record in store.read(rid)] == ids
        snapshot, = store.evidence(rid)
        assert snapshot.pop("call_ids") == ids
        assert snapshot == reference

    # Timings are observations. Gate on reuse and result identity across runs,
    # so a slow CI machine cannot by itself cause a regression failure.
    record_property("closure", dict(
        one_shot_ms=round(once_ms, 3), cold_n=len(cold), warm_n=len(warm),
        cold_median_ms=round(median(cold), 3), warm_median_ms=round(median(warm), 3),
        warm_p95_ms=round(sorted(warm)[ceil(.95 * len(warm)) - 1], 3),
        median_speedup=round(median(cold) / median(warm), 2) if median(warm) else None,
        matching_reads=len(all_ids) - 1,
    ))
