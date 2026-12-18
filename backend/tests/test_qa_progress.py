import json
import socket
import sqlite3
from threading import Event, Thread
from time import monotonic, sleep

import httpx
import pytest
import uvicorn
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import agent_answer, literature
from app.qa_history import HistoryStore
from app.qa_progress import project_progress, read_live_progress

_clients = []


@pytest.fixture(autouse=True)
def close_clients():
    yield
    while _clients:
        _clients.pop().__exit__(None, None, None)


def _client_for(config):
    app = FastAPI()
    app.include_router(literature.router(config))
    client = TestClient(app)
    client.__enter__()
    _clients.append(client)
    return client


def _parse_sse(raw_text: str) -> list[tuple[str, dict]]:
    events: list[tuple[str, dict]] = []
    for block in raw_text.replace("\r\n", "\n").split("\n\n"):
        if not block.strip():
            continue
        event_name = "message"
        data_lines: list[str] = []
        for line in block.split("\n"):
            if not line or line.startswith(":"):
                continue
            if line.startswith("event:"):
                event_name = line.split(":", 1)[1].strip()
            elif line.startswith("data:"):
                data_lines.append(line.split(":", 1)[1].strip())
        if data_lines:
            events.append((event_name, json.loads("\n".join(data_lines))))
    return events


def test_project_progress_defaults_when_state_missing():
    snap = project_progress(None, status="processing", elapsed_ms=420)
    assert snap["phase"] == "planning"
    assert snap["elapsed_ms"] == 420
    assert snap["evidence_count"] == 0
    assert snap["tasks"] == []
    assert len(snap["steps"]) == 1
    assert snap["steps"][0]["status"] == "running"


def test_project_progress_covers_tools_and_sanitizes_internal_details():
    state = {
        "status": "running",
        "paper_directory": [
            {"document_id": "doc_1", "label": "Li、Zhao与He（2020）"},
        ],
        "question_intent": {
            "tasks": [
                {"id": "lit_1", "kind": "literature", "goal": "查表 1(b) 最高 CI-XI 转数", "status": "outputs_ready"},
                {"id": "sql_1", "kind": "sql", "goal": "按该转数查本地实验打浆度与抗张指数", "status": "ready"},
            ]
        },
        "tool_calls": [
            {
                "status": "completed",
                "request": {
                    "tool": "search_literature",
                    "document_id": "doc_1",
                    "query": "Table 1(b) hardwood CI-XI",
                },
                "result": {
                    "status": "completed",
                    "result": {
                        "evidence": [{"ref": "[1]"}, {"ref": "[2]"}],
                        "citation_records": [
                            {"ref": "[1]", "citable": True},
                            {"ref": "[2]", "citable": True},
                        ],
                    },
                },
            },
            {
                "status": "completed",
                "request": {
                    "tool": "find_table",
                    "document_id": "doc_1",
                    "table_number": "1",
                    "reason": "定位表 1",
                },
                "result": {"status": "completed", "result": {"citation_records": []}},
            },
            {
                "status": "completed",
                "request": {
                    "tool": "read_table",
                    "document_id": "doc_1",
                    "table_number": "1",
                    "reason": "读取表 1(b) 数值",
                },
                "result": {
                    "status": "completed",
                    "result": {
                        "citation_records": [{"ref": "[3]", "citable": True}],
                    },
                },
            },
            {
                "status": "blocked",
                "request": {"tool": "publish_task_output", "output": "beating_revolutions"},
                "result": {
                    "status": "blocked",
                    "error_code": "INVALID_OUTPUT",
                    "notice": "internal Traceback D:/secret/path/file.py",
                },
            },
            {
                "status": "completed",
                "request": {"tool": "publish_task_output", "output": "beating_revolutions"},
                "result": {
                    "status": "completed",
                    "result": {"output": "beating_revolutions", "ref": "[3]", "value": 4000},
                },
            },
            {
                "status": "completed",
                "request": {"tool": "describe_experiment_data"},
                "result": {
                    "status": "completed",
                    "result": {"views": [{"name": "fiber.v_beating_analysis"}, {"name": "fiber.v_blend_analysis"}]},
                },
            },
            {
                "status": "completed",
                "request": {
                    "tool": "query_experiment_data",
                    "sql": "SELECT beating_degree, tensile_index FROM fiber.v_beating_analysis WHERE secret_token = 'abc'",
                },
                "result": {
                    "status": "completed",
                    "result": {
                        "views": ["fiber.v_beating_analysis"],
                        "columns": ["beating_degree", "tensile_index"],
                        "rows": [[45.2, 68.4]],
                        "row_count": 1,
                        "citation_records": [{"ref": "[4]", "citable": True}],
                    },
                },
            },
            {
                "status": "running",
                "request": {"tool": "view_image", "document_id": "doc_1", "label": "Fig. 2", "reason": "核对曲线趋势"},
                "result": None,
            },
        ],
        "model_calls": [{"stage": "decide"}],
    }

    state["citation_validation"] = {"status": "pending", "available_records": []}
    for call in state["tool_calls"]:
        if call["status"] == "completed":
            call["model_delivery"] = {"status": "delivered"}
    snap = project_progress(state, status="processing", elapsed_ms=3500)
    serialized = json.dumps(snap, ensure_ascii=False)
    assert snap["phase"] == "investigating"
    assert snap["evidence_count"] == 4  # [1],[2],[3],[4] — publish_task_output NOT double-counted
    assert len(snap["tasks"]) == 2
    assert snap["steps"][0]["label"] == "已拆解为 2 项任务（文献检索 · 实验数据）"
    assert snap["steps"][1]["label"] == "检索文献：Li、Zhao与He（2020） · 命中 2 段"
    assert snap["steps"][2]["label"] == "定位论文表格：Table 1 · Li、Zhao与He（2020）"
    assert snap["steps"][3]["label"] == "读取论文表格：Table 1 · Li、Zhao与He（2020）"
    assert snap["steps"][4]["status"] == "blocked"
    assert snap["steps"][4]["label"] == "校核前置任务交付证据"
    assert snap["steps"][6]["detail"] == "视图：v_beating_analysis, v_blend_analysis"
    assert snap["steps"][7]["label"] == "查询实验数据（返回 1 行）"
    assert "v_beating_analysis" in snap["steps"][7]["detail"]
    assert "beating_degree" in snap["steps"][7]["detail"]
    assert snap["headline"] == "查看论文原图 Fig. 2 · Li、Zhao与He（2020）"
    # Ensure no raw SQL literals, stack traces, or local paths leak.
    assert "secret_token" not in serialized
    assert "Traceback" not in serialized
    assert "D:/secret" not in serialized


def test_pending_progress_counts_distinct_delivered_citable_refs_only():
    def call(ref, delivery, citable=True):
        return dict(status="completed", request={"tool": "read_table"}, model_delivery={"status": delivery},
                    result={"result": {"citation_records": [{"ref": ref, "citable": citable}]}})

    state = dict(citation_validation=dict(status="pending", available_records=[]), tool_calls=[
        call("[1]", "delivered"), call("[1]", "delivered"), call("[2]", "withheld"),
        call("[3]", "delivered", False), call("[4]", None),
    ])
    assert project_progress(state)["evidence_count"] == 1
    state["citation_validation"] = dict(status="passed", available_records=[])
    assert project_progress(state)["evidence_count"] == 0


def test_rejected_arguments_and_free_text_are_safe_to_project():
    private = "SELECT 'SECRET_TEST' FROM /tmp/private.pdf"
    calls = [
        dict(tool="describe_experiment_data", views=1), dict(tool="describe_experiment_data", views=[private]),
        dict(tool="query_experiment_data", reason=private, sql=private),
        dict(tool="read_table", table_number=private, reason=private), dict(tool="search_literature", query=private),
        dict(tool="view_image", label=private), dict(tool="publish_task_output", output=private),
        dict(tool="calculate_change", expression=private), dict(tool="read_section", reason=private),
    ]
    state = dict(question_intent=dict(tasks=[dict(kind="sql", id=private, goal=private, status=private)]),
                 paper_directory=[dict(document_id="doc", filename=private)],
                 tool_calls=[dict(status="blocked", request=dict(c, document_id="doc"),
                                  result={"result": {"columns": [private], "views": [private]}}) for c in calls])
    snapshot = project_progress(state)
    assert len(snapshot["steps"]) == len(calls) + 1
    assert all(step["status"] == "blocked" for step in snapshot["steps"][1:])
    assert "SECRET_TEST" not in json.dumps(snapshot)
    assert "/tmp/" not in json.dumps(snapshot)


def test_read_live_progress_handles_corrupt_json_and_path_traversal(tmp_path):
    assert read_live_progress(tmp_path, "../escape")["phase"] == "planning"
    run_dir = tmp_path / "agent-runs" / "web-corrupt"
    run_dir.mkdir(parents=True)
    (run_dir / "state.json").write_text("{truncated json", encoding="utf-8")
    snap = read_live_progress(tmp_path, "web-corrupt")
    assert snap["phase"] == "planning"
    assert snap["steps"][0]["id"] == "plan"


def test_history_store_migrates_legacy_db_and_hides_run_id(tmp_path):
    db_path = tmp_path / "qa_history.sqlite3"
    with sqlite3.connect(db_path) as conn:
        conn.executescript(
            """
            CREATE TABLE sessions (id TEXT PRIMARY KEY, created_at TEXT NOT NULL);
            CREATE TABLE questions (
                id TEXT PRIMARY KEY,
                owner_id TEXT NOT NULL REFERENCES sessions(id),
                request_key TEXT NOT NULL,
                question TEXT NOT NULL,
                status TEXT NOT NULL CHECK(status IN ('processing','answered','refused','failed','interrupted')),
                created_at TEXT NOT NULL, completed_at TEXT,
                latency_ms INTEGER, reason_code TEXT, error_status INTEGER,
                result_json TEXT, configuration_json TEXT NOT NULL,
                UNIQUE(owner_id, request_key)
            );
            """
        )
    store = HistoryStore(db_path)
    store.initialize()
    owner, _ = store.session(None)
    created = store.create(owner, "req-1", "测试打浆问题", {}, run_id="web-abc123")
    assert "run_id" not in created
    fetched = store.get(owner, created["id"])
    assert fetched is not None and "run_id" not in fetched
    assert store.get_run_id(created["id"]) == "web-abc123"


def test_detail_and_sse_stream_emit_live_progress_then_complete(tmp_path, monkeypatch):
    (tmp_path / "papers").mkdir()
    (tmp_path / "papers/paper.pdf").write_bytes(b"%PDF-1.4\nfixture")
    with sqlite3.connect(tmp_path / "metadata.sqlite3") as conn:
        conn.execute(
            "CREATE TABLE documents (id TEXT, filename TEXT, file_path TEXT, status TEXT, page_count INTEGER, chunk_count INTEGER)"
        )
        conn.execute("INSERT INTO documents VALUES ('doc1','paper.pdf','papers/paper.pdf','completed',14,44)")
    config = literature.LiteratureSettings(
        _env_file=None, enabled=True, data_dir=tmp_path, engine="agent", timeout_seconds=90
    )

    started = Event()
    stream_started = Event()

    def fake_run_answer(_config, _question):
        run_id = agent_answer._CURRENT_RUN_ID.get()
        assert run_id and run_id.startswith("web-")
        state_dir = tmp_path / "agent-runs" / run_id
        state_dir.mkdir(parents=True, exist_ok=True)
        state_file = state_dir / "state.json"
        state_file.write_text(
            json.dumps(
                {
                    "status": "running",
                    "question_intent": {"tasks": [{"id": "sql_1", "kind": "sql", "goal": "查询打浆度"}]},
                    "tool_calls": [
                        {
                            "status": "running",
                            "request": {"tool": "describe_experiment_data", "views": ["fiber.v_beating_analysis"]},
                        }
                    ],
                    "model_calls": [{"stage": "decide"}],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        started.set()
        assert stream_started.wait(5)
        sleep(0.45)
        state_file.write_text(
            json.dumps(
                {
                    "status": "running",
                    "question_intent": {"tasks": [{"id": "sql_1", "kind": "sql", "goal": "查询打浆度"}]},
                    "tool_calls": [
                        {
                            "status": "completed",
                            "request": {"tool": "describe_experiment_data", "views": ["fiber.v_beating_analysis"]},
                            "result": {"status": "completed", "result": {}},
                        },
                        {
                            "status": "completed",
                            "request": {"tool": "query_experiment_data", "sql": "SELECT * FROM fiber.v_beating_analysis"},
                            "model_delivery": {"status": "delivered"},
                            "result": {
                                "status": "completed",
                                "result": {
                                    "views": ["fiber.v_beating_analysis"],
                                    "columns": ["beating_degree"],
                                    "rows": [[45.2]],
                                    "row_count": 1,
                                    "citation_records": [{"ref": "[1]", "citable": True}],
                                },
                            },
                        },
                    ],
                    "model_calls": [{"stage": "decide"}, {"stage": "finalize"}],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        sleep(0.55)
        return {
            "status": "answered",
            "answer": "打浆度为 45.2 °SR [1]。",
            "citations": [
                {
                    "ref": "[1]",
                    "kind": "experiment_query",
                    "document_id": "",
                    "filename": "实验数据库查询 · fiber.v_beating_analysis",
                    "page_start": 0,
                    "page_end": 0,
                    "chunk_id": "",
                    "excerpt": "{}",
                }
            ],
            "latency_ms": 120,
        }

    monkeypatch.setattr(literature, "run_answer", fake_run_answer)
    client = _client_for(config)

    assert client.get("/api/v1/literature/history/nonexistent/stream").status_code == 404

    resp = client.post("/api/v1/literature/ask", json={"question": "查询本地实验打浆度"})
    assert resp.status_code == 202
    record_id = resp.json()["id"]
    assert started.wait(5)

    # Polling snapshot while processing includes sanitized progress
    processing_detail = client.get(f"/api/v1/literature/history/{record_id}").json()
    assert processing_detail["status"] == "processing"
    assert processing_detail["progress"]["phase"] == "investigating"
    assert processing_detail["progress"]["steps"][1]["label"] == "查看实验数据视图结构"

    # Trigger worker progression and collect full SSE event stream
    stream_started.set()
    stream_resp = client.get(f"/api/v1/literature/history/{record_id}/stream")
    assert stream_resp.status_code == 200
    assert "content-length" not in stream_resp.headers
    assert stream_resp.headers["content-type"].startswith("text/event-stream")
    received = _parse_sse(stream_resp.text)

    event_names = [name for name, _ in received]
    assert event_names[0] == "progress"
    assert event_names[-1] == "complete"
    assert any(name == "progress" and data.get("evidence_count") == 1 for name, data in received)
    assert any(name == "progress" and data.get("phase") == "finalizing" for name, data in received)
    complete_payload = received[-1][1]
    assert complete_payload["status"] == "answered"
    assert "progress" not in complete_payload
    assert complete_payload["result"]["answer"] == "打浆度为 45.2 °SR [1]。"

    # Completed record detail omits live progress; streaming a completed record emits complete immediately
    final_detail = client.get(f"/api/v1/literature/history/{record_id}").json()
    assert "progress" not in final_detail
    instant = client.get(f"/api/v1/literature/history/{record_id}/stream")
    assert instant.status_code == 200
    instant_events = _parse_sse(instant.text)
    assert len(instant_events) == 1
    assert instant_events[0][0] == "complete"
    assert instant_events[0][1]["id"] == record_id


def test_sse_over_real_http_delivers_first_frame_before_worker_finishes(tmp_path, monkeypatch):
    # TestClient buffers events and doesn't enforce the HTTP Content-Length header.
    release = Event()

    def answer(config, question):
        assert release.wait(10)
        return dict(status="answered", answer="测试完成", citations=[])

    monkeypatch.setattr(literature, "run_answer", answer)
    app = FastAPI()
    app.include_router(literature.router(literature.LiteratureSettings(
        _env_file=None, enabled=True, data_dir=tmp_path, engine="agent", agent_architecture="single",
    )))
    server = uvicorn.Server(uvicorn.Config(app, log_level="error", http="h11"))
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{sock.getsockname()[1]}/api/v1/literature/"
        thread = Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            deadline = monotonic() + 5
            while not server.started and thread.is_alive() and monotonic() < deadline:
                sleep(.01)
            assert server.started
            with httpx.Client(base_url=url, timeout=5, trust_env=False) as client:
                accepted = client.post("ask", json={"question": "实时进度测试"})
                assert accepted.status_code == 202
                path = f"history/{accepted.json()['id']}/stream"
                client.cookies.clear()
                with client.stream("GET", path) as stream:
                    assert stream.status_code == 200 and "content-length" not in stream.headers
                    assert "fiber_qa_session" in stream.cookies
                    lines = stream.iter_lines()
                    assert next(lines) == "event: progress"
                    assert json.loads(next(lines).removeprefix("data: "))["phase"] == "planning"
                    release.set()
                    assert "event: complete" in list(lines)
                events = _parse_sse(client.get(path).text)
                assert len(events) == 1 and events[0][0] == "complete"
                assert events[0][1]["result"]["answer"] == "测试完成"
        finally:
            release.set()
            server.should_exit = True
            thread.join(timeout=5)
            assert not thread.is_alive()
