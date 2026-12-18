import io
import json
import sqlite3
import subprocess
import sys
from threading import Event
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import agent_runner as cli
from app import agent_answer, literature
from app.qa_history import HistoryStore, sanitize_prior_answer
from app.qa_progress import project_progress
from literature_rag.adapters.providers.agent_chat import ChatAgentAdapter, Decision, ToolCall
from literature_rag.application.agent_loop import AgentBudget, AgentLoop
from literature_rag.application.agent_setup import RUNTIME_CLOCK_MARKER, start_session
from literature_rag.application.question_intent import PLAN_TOOL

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


def _wait_done(client, record_id):
    import time

    for _ in range(150):
        resp = client.get(f"/api/v1/literature/history/{record_id}")
        assert resp.status_code == 200
        body = resp.json()
        if body["status"] != "processing":
            return body
        time.sleep(0.02)
    pytest.fail("worker did not finish")


def test_sanitize_prior_answer_removes_ascii_and_fullwidth_citation_brackets():
    text = "针叶木浆在 4000 转下结晶度升高 [1][2] ，而阔叶木浆数据见表 1［3］。"
    cleaned = sanitize_prior_answer(text)
    assert "[1]" not in cleaned
    assert "[2]" not in cleaned
    assert "［3］" not in cleaned
    assert "针叶木浆在 4000 转下结晶度升高，而阔叶木浆数据见表 1。" == cleaned


def test_history_store_migrates_legacy_db_with_conversation_columns(tmp_path):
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
            INSERT INTO sessions VALUES ('s1', '2026-01-01T00:00:00+00:00');
            INSERT INTO questions (id,owner_id,request_key,question,status,created_at,configuration_json,result_json)
            VALUES ('legacy1','s1','k1','旧记录问题','answered','2026-01-01T00:00:01+00:00','{}','{"status":"answered","answer":"旧回答 [1]","citations":[]}');
            """
        )
    store = HistoryStore(db_path)
    assert 'legacy1' in next(store.export())
    store.initialize()
    legacy = store.get("s1", "legacy1")
    assert legacy is not None
    assert legacy["conversation_id"] == "legacy1"
    assert legacy["turn_index"] == 1
    assert legacy["parent_id"] is None

    follow_up = store.create("s1", "k2", "继续追问", {}, conversation_id="legacy1")
    assert follow_up["conversation_id"] == "legacy1"
    assert follow_up["turn_index"] == 2
    assert follow_up["parent_id"] == "legacy1"
    turns = store.conversation_turns("legacy1")
    assert [t["id"] for t in turns] == ["legacy1", follow_up["id"]]
    listing = store.list("s1", 1, 10, "")
    assert all(row["turn_count"] == 2 for row in listing["data"])


def test_store_rejects_changing_submission_between_root_and_followup(tmp_path):
    store = HistoryStore(tmp_path / "qa_history.sqlite3")
    store.initialize()
    owner, _ = store.session(None)
    root = store.create(owner, "root", "相同问题", {})
    followup = store.create(owner, "followup", "相同问题", {}, conversation_id=root["id"])
    assert store.create(owner, "root", "相同问题", {})["id"] == root["id"]
    assert store.create(owner, "followup", "相同问题", {}, conversation_id=root["id"])["id"] == followup["id"]
    with pytest.raises(ValueError, match="request_key_conflict"):
        store.create(owner, "root", "相同问题", {}, conversation_id=root["id"])
    with pytest.raises(ValueError, match="request_key_conflict"):
        store.create(owner, "followup", "相同问题", {})
    assert store.list_conversations(owner, 1, 6, "")["data"][0]["turn_count"] == 2


def test_recent_completed_turns_skips_failed_caps_count_and_char_budget(tmp_path):
    store = HistoryStore(tmp_path / "qa_history.sqlite3")
    store.initialize()
    owner, _ = store.session(None)

    first = store.create(owner, "r1", "第1问", {})
    store.complete(first["id"], {"status": "answered", "answer": "第1答 [1][2]。", "citations": []}, 10)
    conv_id = first["conversation_id"]

    failed = store.create(owner, "r2", "第2问失败", {}, conversation_id=conv_id)
    store.fail(failed["id"], "timeout", 504, 10)

    for idx in range(3, 8):
        rec = store.create(owner, f"r{idx}", f"第{idx}问", {}, conversation_id=conv_id)
        status = "refused" if idx == 4 else "answered"
        store.complete(rec["id"], {"status": status, "answer": f"第{idx}答 [{idx}] " + ("甲" * 100), "citations": []}, 10)

    current = store.create(owner, "r8", "第8问当前", {}, conversation_id=conv_id)

    recent = store.recent_completed_turns(conv_id, before_record_id=current["id"], max_turns=4, max_chars=6000)
    assert [t["turn_index"] for t in recent] == [4, 5, 6, 7]
    assert all("[" not in t["answer"] for t in recent)
    assert all(t["turn_index"] != 2 for t in recent)

    tight = store.recent_completed_turns(conv_id, before_record_id=current["id"], max_turns=4, max_chars=260)
    assert len(tight) >= 1
    assert tight[-1]["turn_index"] == 7
    assert sum(len(t["question"]) + len(t["answer"]) for t in tight) <= 260


def test_multi_turn_api_chaining_context_passing_and_conversation_endpoint(tmp_path, monkeypatch):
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

    seen_histories = []

    def fake_run_answer(_config, question):
        hist = agent_answer._CONVERSATION_HISTORY.get()
        seen_histories.append((question, hist))
        if "触发失败" in question:
            raise literature.HTTPException(503, "boom")
        return {
            "status": "answered",
            "answer": f"回答：{question} [1]。",
            "citations": [
                {
                    "ref": "[1]",
                    "kind": "source_text",
                    "document_id": "doc1",
                    "filename": "paper.pdf",
                    "page_start": 1,
                    "page_end": 1,
                    "chunk_id": "c1",
                    "excerpt": "evidence",
                }
            ],
            "latency_ms": 50,
        }

    monkeypatch.setattr(literature, "run_answer", fake_run_answer)
    client = _client_for(config)

    # Unknown conversation_id rejected with 404 before worker slot acquisition
    assert client.post("/api/v1/literature/ask", json={"question": "追问内容", "conversation_id": "missing"}).status_code == 404
    assert client.get("/api/v1/literature/conversations/missing").status_code == 404

    # Turn 1
    root_request = {"question": "查询高打浆样本抗张指数", "request_id": str(uuid4())}
    r1 = client.post("/api/v1/literature/ask", json=root_request)
    assert r1.status_code == 202
    t1 = _wait_done(client, r1.json()["id"])
    conv_id = t1["conversation_id"]
    assert conv_id == t1["id"]
    assert t1["turn_index"] == 1
    assert seen_histories[0] == ("查询高打浆样本抗张指数", None)
    assert client.post("/api/v1/literature/ask", json=root_request).json()["id"] == conv_id
    assert client.post("/api/v1/literature/ask", json=dict(root_request, conversation_id=conv_id)).status_code == 409

    # Turn 2 (fails)
    r2 = client.post("/api/v1/literature/ask", json={"question": "触发失败的追问", "conversation_id": conv_id})
    assert r2.status_code == 202
    t2 = _wait_done(client, r2.json()["id"])
    assert t2["status"] == "failed"
    assert t2["turn_index"] == 2
    assert t2["parent_id"] == t1["id"]

    # Turn 3 (succeeds; should see ONLY Turn 1 in history, skipping failed Turn 2, with [1] stripped)
    req3 = str(uuid4())
    r3 = client.post(
        "/api/v1/literature/ask",
        json={"question": "≥12000 转，查抗张指数", "conversation_id": conv_id, "request_id": req3},
    )
    assert r3.status_code == 202
    t3 = _wait_done(client, r3.json()["id"])
    assert t3["status"] == "answered"
    assert t3["turn_index"] == 3
    assert t3["parent_id"] == t2["id"]
    assert len(seen_histories[2][1]) == 1
    assert seen_histories[2][1][0]["question"] == "查询高打浆样本抗张指数"
    assert "[1]" not in seen_histories[2][1][0]["answer"]

    # Idempotent replay matches; mismatched conversation_id returns 409
    replay = client.post(
        "/api/v1/literature/ask",
        json={"question": "≥12000 转，查抗张指数", "conversation_id": conv_id, "request_id": req3},
    )
    assert replay.status_code == 200 and replay.json()["id"] == t3["id"]
    conflict = client.post(
        "/api/v1/literature/ask",
        json={"question": "≥12000 转，查抗张指数", "conversation_id": "other-conv", "request_id": req3},
    )
    assert conflict.status_code == 409
    assert client.post("/api/v1/literature/ask", json={"question": t3["question"], "request_id": req3}).status_code == 409
    assert len(seen_histories) == 3

    # GET /conversations/{conversation_id} returns all 3 turns ordered by turn_index
    thread = client.get(f"/api/v1/literature/conversations/{conv_id}").json()
    assert thread["conversation_id"] == conv_id
    assert [t["id"] for t in thread["turns"]] == [t1["id"], t2["id"], t3["id"]]
    assert [t["turn_index"] for t in thread["turns"]] == [1, 2, 3]

    # Grouped history collapses multi-turn conversation into one row titled by Turn 1, searchable across any turn
    r_other = client.post("/api/v1/literature/ask", json={"question": "独立话题纤维长度"})
    _wait_done(client, r_other.json()["id"])
    grouped = client.get("/api/v1/literature/history", params={"grouped": "true"}).json()
    assert grouped["pagination"]["total"] == 2
    by_conv = {row["conversation_id"]: row for row in grouped["data"]}
    assert by_conv[conv_id]["question"] == "查询高打浆样本抗张指数"
    assert by_conv[conv_id]["latest_question"] == "≥12000 转，查抗张指数"
    assert by_conv[conv_id]["turn_count"] == 3
    assert by_conv[conv_id]["status"] == "answered"
    # Searching a term that only appears in Turn 3 still matches that conversation
    matched = client.get("/api/v1/literature/history", params={"grouped": "true", "q": "12000"}).json()
    assert matched["pagination"]["total"] == 1
    assert matched["data"][0]["conversation_id"] == conv_id
    assert matched["data"][0]["question"] == "查询高打浆样本抗张指数"


def test_agent_answer_and_runner_forward_conversation_history_via_stdin(monkeypatch, tmp_path):
    captured = {}

    class FakeProc:
        pid = 0
        returncode = 0

        def __init__(self, args, **kwargs):
            captured["args"] = args

        def poll(self):
            return 0

        def communicate(self, input=None, timeout=None):
            captured["stdin"] = input
            run_id = captured["args"][captured["args"].index("--run-id") + 1]
            folder = tmp_path / ".rag-data/agent-runs" / run_id
            folder.mkdir(parents=True, exist_ok=True)
            (folder / "state.json").write_text(
                json.dumps({"status": "completed", "answer": "追问完成", "review_status": "disabled"}),
                encoding="utf-8",
            )
            return "{}", ""

    monkeypatch.setattr(agent_answer, "ROOT", tmp_path)
    monkeypatch.setattr(subprocess, "Popen", FakeProc)
    config = literature.LiteratureSettings(_env_file=None, data_dir=tmp_path, timeout_seconds=90)
    history = [{"turn_index": 1, "question": "前文问题", "answer": "前文回答"}]
    with agent_answer.bind_conversation_history(history):
        res = agent_answer.run_agent_answer(config, "追问问题", run_id="multi-turn-test")
    assert res["status"] == "answered"
    assert json.loads(captured["stdin"]) == {"question": "追问问题", "history": history}

    # Verify agent_runner parent forwards history to --child via stdin
    child_captured = {}

    class FakeChild:
        pid = 0
        returncode = 0

        def __init__(self, args, **kwargs):
            child_captured["args"] = args

        def poll(self):
            return 0

        def communicate(self, input=None, timeout=None):
            child_captured["child_stdin"] = input
            return b'{"status":"completed"}', b""

    monkeypatch.setattr(cli, "ROOT", tmp_path)
    monkeypatch.setattr(subprocess, "Popen", FakeChild)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"question": "追问问题", "history": history})))
    monkeypatch.setattr(
        sys, "argv", ["agent_runner.py", "--question-stdin", "--library", str(tmp_path), "--run-id", "runner_hist_test"]
    )
    cli.main()
    assert json.loads(child_captured["child_stdin"].decode("utf-8")) == {"question": "追问问题", "history": history}


def test_multi_turn_preserves_turn1_kv_prefix_and_handles_followup_routing():
    paper_dir = [
        {
            "document_id": "doc_li",
            "filename": "Li-2020.pdf",
            "title": "Probing Effect of PFI Refining",
            "authors": ["Kunpeng Li", "Lihong Zhao", "Beihai He"],
            "year": 2020,
            "label": "Li、Zhao与He（2020）",
            "identity_status": "verified_pdf_metadata",
        }
    ]

    class StubAdapter:
        supports_image_input = True

        def __init__(self, decisions):
            self.decisions = list(decisions)
            self.seen_contexts = []

        @staticmethod
        def initial_context(messages, schemas):
            return ChatAgentAdapter.initial_context(messages, schemas)

        @staticmethod
        def tool_messages(call, result):
            return ChatAgentAdapter.tool_messages(call, result)

        def decide_initial(self, messages, schemas, timeout, max_tokens, **kwargs):
            self.seen_contexts.append(messages)
            return self.decisions.pop(0)

        def decide(self, messages, schemas, timeout, max_tokens):
            self.seen_contexts.append(messages)
            return self.decisions.pop(0)

    budget = AgentBudget(max_model_calls=6, max_tool_calls=6, total_seconds=60, reserve_seconds=10)

    # 1. Verify system prompt static prefix (before Runtime clock) is byte-identical between single-turn and multi-turn
    loop_single = AgentLoop(
        StubAdapter([]), lambda *a, **k: {}, lambda *a: None, budget,
        paper_directory=paper_dir, unified_research=True, first_turn_intent=True, evidence_supplement_enabled=False,
    )
    s_single = start_session(loop_single, "你好", "r-single")
    s_multi = start_session(
        loop_single,
        "请改写成英文",
        "r-multi",
        conversation_history=[
            {"turn_index": 1, "question": "Li、Zhao与He（2020）研究了什么？", "answer": "该论文研究了 PFI 打浆 [1]。"}
        ],
    )
    prefix_single = s_single.messages[0]["content"].partition(RUNTIME_CLOCK_MARKER)[0]
    prefix_multi = s_multi.messages[0]["content"].partition(RUNTIME_CLOCK_MARKER)[0]
    assert prefix_single == prefix_multi
    assert len(s_single.messages) == 2
    assert len(s_multi.messages) == 4
    assert s_multi.messages[1]["role"] == "user"
    assert s_multi.messages[2]["role"] == "assistant"
    assert "[1]" not in s_multi.messages[2]["content"]
    assert s_multi.messages[3] == {"role": "user", "content": "请改写成英文"}

    # 2. Pure editing follow-up in Turn 2 should NOT be blocked by paper name from Turn 1
    direct_adapter = StubAdapter([
        Decision(
            text="The paper investigates PFI refining effects on cellulose structure.",
            calls=[],
            message={"role": "assistant", "content": '{"type":"answer","answer":"The paper investigates PFI refining effects on cellulose structure."}'},
            usage=None,
            finish_reason="stop",
        )
    ])
    direct_loop = AgentLoop(
        direct_adapter, lambda *a, **k: pytest.fail("no tools expected"), lambda *a: None, budget,
        paper_directory=paper_dir, unified_research=True, first_turn_intent=True, evidence_supplement_enabled=False,
    )
    direct_state = direct_loop.run(
        "请改写成一句英文总结",
        "r-edit",
        conversation_history=[
            {"turn_index": 1, "question": "Li、Zhao与He（2020）研究了什么？", "answer": "该论文研究了 PFI 打浆对纤维素聚集结构的影响。"}
        ],
    )
    assert direct_state["status"] == "completed"
    assert "PFI refining" in direct_state["answer"]
    assert direct_state["conversation_history_turns"] == 1

    # 3. Clarification reply in Turn 2 ("≥12000 转，查抗张指数") registers SQL workflow cleanly and cites fresh [1]
    plan_args = {
        "type": "workflow",
        "tasks": [
            {
                "id": "sql_1",
                "kind": "sql",
                "source_quote": "≥12000 转，查抗张指数",
                "goal": "查询本地实验数据库中累计打浆转数 ≥12000 转的样本的抗张指数",
                "depends_on": [],
            }
        ],
    }
    clarify_adapter = StubAdapter([
        Decision(
            text="",
            calls=[
                ToolCall("initial-plan", PLAN_TOOL, plan_args, native=False),
                ToolCall(
                    "initial-action-1",
                    "describe_experiment_data",
                    {"task_id": "sql_1", "views": ["fiber.v_beating_analysis"], "reason": "核对打浆转数与抗张指数字段"},
                    native=False,
                ),
            ],
            message={"role": "assistant", "content": "{}"},
            usage=None,
            finish_reason="stop",
        ),
        Decision(
            text="",
            calls=[
                ToolCall(
                    "call-2",
                    "query_experiment_data",
                    {
                        "task_id": "sql_1",
                        "sql": "SELECT canonical_code, tensile_index FROM fiber.v_beating_analysis WHERE revolutions >= 12000",
                        "reason": "查询累计打浆转数 >=12000 转的抗张指数",
                    },
                    native=True,
                )
            ],
            message={
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "call-2",
                        "type": "function",
                        "function": {
                            "name": "query_experiment_data",
                            "arguments": json.dumps({
                                "task_id": "sql_1",
                                "sql": "SELECT canonical_code, tensile_index FROM fiber.v_beating_analysis WHERE revolutions >= 12000",
                                "reason": "查询累计打浆转数 >=12000 转的抗张指数",
                            }),
                        },
                    }
                ],
            },
            usage=None,
            finish_reason="tool_calls",
        ),
        Decision(
            text=json.dumps(
                {
                    "answer": "在本地实验数据库 `fiber.v_beating_analysis` 中，累计打浆转数 ≥12000 转样本的抗张指数为 72.5 N·m/g [1]。",
                    "coverage": [{"id": "need_1", "status": "supported", "refs": ["[1]"], "note": "已查得抗张指数"}],
                },
                ensure_ascii=False,
            ),
            calls=[],
            message={"role": "assistant", "content": "{}"},
            usage=None,
            finish_reason="stop",
        ),
    ])

    def fake_executor(request, run_id, timeout):
        tool = request["tool"]
        if tool == "describe_experiment_data":
            return {
                "call_id": "c1",
                "status": "completed",
                "result": {
                    "views": [{"name": "fiber.v_beating_analysis", "columns": ["canonical_code", "revolutions", "tensile_index"]}],
                    "citation_records": [],
                },
            }
        if tool == "query_experiment_data":
            return {
                "call_id": "c2",
                "status": "completed",
                "result": {
                    "ref": "[1]",
                    "view": "fiber.v_beating_analysis",
                    "views": ["fiber.v_beating_analysis"],
                    "columns": ["canonical_code", "tensile_index"],
                    "rows": [["SW_R14000", 72.5]],
                    "row_count": 1,
                    "citation_records": [{"ref": "[1]", "kind": "experiment_query", "citable": True}],
                },
            }
        raise AssertionError(f"unexpected tool {tool}")

    running_counts = []

    def capture_progress(state):
        if state["status"] == "running":
            running_counts.append(project_progress(state)["evidence_count"])

    clarify_loop = AgentLoop(
        clarify_adapter, fake_executor, capture_progress, budget,
        paper_directory=paper_dir, unified_research=True, first_turn_intent=True, evidence_supplement_enabled=False,
    )
    clarify_state = clarify_loop.run(
        "≥12000 转，查抗张指数",
        "r-clarify",
        conversation_history=[
            {
                "turn_index": 1,
                "question": "本地实验数据库中高打浆样本的强度指标是多少？",
                "answer": "请先确认：“高打浆”具体指累计打浆转数达到多少转以上？以及强度指标希望查询抗张指数还是耐破指数？",
            }
        ],
    )
    assert clarify_state["status"] == "completed"
    assert "72.5" in clarify_state["answer"]
    assert "[1]" in clarify_state["answer"]
    assert clarify_state["citation_validation"]["status"] == "passed"
    assert running_counts[0] == 0 and running_counts[-1] == 1
