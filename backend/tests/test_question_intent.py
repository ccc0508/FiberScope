"""Regression cases for the single-agent workflow and its tool dispatch."""

import json
from datetime import datetime
from types import SimpleNamespace

import pytest

from literature_rag.adapters.providers.agent_chat import ChatAgentAdapter
from literature_rag.application.agent_loop import AgentBudget, AgentLoop
from literature_rag.application.question_intent import PUBLISH_TOOL


VIEW = "fiber.v_blend_analysis"
PAPER = "doc_morais"
SQL = "SELECT beating_revolutions FROM fiber.v_blend_analysis"
TABLE_TEXT = "Table 1. X2 Width (μm)"


def action(name, **arguments):
    return dict(name=name, arguments=arguments)


def directory():
    return action("describe_experiment_data", reason="Check real fields", views=[VIEW])


def table():
    return action("read_table", reason="Read the paper table", document_id=PAPER, table_number="1")


def task(id, kind, quote, *, parent=None, keys=(), clarification=None):
    result = dict(id=id, kind=kind, source_quote=quote, goal=quote)
    if parent is not None:
        result["depends_on"] = [dict(task_id=parent, outputs=list(keys))]
    if clarification is not None:
        result["clarification"] = clarification
    return result


def propose(task_id, lookup):
    return dict(task_id=task_id, **lookup)


def decision(*tasks, actions=()):
    return dict(type="workflow", tasks=list(tasks), actions=list(actions))


def finish(text, coverage=()):
    return dict(answer=text, coverage=list(coverage))


class NativeCall:
    def __init__(self, index, item):
        self.id = f"native-{index}"
        raw_arguments = item["raw_arguments"] if "raw_arguments" in item else json.dumps(item["arguments"], ensure_ascii=False)
        self.function = SimpleNamespace(name=item["name"], arguments=raw_arguments)

    def model_dump(self, **_):
        return dict(id=self.id, type="function", function=vars(self.function))


def run(question, *responses, executor=None, budget=None, first_round_only=False,
        paper_directory=None, parallel_search_executor=None, pause_controller=None, clock=None,
        run_id="workflow-test", conversation_history=None):
    pending = iter(responses)
    prompts = []
    executed = []

    def create(**kwargs):
        prompts.append(dict(kwargs, messages=list(kwargs["messages"])))
        value = next(pending)
        if isinstance(value, tuple):
            content, calls = value
            native = [NativeCall(f"{len(prompts)}-{i}", item) for i, item in enumerate(calls)]
        elif isinstance(value, list):
            content = None
            native = [NativeCall(f"{len(prompts)}-{i}", item) for i, item in enumerate(value)]
        else:
            native = None
            content = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        message = SimpleNamespace(content=content, tool_calls=native)
        return SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason="tool_calls" if native else "stop")],
                               usage=None)

    def execute(request, *_):
        executed.append(request)
        if executor:
            return executor(request)
        if request["tool"] == "describe_experiment_data":
            result = dict(views=[dict(name=VIEW)])
        elif request["tool"] == "query_experiment_data":
            result = dict(ref="[1]", columns=["beating_revolutions"], rows=[[8000]])
        elif request["tool"] == "read_table":
            result = dict(table=dict(ref="[1]", text=TABLE_TEXT))
        elif request["tool"] == "search_literature":
            result = dict(evidence=[dict(ref="[2]", text="8000 revolutions measured in the paper.")])
        elif request["tool"] == "view_image":
            result = dict(ref="[1]", asset=dict(id="fig_3", document_id=PAPER, label="Figure 3", page=4))
        else:
            pytest.fail(f"unexpected tool: {request['tool']}")
        return dict(status="completed", result=result)

    adapter = ChatAgentAdapter(SimpleNamespace(
        llm_provider="deepseek", llm_model="deepseek-flash", llm_thinking_enabled=False, llm_reasoning_effort=None,
    ), client=SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create))))
    directory_entries = [dict(document_id=PAPER, title="Morais")] if paper_directory is None else paper_directory
    parallel = parallel_search_executor or (lambda *_: pytest.fail("unexpected parallel executor"))
    loop = AgentLoop(adapter, execute, lambda _: None, budget=budget, unified_research=True, first_turn_intent=True,
                     evidence_supplement_enabled=False, paper_directory=directory_entries,
                     parallel_search_executor=parallel, pause_controller=pause_controller,
                     **({'clock': clock} if clock else {}))
    state = loop.run(question, run_id, first_round_only=first_round_only, conversation_history=conversation_history)
    return state, prompts, executed


def test_clock_is_direct_and_first_response_uses_json_mode():
    state, prompts, executed = run("今天星期几？", dict(type="answer", answer="星期六"))
    clock = state["runtime_clock"]
    assert datetime.fromisoformat(clock["iso"]).isoweekday() == clock["iso_weekday"]
    assert clock["timezone"] == "Asia/Shanghai"
    assert clock["iso"] in prompts[0]["messages"][0]["content"]
    assert prompts[0]["response_format"] == {"type": "json_object"}
    assert "tools" not in prompts[0] and not executed and len(prompts) == 1
    assert state["answer"] == "星期六"


def test_first_round_stops_after_validating_plan_and_preserves_raw_actions():
    quote = "查论文宽度"
    raw = json.dumps(decision(task("paper", "literature", quote), actions=[propose("paper", table())]), ensure_ascii=False)
    state, prompts, executed = run(quote, raw, first_round_only=True)
    assert len(prompts) == 1 and not executed and not state["tool_calls"]
    assert state["status"] == "completed" and state["question_intent"]["status"] == "locked"
    assert state["model_calls"][0]["raw_message"] == raw
    assert state["model_calls"][0]["duration_ms"] >= 0


@pytest.mark.parametrize("response", ["{broken", decision(task("paper", "literature", "查论文宽度", parent="paper", keys=["metric"]))])
def test_first_round_keeps_invalid_output_without_retrying(response):
    state, prompts, executed = run("查论文宽度", response, first_round_only=True)
    assert len(prompts) == 1 and not executed
    assert state["stop_reason"] == "initial_decision_format_failed"
    assert "first_decision_recovery" not in state and state["model_calls"][0]["raw_message"]


def test_public_lookup_is_rejected_during_first_decision():
    question = "首尔今天下午会下雨吗？"
    state, prompts, executed = run(
        question, decision(task("weather", "web", question)), dict(type="answer", answer="目前无法核实实时天气。"),
    )
    assert len(prompts) == 2 and not executed
    assert state["first_decision_recovery"]["status"] == "repaired"
    assert state["answer"] == "目前无法核实实时天气。"
    assert "public_web_searches" not in state


def test_sql_result_unlocks_literature_only_on_next_model_decision():
    sql, literature = "查本地最高样本打浆转数", "按实际转数查论文"
    state, prompts, executed = run(
        f"{sql}；{literature}",
        decision(task("sample", "sql", sql),
                 task("paper", "literature", literature, parent="sample", keys=["beating_revolutions"]),
                 actions=[propose("sample", directory())]),
        [action("query_experiment_data", task_id="sample", reason="Read actual result", sql=SQL),
         action("search_literature", task_id="paper", reason="Too early", query="generic")],
        [action("search_literature", task_id="paper", reason="Use actual value", query="8000 revolutions PFI")],
        finish("库内样本为 8000 转 [1]。论文讨论该档位 [2]。"),
    )
    assert state["status"] == "completed", state
    assert [req["tool"] for req in executed] == [
        "describe_experiment_data", "query_experiment_data", "search_literature",
    ]
    sql_call, early, paper = state["tool_calls"][1:]
    assert sql_call["status"] == "completed" and early["status"] == "blocked"
    assert sql_call["executor_dispatched"] and paper["executor_dispatched"] and not early["executor_dispatched"]
    assert early["dispatch_context"]["missing_inputs"] == {"sample": ["beating_revolutions"]}
    assert not any(t["function"]["name"] == "search_literature" for t in prompts[1]["tools"])
    assert '"value": 8000' in str(prompts[2]["messages"])
    assert paper["workflow_inputs"] == {"sample": {
        "beating_revolutions": {"ref": "[1]", "value": 8000, "column": "beating_revolutions", "row_index": 0}
    }}


def test_literature_quote_unlocks_sql_and_rejects_invented_and_same_turn_outputs():
    paper, local = "查表里的宽度单位", "根据实际文献口径查本地"
    state, prompts, executed = run(
        f"{paper}；{local}",
        decision(task("paper", "literature", paper),
                 task("local", "sql", local, parent="paper", keys=["width_unit"]),
                 actions=[propose("paper", table()), propose("local", directory())]),
        [action(PUBLISH_TOOL, task_id="paper", output="width_unit", ref="[1]", quote="invented")],
        [action(PUBLISH_TOOL, task_id="paper", output="width_unit", ref="[1]", quote="Width (μm)"),
         action("describe_experiment_data", task_id="local", reason="Too early", views=[VIEW])],
        [action("describe_experiment_data", task_id="local", reason="Match Width (μm)", views=[VIEW])],
        [action("query_experiment_data", task_id="local", reason="Fetch the matched metric", sql=SQL)],
        finish("原表为 μm [1]，已查询本地字段。"),
    )
    assert state["status"] == "completed", state
    assert [req["tool"] for req in executed] == ["read_table", "describe_experiment_data", "query_experiment_data"]
    bad_publish = next(call for call in state["tool_calls"] if call["result"].get("error_code") == "invalid_output_quote")
    assert bad_publish["status"] == "blocked"
    assert "query_experiment_data" not in state["model_calls"][1]["available_tools"]
    assert '"value": "Width (μm)"' in str(prompts[3]["messages"])
    assert [event["status"] for event in state["tool_calls"] if event["request"]["tool"] == "describe_experiment_data"] == [
        "blocked", "blocked", "completed",
    ]
    assert state["tool_calls"][-1]["workflow_inputs"] == {"paper": {"width_unit": {"ref": "[1]", "value": "Width (μm)"}}}


@pytest.mark.parametrize("rows", [[], [[None]]])
def test_empty_or_null_sql_result_never_unlocks_literature(rows):
    sql, paper, date = "查本地打浆转数", "按该转数查论文", "今天星期几"
    def execute(req):
        return dict(status="completed", result=dict(
            views=[],
        ) if req["tool"] == "describe_experiment_data" else dict(
            ref="[1]", columns=["beating_revolutions"], rows=rows,
        ))

    state, _, executed = run(
        f"{date}？{sql}；{paper}",
        decision(task("date", "direct", date), task("sample", "sql", sql),
                 task("paper", "literature", paper, parent="sample", keys=["beating_revolutions"]),
                 actions=[propose("sample", directory())]),
        [action("query_experiment_data", task_id="sample", reason="Fetch value", sql=SQL)],
        finish("今天星期六。未查到可用转数。"),
        finish("今天星期六。未查到可用转数。"),
        executor=execute,
    )
    assert [req["tool"] for req in executed] == ["describe_experiment_data", "query_experiment_data"]
    assert "星期六" in state["answer"] and paper in state["answer"]
    assert state["question_intent"]["tasks"][2]["status"] == "unresolved"


def test_daily_and_research_share_the_normal_final_answer():
    date, paper = "今天星期几", "查本地论文表的宽度单位"
    state, prompts, executed = run(
        f"{date}？{paper}。",
        decision(task("date", "direct", date), task("paper", "literature", paper),
                 actions=[propose("paper", table())]),
        finish("今天星期六。论文中的宽度单位为 μm [1]。"),
    )
    assert len(prompts) == 2 and len(executed) == 1
    assert state["answer"] == "今天星期六。论文中的宽度单位为 μm [1]。"
    assert state["citation_validation"]["status"] == "passed"


def test_first_actions_allow_multiple_lookups_for_one_task():
    quote = "查论文的表1和表2"

    def execute(request):
        number = request["table_number"]
        return dict(status="completed", result=dict(table=dict(ref=f"[{number}]", text=f"Table {number}")))

    state, prompts, executed = run(
        quote,
        decision(task("paper", "literature", quote), actions=[
            propose("paper", table()),
            propose("paper", action("read_table", reason="Read second table", document_id=PAPER, table_number="2")),
        ]),
        finish("两张原表 [1][2]。"), executor=execute,
    )
    assert state["status"] == "completed" and len(prompts) == 2
    assert [req["table_number"] for req in executed] == ["1", "2"]
    assert [call["workflow_task_id"] for call in state["tool_calls"]] == ["paper", "paper"]
    registered = state["model_calls"][0]["calls"][0]["arguments"]
    assert set(registered) == {"type", "tasks"}
    assert "first_action" not in registered["tasks"][0]


def test_invalid_first_actions_do_not_discard_the_plan_or_valid_actions():
    quote = "查论文表1"
    state, prompts, executed = run(
        quote,
        decision(task("paper", "literature", quote), actions=[
            dict(task_id="paper", name="read_table", arguments="not an object"),
            propose("other", table()),
            propose("paper", action("invented_tool")),
            propose("paper", table()),
        ]),
        finish("原表 [1]。"),
    )
    assert state["status"] == "completed" and len(prompts) == 2
    assert "first_decision_recovery" not in state
    assert [req["tool"] for req in executed] == ["read_table"]
    assert [ev["result"].get("error_code") for ev in state["tool_calls"]] == [
        "invalid_workflow_action", "workflow_task_unknown", "tool_not_allowed", None,
    ]
    feedback = str(prompts[1]["messages"])
    assert "Provide one {task_id, name, arguments} action" in feedback
    assert "Unknown or missing task_id" in feedback


def test_threshold_from_literature_does_not_require_user_clarification():
    question = "需要先明确文献库中关于打浆度的阈值"
    state, _, executed = run(
        question,
        decision(task("paper", "literature", question), actions=[propose("paper", table())]),
        finish("已查阅原表 [1]。"),
    )
    assert state["status"] == "completed"
    assert "first_decision_recovery" not in state
    assert [req["tool"] for req in executed] == ["read_table"]


def test_sql_plan_can_follow_a_request_not_to_search_literature():
    sql = "查本地样本打浆转数"
    state, _, executed = run(
        f"{sql}；不要检索文献库。",
        decision(task("sample", "sql", sql), actions=[propose("sample", directory())]),
        [action("query_experiment_data", task_id="sample", reason="Get the requested value", sql=SQL)],
        finish("打浆转数为 8000 转 [1]。"),
    )
    assert state["status"] == "completed"
    assert "first_decision_recovery" not in state
    assert [req["tool"] for req in executed] == ["describe_experiment_data", "query_experiment_data"]


def test_clarification_blocks_only_its_dependents():
    stats, threshold, paper = "统计高转数样本", "高转数门槛先问我", "另外查论文表"
    state, _, executed = run(
        f"{stats}，{threshold}；{paper}",
        decision(task("threshold", "clarify", threshold, clarification="门槛是多少转？"),
                 task("stats", "sql", stats, parent="threshold", keys=["threshold"]),
                 task("paper", "literature", paper),
                 actions=[propose("stats", directory()), propose("paper", table())]),
        finish("表里为 μm [1]。"),
    )
    assert [x["tool"] for x in executed] == ["read_table"]
    assert "门槛是多少转？" in state["answer"] and "μm" in state["answer"]
    assert "query_experiment_data" not in state["model_calls"][-1]["available_tools"]


def test_daily_item_is_answered_when_all_research_waits_for_the_user():
    date, stats, threshold = "今天星期几", "统计高转数样本", "高转数门槛先问我"
    state, _, executed = run(f"{date}？{stats}，{threshold}。",
        decision(task("day", "direct", date),
                 task("threshold", "clarify", threshold, clarification="门槛是多少转？"),
                 task("stats", "sql", stats, parent="threshold", keys=["threshold"])),
        finish("今天星期六。"),
    )
    assert state["status"] == "completed" and not executed
    assert state["answer"].startswith("今天星期六。\n\n请补充")
    assert "门槛是多少转？" in state["answer"]


def test_whitespace_only_quote_difference_restores_exact_source_without_retry():
    original = "针叶木\t28\r\n阔叶木　 24"
    state, prompts, executed = run(
        "请核实：" + original, decision(task("stats", "sql", "针叶木 28 阔叶木 24")),
        first_round_only=True,
    )
    assert len(prompts) == 1 and not executed
    assert state["question_intent"]["tasks"][0]["source_quote"] == original
    assert state["task_contract"]["requirements"][0]["source_quote"] == original


@pytest.mark.parametrize("resend_plan", [False, True])
def test_repair_locks_valid_tasks_and_original_actions(resend_plan):
    stats, note = "针叶木\t28\n阔叶木\t24", "复配组样本量小"
    original = decision(
        task("stats", "sql", "针叶木 28；阔叶木 24"), task("note", "direct", note),
        actions=[propose("stats", directory())],
    )
    repair = {"stats": "针叶木 28 阔叶木 24"}
    if resend_plan:
        repair = decision(
            task("note", "direct", "捏造的内容"), task("stats", "literature", stats),
            actions=[propose("stats", table())],
        )
    state, prompts, executed = run(
        f"核实分组：{stats}。{note}", original, repair,
        [action("query_experiment_data", task_id="stats", reason="Read value", sql=SQL)],
        finish("样本为 8000 转 [1]。"),
    )
    recovery = state["first_decision_recovery"]
    assert recovery["status"] == "repaired"
    assert recovery["source_quote_errors"] == {"stats": "not found"}
    assert prompts[1]["response_format"] == {"type": "json_object"}
    assert "tools" not in prompts[1]
    context = prompts[1]["messages"]
    assert [t["id"] for t in json.loads(context[-1]["content"])["tasks"]] == ["stats"]
    assert "First decision JSON protocol" not in context[0]["content"]
    assert [request["tool"] for request in executed] == ["describe_experiment_data", "query_experiment_data"]
    locked = state["question_intent"]["tasks"]
    assert [(t["kind"], t["source_quote"]) for t in locked] == [("sql", stats), ("direct", note)]
    assert locked[0]["goal"] == original["tasks"][0]["goal"]
    assert state["model_calls"][0]["calls"][0]["arguments"]["tasks"][0]["source_quote"] == original["tasks"][0]["source_quote"]


def test_quote_repair_batches_missing_spans_and_ambiguous_whitespace_matches():
    state, prompts, executed = run(
        "甲组 12\t转，乙组 12 转。日期是什么？",
        decision(task("stats", "sql", "12 转"), task("daily", "direct", "今天几号"),
                 actions=[propose("stats", directory())]),
        {"stats": "甲组 12 转", "daily": "日期是什么"},
        [action("query_experiment_data", task_id="stats", reason="Read value", sql=SQL)],
        finish("暂无实测结果。"),
    )
    assert state["first_decision_recovery"]["source_quote_errors"] == {"stats": "ambiguous", "daily": "not found"}
    assert state["first_decision_recovery"]["status"] == "repaired"
    assert [c["stage"] for c in state["model_calls"]].count("initial_format_repair") == 1
    assert state["question_intent"]["tasks"][0]["source_quote"] == "甲组 12\t转"


@pytest.mark.parametrize("patch", [
    {"other": "查样本"}, {"stats": "查样本", "other": "查样本"}, {"stats": "改写原文"},
    {"stats": "查样本 12"}, '{"stats":"查样本","stats":"查样本"}', {"stats": "查样本；1 2"},
])
def test_quote_repair_rejects_bad_ids_edits_and_number_joins_before_dispatch(patch):
    state, prompts, executed = run(
        "查样本 1 2", decision(task("stats", "sql", "查样本 12"), actions=[propose("stats", directory())]), patch,
    )
    assert len(prompts) == 2 and not executed
    assert state["first_decision_recovery"]["status"] == "failed"
    assert state["stop_reason"] == "initial_decision_format_failed"


def test_cycle_is_repaired_once_before_tools_run():
    sql, paper = "查本地数据库", "查论文"
    state, prompts, executed = run(
        f"{sql}；{paper}",
        decision(task("sql", "sql", sql, parent="paper", keys=["source"]),
                 task("paper", "literature", paper, parent="sql", keys=["input"])),
        decision(task("paper", "literature", paper, parent="sql", keys=["input"]),
                 task("sql", "sql", sql), actions=[propose("sql", directory())]),
        [action("query_experiment_data", task_id="sql", reason="Read value", sql=SQL)],
        finish("结果缺少命名字段。"), finish("结果缺少命名字段。"),
    )
    assert state["first_decision_recovery"]["status"] == "repaired"
    assert "circular dependency" in prompts[1]["messages"][-1]["content"]
    assert [req["tool"] for req in executed] == ["describe_experiment_data", "query_experiment_data"]


def test_research_dependency_on_final_summary_is_returned_for_correction():
    sql, summary = "查试验样本记录", "用一句话总结查询结果"
    state, prompts, executed = run(
        f"{sql}；{summary}",
        decision(task("sample", "sql", sql), task("summary", "direct", summary, parent="sample", keys=["result"]),
                 actions=[propose("sample", directory())]),
        decision(task("sample", "sql", sql), actions=[propose("sample", directory())]),
        [action("query_experiment_data", task_id="sample", reason="Read value", sql=SQL)],
        finish("样本为 8000 转 [1]。"),
    )
    assert state["first_decision_recovery"]["status"] == "repaired"
    assert "cannot consume research results" in prompts[1]["messages"][-1]["content"]
    assert [req["tool"] for req in executed] == ["describe_experiment_data", "query_experiment_data"]


@pytest.mark.parametrize("channel", ["native", "json", "wrapped_json", "legacy_json"])
def test_native_and_explicit_actions_use_same_execution_gate(channel):
    quote = "查试验样本记录"
    query = action("query_experiment_data", task_id="sample", reason="Fetch", sql=SQL)
    proposed = propose("sample", action("query_experiment_data", reason="Fetch", sql=SQL))
    response = [query] if channel == "native" else dict(actions=[query if channel == "legacy_json" else proposed])
    if channel == "wrapped_json":
        response["type"] = "workflow"
    state, _, executed = run(
        quote, decision(task("sample", "sql", quote), actions=[propose("sample", directory())]), response,
        finish("结果在 [1]。示例 JSON 为 " + json.dumps(dict(actions=[query]))),
    )
    assert state["status"] == "completed"
    assert [req["tool"] for req in executed] == ["describe_experiment_data", "query_experiment_data"]


def test_incomplete_action_protocol_is_repaired_without_executing_bare_sql():
    quote = "查试验样本记录"
    state, prompts, executed = run(
        quote, decision(task("sample", "sql", quote), actions=[propose("sample", directory())]),
        dict(sql=SQL, reason="Fetch"),
        [action("query_experiment_data", task_id="sample", reason="Fetch", sql=SQL)], finish("结果 [1]。"),
    )
    assert state["followup_tool_recoveries"][0]["status"] == "repaired"
    assert "Missing tool name" in prompts[2]["messages"][-1]["content"]
    assert len(executed) == 2


def test_failed_independent_tool_preserves_later_valid_result():
    left, right = "查实验视图", "查论文宽度"
    def execute(req):
        if req["tool"] == "describe_experiment_data":
            raise RuntimeError("private infrastructure details")
        return dict(status="completed", result=dict(table=dict(ref="[1]", text=TABLE_TEXT)))

    state, prompts, executed = run(
        f"{left}；{right}",
        decision(task("sql", "sql", left), task("paper", "literature", right),
                 actions=[propose("sql", directory()), propose("paper", table())]),
        finish("论文结果 [1]，实验失败。"), finish("论文结果 [1]，实验失败。"), executor=execute,
    )
    assert [x["tool"] for x in executed] == ["describe_experiment_data", "read_table"]
    assert "tool_execution_failed" in str(prompts[1]["messages"])
    assert "private infrastructure details" not in str(prompts[1]["messages"])
    assert "论文结果" in state["answer"]


def test_failed_citation_validation_is_not_masked_by_clarify_or_pending_sections():
    stats, threshold, paper = "统计高转数样本", "高转数门槛先问我", "另外查论文表"
    state, _, executed = run(
        f"{stats}，{threshold}；{paper}",
        decision(task("threshold", "clarify", threshold, clarification="门槛是多少转？"),
                 task("stats", "sql", stats, parent="threshold", keys=["threshold"]),
                 task("paper", "literature", paper),
                 actions=[propose("paper", table())]),
        finish("宽度单位为 μm [99]。"),
        finish("宽度单位为 μm [99]。"),
    )
    assert [x["tool"] for x in executed] == ["read_table"]
    assert state["status"] == "failed"
    assert state["stop_reason"] == "invalid_citations"
    assert state["answer"] == ""


def test_clarification_with_bracketed_citation_is_rejected_and_repaired():
    stats, threshold = "统计高转数样本", "高转数门槛先问我"
    state, prompts, executed = run(
        f"{stats}，{threshold}",
        decision(task("threshold", "clarify", threshold, clarification="请确认 [99] 的门槛？"),
                 task("stats", "sql", stats, parent="threshold", keys=["threshold"])),
        decision(task("threshold", "clarify", threshold, clarification="请确认高转数门槛是多少转？"),
                 task("stats", "sql", stats, parent="threshold", keys=["threshold"])),
    )
    assert state["status"] == "completed" and not executed
    assert state["first_decision_recovery"]["status"] == "repaired"
    assert "bracketed citation" in prompts[1]["messages"][-1]["content"]
    assert state["answer"] == "请补充\n请确认高转数门槛是多少转？\n\n以下任务仍缺少所需的前置结果，尚未执行：统计高转数样本"


def test_workflow_paper_scope_allows_unmatched_alias_with_known_id_and_blocks_mismatch():
    directory_entries = [
        dict(document_id=PAPER, title="Morais and Curto", authors=["Morais, F."], year=2022, label="Morais (2022)"),
        dict(document_id="doc_uploaded", title="Uploaded Pulp Notes", authors=[], year=None, label=""),
    ]
    quote = "查上传论文里的结果"
    unmatched = dict(task("paper", "literature", quote), paper_quote="Smith (2024)")
    state, _, executed = run(
        quote,
        decision(unmatched, actions=[
            propose("paper", action("search_literature", document_id="doc_uploaded", query="结果", reason="查上传论文")),
        ]),
        finish("已查上传论文 [2]。"),
        paper_directory=directory_entries,
    )
    assert state["status"] == "completed"
    assert [req["document_id"] for req in executed] == ["doc_uploaded"]

    named_quote = "查 Morais (2022) 表 1"
    named = dict(task("paper", "literature", named_quote), paper_quote="Morais (2022)")
    state, _, executed = run(
        named_quote,
        decision(named, actions=[
            propose("paper", action("read_table", document_id="doc_uploaded", table_number="1", reason="错选文档")),
        ]),
        [action("read_table", task_id="paper", document_id=PAPER, table_number="1", reason="改用正确文档")],
        finish("正确表结果 [1]。"),
        paper_directory=directory_entries,
    )
    assert state["status"] == "completed"
    assert state["tool_calls"][0]["result"]["error_code"] == "workflow_paper_scope"
    assert state["tool_calls"][0]["result"]["expected_document_ids"] == [PAPER]
    assert [req["document_id"] for req in executed] == [PAPER]


def test_native_malformed_json_arguments_report_invalid_arguments_not_missing_task_id():
    quote = "查试验样本记录"
    state, prompts, executed = run(
        quote,
        decision(task("sample", "sql", quote), actions=[propose("sample", directory())]),
        [dict(name="query_experiment_data", raw_arguments='{"task_id":"sample","sql":')],
        [action("query_experiment_data", task_id="sample", reason="Retry valid JSON", sql=SQL)],
        finish("结果为 8000 转 [1]。"),
    )
    assert state["status"] == "completed"
    assert [req["tool"] for req in executed] == ["describe_experiment_data", "query_experiment_data"]
    malformed = state["tool_calls"][1]["result"]
    assert malformed["error_code"] == "invalid_arguments"
    assert malformed["invalid_parameters"][0]["field"] == "arguments"
    assert "Invalid JSON" in malformed["invalid_parameters"][0]["problem"]
    assert "Invalid JSON" in str(prompts[2]["messages"])


def test_native_tool_call_with_accompanying_text_executes_without_repair():
    quote = "查试验样本记录"
    state, prompts, executed = run(
        quote,
        decision(task("sample", "sql", quote), actions=[propose("sample", directory())]),
        ("我先查询样本的打浆转数。", [action("query_experiment_data", task_id="sample", reason="Fetch", sql=SQL)]),
        finish("结果为 8000 转 [1]。"),
    )
    assert state["status"] == "completed"
    assert "followup_tool_recoveries" not in state
    assert len(prompts) == 3
    assert [req["tool"] for req in executed] == ["describe_experiment_data", "query_experiment_data"]


@pytest.mark.parametrize("raw_final", [
    '```json\n{"answer": "表里为 μm [1]。", "coverage": []}\n```',
    '{"answer": "第一行\n第二行 μm [1]。", "coverage": []}',
    '正文结论 μm [1]。\n```json\n{"answer": "ignored", "coverage": []}\n```',
])
def test_recoverable_final_research_submissions_do_not_trigger_followup_tool_repair(raw_final):
    quote = "查论文表1"
    state, prompts, executed = run(
        quote,
        decision(task("paper", "literature", quote), actions=[propose("paper", table())]),
        raw_final,
    )
    assert state["status"] == "completed"
    assert "followup_tool_recoveries" not in state
    assert len(prompts) == 2 and [req["tool"] for req in executed] == ["read_table"]
    assert "μm [1]。" in state["answer"]


@pytest.mark.parametrize("raise_mode", ["call", "generator"])
def test_parallel_search_executor_exception_preserves_diagnostics_for_every_call(raise_mode):
    directory_entries = [
        dict(document_id="doc_a", title="Paper A"),
        dict(document_id="doc_b", title="Paper B"),
    ]
    quote = "查论文A和论文B的纤维特征"

    def failing_parallel(executions, *_):
        if raise_mode == "call":
            raise TimeoutError("parallel search timed out")

        def broken_stream():
            raise TimeoutError("stream timed out")
            yield  # pragma: no cover

        return broken_stream()

    state, _, _ = run(
        quote,
        decision(task("paper", "literature", quote), actions=[
            propose("paper", action("search_literature", document_id="doc_a", query="A", reason="查A")),
            propose("paper", action("search_literature", document_id="doc_b", query="B", reason="查B")),
        ]),
        finish("检索超时，暂无法确认。"),
        finish("检索超时，暂无法确认。"),
        paper_directory=directory_entries,
        parallel_search_executor=failing_parallel,
    )
    assert len(state["tool_calls"]) == 2
    for call in state["tool_calls"]:
        assert call["status"] == "failed"
        assert call["result"]["error_code"] == "TimeoutError"
        assert call["result"]["worker_diagnostic"]["kind"] == "executor_exception"


def test_publish_task_output_keeps_parallel_tool_calls_and_supports_view_image():
    paper, local = "查看图3趋势", "按图3趋势查本地记录"
    state, prompts, executed = run(
        f"{paper}；{local}",
        decision(task("paper", "literature", paper),
                 task("local", "sql", local, parent="paper", keys=["trend"]),
                 actions=[propose("paper", action("view_image", document_id=PAPER, asset_id="fig_3", reason="看图3"))]),
        [action(PUBLISH_TOOL, task_id="paper", output="trend", ref="[1]", quote="棉浆在50%后趋于平缓")],
        [action("describe_experiment_data", task_id="local", reason="查字段", views=[VIEW])],
        [action("query_experiment_data", task_id="local", reason="查本地数据", sql=SQL)],
        finish("图 3 趋势已确认 [1]，本地记录已查询 [1]。"),
    )
    assert state["status"] == "completed", state
    assert prompts[1]["parallel_tool_calls"] is True
    assert any(t["function"]["name"] == PUBLISH_TOOL for t in prompts[1]["tools"])
    assert [req["tool"] for req in executed] == ["view_image", "describe_experiment_data", "query_experiment_data"]
    published = state["question_intent"]["tasks"][0]["outputs"]["trend"]
    assert published == {
        "ref": "[1]", "value": "棉浆在50%后趋于平缓",
        "source_kind": "visual_interpretation", "asset_id": "fig_3", "label": "Figure 3",
    }


def test_failed_followup_repair_does_not_leave_dangling_repair_prompt_before_finalize():
    quote = "查试验样本记录"
    state, prompts, _ = run(
        quote,
        decision(task("sample", "sql", quote), actions=[propose("sample", directory())]),
        dict(sql=SQL, reason="Fetch"),
        "still not valid json",
        finish("仅获取目录信息，未完成取数。"),
    )
    assert state["status"] == "completed"
    assert state["stop_reason"] == "followup_tool_format_unresolved"
    assert state["followup_tool_recoveries"][0]["status"] == "repair_failed"
    finalize_messages = prompts[3]["messages"]
    assert not any("Correct this decision once." in str(msg.get("content", "")) for msg in finalize_messages)
    assert finalize_messages[-1]["role"] == "user"
    assert "Evidence collection has ended." in finalize_messages[-1]["content"]


def test_direct_answer_drops_empty_workflow_fields_but_rejects_nonempty_ones():
    state, prompts, executed = run(
        "刚才那个结果为什么变差了？",
        dict(type="answer", answer="缺少前文上下文，请补充指标与对比条件。", tasks=[], actions=[]),
    )
    assert state["status"] == "completed" and not executed and len(prompts) == 1
    assert "first_decision_recovery" not in state
    assert state["answer"] == "缺少前文上下文，请补充指标与对比条件。"
    assert state["model_calls"][0]["format_normalizations"] == ["dropped_empty_workflow_fields_on_answer"]

    rejected, prompts2, _ = run(
        "查论文宽度",
        dict(type="answer", answer="直接答", tasks=[task("paper", "literature", "查论文宽度")], actions=[]),
        dict(type="answer", answer="修正后的直接回答。"),
    )
    assert rejected["status"] == "completed" and len(prompts2) == 2
    assert rejected["first_decision_recovery"]["status"] == "repaired"
    assert rejected["answer"] == "修正后的直接回答。"


def test_empty_response_retries_without_json_mode_and_preserves_schema_repair_chance():
    # 1) Blank initial output recovers on clean non-json-mode retry (including empty tasks/actions).
    state, prompts, executed = run(
        "刚才那个结果为什么变差了？",
        "   \n\n   \t  ",
        dict(type="answer", answer="请补充所指指标和条件。", tasks=[], actions=[]),
    )
    assert state["status"] == "completed" and not executed and len(prompts) == 2
    assert prompts[0]["response_format"] == {"type": "json_object"}
    assert "response_format" not in prompts[1]
    assert "previous_output_excerpt" not in prompts[1]["messages"][-1]["content"]
    assert "valid_shapes" in prompts[1]["messages"][-1]["content"]
    assert state["first_decision_recovery"]["empty_retry"] == "succeeded"
    assert state["first_decision_recovery"]["status"] == "repaired"
    assert [c["stage"] for c in state["model_calls"]] == ["decide", "initial_empty_retry"]
    assert state["answer"] == "请补充所指指标和条件。"

    # 2) Blank initial output followed by schema mistake (type="clarify") still gets one schema repair.
    recovered, prompts2, _ = run(
        "刚才那个结果为什么变差了？",
        "   \n  ",
        dict(type="clarify", tasks=[task("c1", "clarify", "刚才那个结果为什么变差了？", clarification="请说明具体指标")]),
        dict(type="answer", answer="缺少前文上下文，请补充指标。"),
    )
    assert recovered["status"] == "completed" and len(prompts2) == 3
    assert [c["stage"] for c in recovered["model_calls"]] == ["decide", "initial_empty_retry", "initial_format_repair"]
    assert recovered["first_decision_recovery"]["empty_retry"] == "failed"
    assert recovered["first_decision_recovery"]["status"] == "repaired"
    assert "clarify" in prompts2[2]["messages"][-1]["content"]
    assert "valid_shapes" in prompts2[2]["messages"][-1]["content"]
    assert recovered["answer"] == "缺少前文上下文，请补充指标。"

    # 3) Repeated blank output stops without a redundant third call.
    failed, prompts3, _ = run("你好", "   \n ", "  \t ")
    assert failed["status"] == "failed"
    assert failed["stop_reason"] == "initial_decision_format_failed"
    assert len(prompts3) == 2
    assert [c["stage"] for c in failed["model_calls"]] == ["decide", "initial_empty_retry"]

    # 4) first_round_only never retries blank output.
    first_only, prompts4, _ = run("你好", "   \n ", first_round_only=True)
    assert first_only["stop_reason"] == "initial_decision_format_failed"
    assert len(prompts4) == 1 and "first_decision_recovery" not in first_only


@pytest.mark.parametrize("variant", ["single_action", "empty_tasks_workflow", "workflow_actions_type"])
def test_followup_single_action_empty_tasks_and_workflow_actions_execute_without_repair(variant):
    quote = "查试验样本记录"
    proposed = propose("sample", action("query_experiment_data", reason="Fetch", sql=SQL))
    if variant == "single_action":
        followup = proposed
    elif variant == "empty_tasks_workflow":
        followup = dict(type="workflow", tasks=[], actions=[proposed])
    else:
        followup = dict(type="workflow_actions", actions=[proposed])
    state, prompts, executed = run(
        quote,
        decision(task("sample", "sql", quote), actions=[propose("sample", directory())]),
        followup,
        finish("结果为 8000 转 [1]。"),
    )
    assert state["status"] == "completed", state
    assert "followup_tool_recoveries" not in state
    assert len(prompts) == 3
    assert [req["tool"] for req in executed] == ["describe_experiment_data", "query_experiment_data"]


def test_followup_nonempty_tasks_stays_rejected_and_repair_includes_valid_shapes():
    quote = "查试验样本记录"
    proposed = propose("sample", action("query_experiment_data", reason="Fetch", sql=SQL))
    state, prompts, executed = run(
        quote,
        decision(task("sample", "sql", quote), actions=[propose("sample", directory())]),
        decision(task("sample", "sql", quote), actions=[proposed]),
        dict(actions=[proposed]),
        finish("结果为 8000 转 [1]。"),
    )
    assert state["status"] == "completed", state
    assert state["followup_tool_recoveries"][0]["status"] == "repaired"
    repair_msg = prompts[2]["messages"][-1]["content"]
    assert "Omit top-level tasks/plan" in repair_msg
    assert "valid_shapes" in repair_msg
    assert [req["tool"] for req in executed] == ["describe_experiment_data", "query_experiment_data"]


def test_clarify_cannot_depend_on_sql_and_directory_clarification_stops_without_query():
    question = "高转速的针叶木浆强度平均是多少？"
    state, prompts, executed = run(
        question,
        decision(
            task("check_fields", "sql", question),
            task("ask_user", "clarify", question, parent="check_fields", keys=["field_names", "enums"],
                 clarification="请确认阈值与强度指标"),
            actions=[propose("check_fields", directory())],
        ),
        decision(
            task("check_fields", "sql", question),
            actions=[propose("check_fields", directory())],
        ),
        finish("数据库只有累计打浆转数，无 rpm 字段；请明确累计转数阈值及具体强度指标。"),
    )
    assert state["status"] == "completed", state
    assert state["first_decision_recovery"]["status"] == "repaired"
    assert "cannot depend on other tasks" in prompts[1]["messages"][-1]["content"]
    assert "Do not invent thresholds" in prompts[0]["messages"][0]["content"]
    assert "sql_clarification_policy" in str(prompts[2]["messages"])
    assert [req["tool"] for req in executed] == ["describe_experiment_data"]
    assert len(prompts) == 3
    assert "累计打浆转数" in state["answer"]


def test_sql_to_sql_schema_metadata_dependency_is_rejected_and_repaired():
    q_fields, q_val = "列出细小纤维指标及单位", "查G01循环1的汇总值"
    question = f"{q_fields}，并{q_val}。"
    state, prompts, executed = run(
        question,
        decision(
            task("sql_fields", "sql", q_fields),
            task("sql_g01", "sql", q_val, parent="sql_fields", keys=["column_names", "fines_unit"]),
            actions=[propose("sql_fields", directory())],
        ),
        decision(
            task("sql_all", "sql", question),
            actions=[propose("sql_all", directory())],
        ),
        [action("query_experiment_data", task_id="sql_all", reason="查G01汇总值", sql=SQL)],
        finish("已核对字段并查得汇总值 [1]。"),
    )
    assert state["status"] == "completed", state
    assert state["first_decision_recovery"]["status"] == "repaired"
    assert "SQL schema/metadata outputs" in prompts[1]["messages"][-1]["content"]
    assert [req["tool"] for req in executed] == ["describe_experiment_data", "query_experiment_data"]


def test_initial_direct_answer_recovers_unescaped_string_newlines():
    raw_with_literal_newline = '{"type":"answer","answer":"第一行\n\n第二行"}'
    state, prompts, executed = run("高转速的针叶木浆强度平均是多少？", raw_with_literal_newline)
    assert state["status"] == "completed" and not executed and len(prompts) == 1
    assert "first_decision_recovery" not in state
    assert state["answer"] == "第一行\n\n第二行"
    assert state["model_calls"][0]["format_normalizations"] == ["escaped_string_newlines"]


def test_direct_answer_is_rejected_when_question_names_library_paper_and_repaired_to_workflow():
    directory_entries = [
        dict(document_id=PAPER, title="Challenges in computational materials modelling",
             authors=["Flávia P. Morais", "Joana M.R. Curto"], year=2022, label="Morais与Curto（2022）"),
    ]
    question = "Morais与Curto（2022）的表1里宽度单位是什么？"
    state, prompts, executed = run(
        question,
        dict(type="answer", answer="我需要先查证 Morais与Curto（2022）表1 的实际内容。"),
        decision(task("paper", "literature", question), actions=[propose("paper", table())]),
        finish("表1中宽度单位为 μm [1]。"),
        paper_directory=directory_entries,
    )
    assert state["status"] == "completed", state
    assert state["first_decision_recovery"]["status"] == "repaired"
    repair_prompt = prompts[1]["messages"][-1]["content"]
    assert PAPER in repair_prompt and "Morais与Curto（2022）" in repair_prompt
    assert [req["tool"] for req in executed] == ["read_table"]
    assert "μm [1]" in state["answer"]


def test_direct_answer_is_rejected_on_self_contradictory_need_to_check_paper():
    question = "2020年那篇蔗渣浆论文的表1数据是什么？"
    state, prompts, executed = run(
        question,
        dict(type="answer", answer="我手上没有可以直接核对的表1原文内容，需要进一步查阅。"),
        decision(task("paper", "literature", question), actions=[propose("paper", table())]),
        finish("已查阅原表 [1]。"),
    )
    assert state["status"] == "completed", state
    assert state["first_decision_recovery"]["status"] == "repaired"
    assert "ends the run immediately" in prompts[1]["messages"][-1]["content"]
    assert [req["tool"] for req in executed] == ["read_table"]


def test_direct_answer_remains_allowed_when_user_forbids_lookup_or_names_external_paper():
    directory_entries = [
        dict(document_id=PAPER, title="Challenges in computational materials modelling",
             authors=["Flávia P. Morais", "Joana M.R. Curto"], year=2022, label="Morais与Curto（2022）"),
    ]
    opt_out, prompts1, exec1 = run(
        "请把下面这句话改得更正式，不查论文：Morais与Curto（2022）讨论了纤维粗度。",
        dict(type="answer", answer="Morais与Curto（2022）对纤维粗度参数进行了系统探讨。"),
        paper_directory=directory_entries,
    )
    assert opt_out["status"] == "completed" and not exec1 and len(prompts1) == 1
    assert "first_decision_recovery" not in opt_out

    external, prompts2, exec2 = run(
        "Smith等（2025）的论文在当前文献库里吗？",
        dict(type="answer", answer="当前激活的文献库目录中没有 Smith等（2025）这篇论文。"),
        paper_directory=directory_entries,
    )
    assert external["status"] == "completed" and not exec2 and len(prompts2) == 1
    assert "first_decision_recovery" not in external


def test_initial_protocol_prompts_cover_json_wrapped_direct_answer_and_mixed_daily_direct_tasks():
    payload = json.dumps({"date": "2026-12-14", "weekday": "星期一"}, ensure_ascii=False)
    state, prompts, executed = run(
        "按北京时间回答今天的日期和星期几，只输出字段为 date、weekday 的 JSON 对象。",
        dict(type="answer", answer=payload),
    )
    sys_prompt = prompts[0]["messages"][0]["content"]
    assert 'wrap that JSON as an escaped string inside {"type":"answer","answer":"..."}' in sys_prompt
    assert 'MUST register that\nitem as a separate task with kind="direct"' in sys_prompt
    assert '"id":"daily","kind":"direct"' in sys_prompt
    assert state["status"] == "completed" and not executed and len(prompts) == 1
    assert json.loads(state["answer"]) == {"date": "2026-12-14", "weekday": "星期一"}


def test_publish_task_output_does_not_consume_tool_budget_and_matches_normalized_latex_quotes():
    paper, local = "查论文输入与目标单位", "按论文单位查本地字段"
    latex_table = (
        "kink index $( \\mathrm { m i n } ^ { - 1 } )$ and coarseness, "
        "tear index $( \\mathrm { m N m } ^ { 2 } / \\mathrm { g } )$."
    )

    def execute(req):
        if req["tool"] == "read_table":
            return dict(status="completed", result=dict(table=dict(ref="[1]", text=latex_table)))
        if req["tool"] == "describe_experiment_data":
            return dict(status="completed", result=dict(views=[dict(name=VIEW)]))
        return dict(status="completed", result=dict(ref="[2]", columns=["beating_revolutions"], rows=[[8000]]))

    state, _, executed = run(
        f"{paper}；{local}",
        decision(
            task("paper", "literature", paper),
            task("local", "sql", local, parent="paper", keys=["fiber_inputs", "paper_targets"]),
            actions=[propose("paper", table())],
        ),
        # 1) Paraphrased/invented quote is still rejected, without burning external tool budget.
        dict(actions=[propose("paper", action(PUBLISH_TOOL, task_id="paper", output="fiber_inputs", ref="[1]",
                                              quote="invented paraphrase not in paper"))]),
        # 2) Matching nested task_id + LaTeX \(...\) delimiter variants pass and do not consume max_tool_calls=3.
        dict(actions=[
            propose("paper", action(PUBLISH_TOOL, task_id="paper", output="fiber_inputs", ref="[1]",
                                    quote=r"kink index ( \( \mathrm { m i n } ^ { - 1 } \) ) and coarseness")),
            propose("paper", action(PUBLISH_TOOL, task_id="paper", output="paper_targets", ref="[1]",
                                    quote=r"tear index \( \mathrm { m N m } ^ { 2 } / \mathrm { g } \)")),
        ]),
        [action("describe_experiment_data", task_id="local", reason="Check catalog", views=[VIEW])],
        [action("query_experiment_data", task_id="local", reason="Fetch matched metric", sql=SQL)],
        finish("已核对论文单位 [1] 并完成本地查询 [2]。"),
        executor=execute,
        budget=AgentBudget(max_tool_calls=3),
    )
    assert state["status"] == "completed", state
    assert state["tool_attempts"] == 3
    assert [req["tool"] for req in executed] == ["read_table", "describe_experiment_data", "query_experiment_data"]
    assert any(tc["result"].get("error_code") == "invalid_output_quote" for tc in state["tool_calls"])
    published = state["question_intent"]["tasks"][0]["outputs"]
    assert set(published) == {"fiber_inputs", "paper_targets"}


def test_table_title_cannot_unlock_sql_but_corrected_row_can():
    paper, local = "查论文原表", "按给定样本查本地"
    source = ("Table 1. Results<table><tr><td>Sample</td><td>Level</td></tr>"
              "<tr><td>A</td><td>8000</td></tr></table>")

    def execute(request):
        if request["tool"] == "read_table":
            return dict(status="completed", result=dict(table=dict(ref="[1]", text=source)))
        if request["tool"] == "describe_experiment_data":
            return dict(status="completed", result=dict(views=[dict(name=VIEW)]))
        return dict(status="completed", result=dict(ref="[2]", columns=["beating_revolutions"], rows=[[8000]]))

    def publish(quote):
        return action(PUBLISH_TOOL, task_id="paper", output="level", ref="[1]", quote=quote)

    corrected = "Sample | Level ... A | 8000"
    state, _, executed = run(
        f"{paper}；{local}",
        decision(task("paper", "literature", paper),
                 task("local", "sql", local, parent="paper", keys=["level"]),
                 actions=[propose("paper", table())]),
        [publish("Table 1. Results")],
        [action("describe_experiment_data", task_id="local", reason="Check catalog", views=[VIEW])],
        [publish(corrected)],
        [action("describe_experiment_data", task_id="local", reason="Check catalog", views=[VIEW])],
        [action("query_experiment_data", task_id="local", reason="Fetch matched metric", sql=SQL)],
        finish("论文 [1] 与本地 [2] 已核对。"),
        executor=execute,
    )
    calls = state["tool_calls"]
    assert calls[1]["result"]["error_code"] == "invalid_output_quote"
    assert "table title" in calls[1]["result"]["recovery_guidance"]
    # No SQL task is ready, so the catalog tool is not exposed yet.
    assert calls[2]["result"]["error_code"] == "tool_not_allowed"
    assert [req["tool"] for req in executed] == ["read_table", "describe_experiment_data", "query_experiment_data"]
    assert state["question_intent"]["tasks"][0]["outputs"]["level"] == {"ref": "[1]", "value": corrected}


def test_cross_task_sql_reuses_described_views_but_blocks_uninspected_views_and_same_turn_sql():
    rows_q, fields_q = "查本地再生循环样本数", "核对本地再生循环字段覆盖"
    view_a = "fiber.v_recycled_cycle_detail"
    view_b = "fiber.v_recycled_cycle_summary"
    uninspected = "fiber.v_beating_analysis"
    cte_sql = (
        f"WITH base AS (SELECT block_id FROM {view_a}) "
        f"SELECT COUNT(*) AS n FROM base JOIN {view_b} s ON base.block_id = s.block_id"
    )
    uninspected_sql = f"SELECT COUNT(*) AS n FROM {uninspected}"

    def execute(req):
        if req["tool"] == "describe_experiment_data":
            return dict(status="completed", result=dict(views={view_a: {}, view_b: {}}))
        return dict(status="completed", result=dict(ref="[1]", columns=["n"], rows=[[24]]))

    state, _, executed = run(
        f"{rows_q}；{fields_q}",
        decision(
            task("local_rows", "sql", rows_q),
            task("local_fields", "sql", fields_q),
            actions=[
                propose("local_rows", action("describe_experiment_data", reason="查再生目录", views=[view_a, view_b])),
                # Same-turn query must still be blocked even though describe runs in this turn.
                propose("local_fields", action("query_experiment_data", reason="同轮偷跑", sql=cte_sql)),
            ],
        ),
        [
            action("query_experiment_data", task_id="local_fields", reason="复用已查目录查CTE", sql=cte_sql),
            action("query_experiment_data", task_id="local_fields", reason="查未检查新视图", sql=uninspected_sql),
            action("query_experiment_data", task_id="local_rows", reason="查行数", sql=f"SELECT COUNT(*) AS n FROM {view_a}"),
        ],
        finish("已完成再生样本数与字段核对 [1]。"),
        executor=execute,
    )
    assert state["status"] == "completed", state
    assert [req["tool"] for req in executed] == [
        "describe_experiment_data", "query_experiment_data", "query_experiment_data",
    ]
    blocked_calls = [tc for tc in state["tool_calls"] if tc["status"] == "blocked"]
    assert len(blocked_calls) == 2
    assert blocked_calls[0]["result"]["error_code"] == "workflow_directory_required"
    assert blocked_calls[1]["result"]["error_code"] == "workflow_directory_required"
    assert uninspected in blocked_calls[1]["result"]["notice"]
    reused_call = next(
        tc for tc in state["tool_calls"]
        if tc.get("workflow_task_id") == "local_fields" and tc["status"] == "completed"
    )
    assert reused_call["dispatch_context"]["catalog_ready"] is True


def test_untouched_ready_sql_task_is_still_reminded_after_another_sql_task_inspected_catalog():
    q_a, q_b = "查样本总数", "查再生循环总数"
    sql_a = f"SELECT COUNT(*) AS n FROM {VIEW}"
    sql_b = f"SELECT COUNT(DISTINCT sample_id) AS n FROM {VIEW}"

    def execute(req):
        if req["tool"] == "describe_experiment_data":
            return dict(status="completed", result=dict(views={VIEW: {}}))
        return dict(status="completed", result=dict(ref="[1]", columns=["n"], rows=[[10]]))

    state, prompts, executed = run(
        f"{q_a}；{q_b}",
        decision(
            task("local_a", "sql", q_a),
            task("local_b", "sql", q_b),
            actions=[propose("local_a", directory())],
        ),
        [action("query_experiment_data", task_id="local_a", reason="查总数", sql=sql_a)],
        # Premature finish without touching local_b must trigger remind_ready_tasks.
        finish("仅查了第一项 [1]。"),
        [action("query_experiment_data", task_id="local_b", reason="补查第二项", sql=sql_b)],
        finish("两项均已完成查询 [1]。"),
        executor=execute,
    )
    assert state["status"] == "completed", state
    assert [req["tool"] for req in executed] == [
        "describe_experiment_data", "query_experiment_data", "query_experiment_data",
    ]
    assert any("local_b" in str(msg.get("content", "")) for msg in prompts[3]["messages"])


def test_default_single_agent_tool_budget_is_twelve_across_runtime_and_catalog(tmp_path):
    from types import SimpleNamespace
    from app.evaluation_catalog import runtime_manifest

    assert AgentBudget().max_tool_calls == 12
    manifest = runtime_manifest(SimpleNamespace(library_root=tmp_path, agent_architecture="single", timeout_seconds=370))
    assert manifest["budget"]["tools"] == 12


def test_explicit_ask_first_sql_workflow_rejects_unclarified_plan_and_repairs_with_zero_tools():
    # Replay ee7dd4f2 FLOW09: user explicitly asks to confirm threshold first ("门槛先问我"),
    # so registering a ready sql task with describe_experiment_data must be rejected and repaired
    # into a clarify + waiting sql workflow with zero tool executions.
    question = "统计针叶木高转数样本数，高转数的门槛先问我。"
    state, prompts, executed = run(
        question,
        decision(
            task("count_needle", "sql", question),
            actions=[propose("count_needle", directory())],
        ),
        decision(
            task("clarify_threshold", "clarify", "高转数的门槛先问我", clarification="请问高转数的门槛定为多少累计打浆转数？"),
            task("count_needle", "sql", "统计针叶木高转数样本数", parent="clarify_threshold", keys=["threshold"]),
        ),
    )
    assert state["status"] == "completed", state
    assert not executed
    assert state["first_decision_recovery"]["status"] == "repaired"
    assert "clarify task" in prompts[1]["messages"][-1]["content"]
    assert state["question_intent"]["tasks"][0]["status"] == "ask"
    assert state["question_intent"]["tasks"][1]["status"] == "unresolved"
    assert "请问高转数的门槛定为多少累计打浆转数？" in state["answer"]

    # Also reject a plan that adds clarify but leaves the gated sql task unlinked (depends_on=[]).
    state2, _, executed2 = run(
        question,
        decision(
            task("clarify_threshold", "clarify", "高转数的门槛先问我", clarification="请问门槛是多少？"),
            task("count_needle", "sql", "统计针叶木高转数样本数"),
            actions=[propose("count_needle", directory())],
        ),
        decision(
            task("clarify_threshold", "clarify", "高转数的门槛先问我", clarification="请问门槛是多少？"),
            task("count_needle", "sql", "统计针叶木高转数样本数", parent="clarify_threshold", keys=["threshold"]),
        ),
    )
    assert state2["status"] == "completed", state2
    assert not executed2
    assert state2["first_decision_recovery"]["status"] == "repaired"


def test_multi_source_synthesis_task_and_sql_field_summary_dependency_are_rejected_and_repaired():
    # Replay ee7dd4f2 MIX15: final feasibility judgment must not be registered as a dependent
    # literature task over multiple upstream tasks or SQL field-summary outputs (e.g. blend_fields).
    local_q = "先查它现有的长度、宽度及定量字段"
    morais_q = "再比较Morais与Curto（2022）的三维网络模拟"
    clsm_q = "与2020年CLSM论文获得结构信息的方法"
    synth_q = "仅凭我们目前查到的这几个数，能否直接填一个可靠孔隙率？请说明还需哪类数据或验证"
    question = f"我想给本地BLEND_SW050_HW050补上纸张孔隙率。{local_q}，{morais_q}{clsm_q}。{synth_q}，不要实际补写数据库。"

    bad_synth_task = {
        "id": "porosity_feasibility",
        "kind": "literature",
        "source_quote": synth_q,
        "goal": "基于两篇论文与本地字段判断是否可直接填孔隙率",
        "depends_on": [
            {"task_id": "morais_3d", "outputs": ["morais_inputs"]},
            {"task_id": "clsm_3d", "outputs": ["clsm_method"]},
            {"task_id": "local_fields", "outputs": ["blend_fields"]},
        ],
    }
    state, prompts, executed = run(
        question,
        decision(
            task("local_fields", "sql", local_q),
            task("morais_3d", "literature", morais_q),
            task("clsm_3d", "literature", clsm_q),
            bad_synth_task,
            actions=[propose("local_fields", directory()), propose("morais_3d", table())],
        ),
        decision(
            task("local_fields", "sql", local_q),
            task("morais_3d", "literature", morais_q),
            task("clsm_3d", "literature", clsm_q),
            actions=[propose("local_fields", directory()), propose("morais_3d", table()), propose("clsm_3d", table())],
        ),
        [action("query_experiment_data", task_id="local_fields", reason="查复配样本字段", sql=SQL)],
        finish("仅凭长度、宽度和定量不能直接填可靠孔隙率，还需厚度/密实度及实测验证 [1]。"),
    )
    assert state["status"] == "completed", state
    assert state["first_decision_recovery"]["status"] == "repaired"
    assert [req["tool"] for req in executed] == [
        "describe_experiment_data", "read_table", "read_table", "query_experiment_data",
    ]
    assert all(not row["missing_inputs"] for row in state["question_intent"]["tasks"])
    assert "尚未执行" not in state["answer"]

    # Also verify pure multi-parent synthesis task (without blend_fields) is rejected too (MIX05 pattern).
    bad_multi_parent = {
        "id": "porosity_feasibility",
        "kind": "literature",
        "source_quote": synth_q,
        "goal": "综合比较判断可行性",
        "depends_on": [
            {"task_id": "morais_3d", "outputs": ["morais_inputs"]},
            {"task_id": "clsm_3d", "outputs": ["clsm_method"]},
        ],
    }
    state2, prompts2, _ = run(
        question,
        decision(
            task("local_fields", "sql", local_q),
            task("morais_3d", "literature", morais_q),
            task("clsm_3d", "literature", clsm_q),
            bad_multi_parent,
        ),
        decision(
            task("local_fields", "sql", local_q),
            task("morais_3d", "literature", morais_q),
            task("clsm_3d", "literature", clsm_q),
            actions=[propose("local_fields", directory()), propose("morais_3d", table()), propose("clsm_3d", table())],
        ),
        [action("query_experiment_data", task_id="local_fields", reason="查复配样本字段", sql=SQL)],
        finish("已完成综合判断 [1]。"),
    )
    assert state2["status"] == "completed", state2
    assert state2["first_decision_recovery"]["status"] == "repaired"
    assert "multiple upstream research tasks" in prompts2[1]["messages"][-1]["content"]


def test_invalid_json_initial_decision_forwards_syntax_detail_and_repairs():
    # Replay a607f419 FSHO-L13: missing closing '}' on actions[0].arguments before ',{"task_id":...}'.
    q1 = "查论文A的循环单元"
    q2 = "查论文B的淀粉添加量"
    question = f"{q1}；{q2}"
    broken_json = (
        '{"type":"workflow","tasks":['
        f'{{"id":"t1","kind":"literature","source_quote":"{q1}","goal":"查循环单元","depends_on":[]}},'
        f'{{"id":"t2","kind":"literature","source_quote":"{q2}","goal":"查淀粉添加量","depends_on":[]}}'
        '],"actions":['
        f'{{"task_id":"t1","name":"read_table","arguments":{{"document_id":"{PAPER}","table_number":"1","reason":"查表1"}},'
        f'{{"task_id":"t2","name":"read_table","arguments":{{"document_id":"{PAPER}","table_number":"2","reason":"查表2"}}'
        '}]}'
    )
    fixed = decision(
        task("t1", "literature", q1),
        task("t2", "literature", q2),
        actions=[propose("t1", table()), propose("t2", table())],
    )
    state, prompts, executed = run(
        question,
        broken_json,
        fixed,
        finish("已核对两篇论文的实验记录字段 [1]。"),
    )
    assert state["status"] == "completed", state
    assert len(executed) == 2
    assert state["first_decision_recovery"]["initial_error"] == "invalid_json"
    assert state["first_decision_recovery"]["status"] == "repaired"
    assert "<<<HERE>>>" in state["first_decision_recovery"]["initial_detail"]
    repair_payload = json.loads(prompts[1]["messages"][-1]["content"])
    assert repair_payload["problem"] == "invalid_json"
    assert "line 1, column" in repair_payload["syntax_detail"]
    assert "<<<HERE>>>" in repair_payload["syntax_detail"]


def test_runtime_clock_stays_trailing_and_prompt_strips_legacy_registration_and_verified_identity_source():
    from literature_rag.application.agent_setup import RUNTIME_CLOCK_MARKER

    directory_entries = [
        dict(
            document_id=PAPER, title="Morais 2022", authors=["F. Morais"], year=2022,
            label="Morais与Curto（2022）", identity_status="verified_pdf_metadata",
            identity_source={"source": "PDF title/citation page", "page": 1, "method": "manually_verified"},
        ),
        dict(
            document_id="doc_unverified", title="Unknown", authors=[], year=None,
            label="Unknown", identity_status="unverified",
            identity_source={"source": "filename_only"},
        ),
    ]
    quote = "查Morais与Curto（2022）表1宽度单位"
    state, prompts, _ = run(
        quote,
        decision(task("paper", "literature", quote), actions=[propose("paper", table())]),
        finish("宽度单位为 μm [1]。"),
        paper_directory=directory_entries,
    )
    assert state["status"] == "completed", state
    sys_turn1 = prompts[0]["messages"][0]["content"]
    sys_turn2 = prompts[1]["messages"][0]["content"]
    # Runtime clock sits at the very end of both Turn 1 and Turn 2 system prompts for KV prefix caching.
    head1, sep1, tail1 = sys_turn1.rpartition(RUNTIME_CLOCK_MARKER)
    head2, sep2, tail2 = sys_turn2.rpartition(RUNTIME_CLOCK_MARKER)
    assert sep1 and "\n" not in tail1 and state["runtime_clock"]["iso"] in tail1
    assert sep2 and "\n" not in tail2 and state["runtime_clock"]["iso"] in tail2
    # Turn 1 and Turn 2 share the complete static base prefix up to the turn-specific suffix.
    marker = "First decision JSON protocol"
    assert marker in head1 and marker not in head2
    shared_end = head2.index("\nThe workflow is registered.")
    assert head1[:shared_end] == head2[:shared_end]
    # Dead legacy registration instructions and verified identity_source boilerplate are omitted from prompts,
    # while state['paper_directory'] preserves full metadata and unverified entries retain their identity_source.
    for obsolete in ("target_requirements", "coverage_updates", "correction_id", "PDF title/citation page"):
        assert obsolete not in sys_turn1
        assert obsolete not in sys_turn2
    assert "filename_only" in sys_turn1
    assert state["paper_directory"][0]["identity_source"]["method"] == "manually_verified"
    assert '"title":"Source Quote"' not in sys_turn1


def test_publish_task_output_ignores_redundant_cross_mode_fields_when_valid_and_explains_when_invalid():
    # Replay a607f419/13e7e3d8 FSHO-M02 (SQL cell + redundant quote) and FSHO-M07 (literature quote + redundant column/row_index).
    sql_q, paper_q = "查本地耐破指数最高样本", "查论文表7中Softwood最低指标"
    table_text = "Table 7. Predicted by observed R^2. Softwood Tear index 0.695."

    def execute(req):
        if req["tool"] == "describe_experiment_data":
            return dict(status="completed", result=dict(views={VIEW: {}}))
        if req["tool"] == "query_experiment_data":
            return dict(status="completed", result=dict(
                ref="[1]", columns=["canonical_code", "burst_index"],
                rows=[["BLEND_SW090_HW010", 7.11], ["BLEND_SW080_HW020", 5.97]],
            ))
        return dict(status="completed", result=dict(table=dict(ref="[2]", text=table_text)))

    # 1) SQL publish: invalid column + quote gives explicit "Omit quote" error; valid column/row_index + redundant quote
    # succeeds using the exact DB cell value (7.11, not quote "999.99") and reports ignored_fields.
    state, _, executed = run(
        f"{sql_q}；{paper_q}",
        decision(
            task("sql_top", "sql", sql_q),
            task("lit_follow", "literature", paper_q, parent="sql_top", keys=["burst_index"]),
            actions=[propose("sql_top", directory())],
        ),
        [action("query_experiment_data", task_id="sql_top", reason="查耐破最高行", sql=SQL)],
        [action(PUBLISH_TOOL, task_id="sql_top", output="burst_index", ref="[1]",
                column="missing_col", row_index=0, quote="7.1100")],
        [action(PUBLISH_TOOL, task_id="sql_top", output="burst_index", ref="[1]",
                column="burst_index", row_index=0, quote="999.99")],
        [action("read_table", task_id="lit_follow", document_id=PAPER, table_number="7", reason="读表7")],
        finish("最高耐破为 7.11 [1]，论文表7已核对 [2]。"),
        executor=execute,
    )
    assert state["status"] == "completed", state
    assert [req["tool"] for req in executed] == ["describe_experiment_data", "query_experiment_data", "read_table"]
    bad_sql_pub = next(tc for tc in state["tool_calls"] if tc["result"].get("error_code") == "invalid_output_cell")
    assert "Omit quote for SQL outputs" in bad_sql_pub["result"]["notice"]
    ok_sql_pub = next(
        tc for tc in state["tool_calls"]
        if tc["request"].get("tool") == PUBLISH_TOOL and tc["status"] == "completed"
    )
    assert ok_sql_pub["result"]["result"]["value"] == 7.11
    assert ok_sql_pub["result"]["result"]["ignored_fields"] == ["quote"]
    assert state["question_intent"]["tasks"][0]["outputs"]["burst_index"] == {
        "ref": "[1]", "column": "burst_index", "row_index": 0, "value": 7.11,
    }

    # 2) Literature publish: non-matching quote + column/row_index gives explicit "Omit column and row_index" error;
    # exact verbatim quote + redundant column/row_index succeeds cleanly without leaking column/row_index.
    state2, _, executed2 = run(
        f"{paper_q}；{sql_q}",
        decision(
            task("lit_t7", "literature", paper_q),
            task("sql_follow", "sql", sql_q, parent="lit_t7", keys=["lowest_metric"]),
            actions=[propose("lit_t7", action("read_table", document_id=PAPER, table_number="7", reason="读表7"))],
        ),
        [action(PUBLISH_TOOL, task_id="lit_t7", output="lowest_metric", ref="[2]",
                quote="paraphrased not in table", column="Tear index", row_index=2)],
        [action(PUBLISH_TOOL, task_id="lit_t7", output="lowest_metric", ref="[2]",
                quote="Softwood Tear index 0.695", column="Tear index", row_index=2)],
        [action("describe_experiment_data", task_id="sql_follow", reason="查目录", views=[VIEW])],
        [action("query_experiment_data", task_id="sql_follow", reason="查本地", sql=SQL)],
        finish("表7最低为 Tear index 0.695 [2]，本地已查 [1]。"),
        executor=execute,
    )
    assert state2["status"] == "completed", state2
    assert [req["tool"] for req in executed2] == ["read_table", "describe_experiment_data", "query_experiment_data"]
    bad_lit_pub = next(tc for tc in state2["tool_calls"] if tc["result"].get("error_code") == "invalid_output_quote")
    assert "Omit column and row_index for literature outputs" in bad_lit_pub["result"]["notice"]
    ok_lit_pub = next(
        tc for tc in state2["tool_calls"]
        if tc["request"].get("tool") == PUBLISH_TOOL and tc["status"] == "completed"
    )
    assert ok_lit_pub["result"]["result"]["ignored_fields"] == ["column", "row_index"]
    assert state2["question_intent"]["tasks"][0]["outputs"]["lowest_metric"] == {
        "ref": "[2]", "value": "Softwood Tear index 0.695",
    }


def test_quote_matching_supports_html_table_rows_latex_braces_and_inline_tags_without_accepting_edits():
    from literature_rag.application.publication_quotes import entry_quote_problem, quote_problem

    html_table = (
        "Table 7. Predicted by observed $R ^ { 2 } .$\n\n"
        "<table><tr><td>Tensile index</td><td>Tear index</td><td>Burst index</td></tr>"
        "<tr><td>Softwood</td><td>0.987</td><td>0.695</td><td>0.995</td></tr></table>\n"
        "Paper strength is developed through pulp re<sup>fi</sup>ning."
    )
    # Table mode allows verbatim table rows (with pipes/LaTeX/footnotes) and rejects title-only/fabricated quotes.
    assert quote_problem("Softwood | 0.987 | 0.695 | 0.995", html_table, read_table=True) is None
    assert quote_problem("| Softwood | 0.987 | 0.695 | 0.995 |", html_table, read_table=True) is None
    assert quote_problem("Table 7. Predicted by observed R^2 . ... Softwood | 0.987 | 0.695 | 0.995", html_table, read_table=True) is None
    assert quote_problem("Table 7. Predicted by observed R². ... Softwood | 0.987 | 0.695 | 0.995", html_table, read_table=True) is None
    assert quote_problem("Softwood | 0.987 | 0.695 | 0.995 ... Paper strength is developed through pulp refining.", html_table, read_table=True) is None
    assert "table title" in quote_problem("Table 7. Predicted by observed R^2 .", html_table, read_table=True)

    # Prose mode still matches normalized LaTeX and inline tags verbatim.
    assert quote_problem("Paper strength is developed through pulp refining.", "Paper strength is developed through pulp re<sup>fi</sup>ning.") is None

    # search_literature table chunk blocks title-only handoffs while permitting valid data rows.
    search_entry = {"ref": "[1]", "text": html_table, "source_chunks": [{"kind": "table", "text": html_table}]}
    assert "table title" in entry_quote_problem("Table 7. Predicted by observed R^2 .", search_entry, tool="search_literature")
    assert entry_quote_problem("Softwood | 0.987 | 0.695 | 0.995", search_entry, tool="search_literature") is None

    # Fabricated values, swapped columns, or model commentary must still be rejected.
    assert quote_problem("Softwood | 0.987 | 0.500 | 0.995", html_table, read_table=True) is not None
    assert quote_problem("Softwood | 0.695 | 0.987 | 0.995", html_table, read_table=True) is not None
    assert quote_problem("lowest R² for Softwood row is Tear index = 0.695", html_table, read_table=True) is not None


@pytest.mark.parametrize("stage, after", [("collect", 0), ("dispatch", 1), ("collect", 2),
                                           ("dispatch", 3), ("finalize", 4), ("validate", 4)])
def test_resume_preserves_messages_dispatch_evidence_and_budgets(tmp_path, stage, after):
    from hashlib import sha256
    from literature_rag.application.agent_checkpoint import PauseController, InvalidCheckpoint

    class PauseOnce(PauseController):
        def boundary(self, s, current, pending=None):
            if current == stage and len(s.state["model_calls"]) == after:
                self.signal.touch()
            return super().boundary(s, current, pending)

    controller = PauseOnce(tmp_path, {"model": "test"}, lambda _: [])
    sql, literature = "查本地最高样本打浆转数", "按实际转数查论文"
    question = f"{sql}；{literature}"
    replies = [
        decision(task("sample", "sql", sql),
                 task("paper", "literature", literature, parent="sample", keys=["beating_revolutions"]),
                 actions=[propose("sample", directory())]),
        [action("query_experiment_data", task_id="sample", reason="Read actual result", sql=SQL)],
        [action("search_literature", task_id="paper", reason="Use actual value", query="8000 revolutions PFI")],
        finish("库内样本为 8000 转 [1]。论文讨论该档位 [2]。"),
    ]
    paused, calls, before = run(question, *replies, pause_controller=controller)
    assert paused["status"] == "paused", paused.get("stop_reason")
    assert len(calls) == after
    controller.signal.unlink()
    checksum = sha256(controller.path.read_bytes()).hexdigest()
    for identity, ledger, digest in [({}, [], checksum), (controller.identity, ["changed"], checksum),
                                     (controller.identity, [], "bad")]:
        with pytest.raises(InvalidCheckpoint):
            run(question, pause_controller=PauseController(tmp_path, identity, lambda _: ledger, digest))
    resume = PauseController(tmp_path, controller.identity, controller.evidence, checksum)
    state, prompts, remaining = run(question, *replies[after:], pause_controller=resume)
    assert state["status"] == "completed", state.get("stop_reason")
    assert len(prompts) + len(calls) == len(state["model_calls"]) == 4
    assert [req["tool"] for req in before + remaining] == [
        "describe_experiment_data", "query_experiment_data", "search_literature",
    ]
    assert state["resumptions"][0]["stage"] == stage
    assert not controller.path.exists()
    assert state["tool_calls"][-1]["workflow_inputs"]["sample"]["beating_revolutions"]["value"] == 8000
    assert '"value": 8000' in str((calls+prompts)[2]["messages"])
    assert state["budget_usage"]["tools"] == 3


def test_resume_retrieval_identity_detects_policy_changes_not_key_rotation():
    from literature_rag.config import Settings
    from literature_rag.application.agent_checkpoint import retrieval_identity
    settings = Settings(_env_file=None)
    baseline = retrieval_identity(settings)
    for field in ("context_expansion_enabled", "table_retrieval_enabled", "rerank_enabled"):
        assert baseline != retrieval_identity(settings.model_copy(update={field: not getattr(settings, field)}))
    for field in ("context_max_total_chars", "context_max_evidence_chars", "top_k"):
        assert baseline != retrieval_identity(settings.model_copy(update={field: getattr(settings, field) + 1}))
    assert baseline == retrieval_identity(settings.model_copy(update={"embedding_api_key": "changed"}))


def test_resume_preserves_table_proof_and_published_output_across_repeated_pauses(tmp_path):
    from hashlib import sha256
    from literature_rag.application.agent_checkpoint import PauseController

    class PauseAfterTool(PauseController):
        def boundary(self, s, stage, pending=None):
            if stage == "collect" and len(s.state["model_calls"]) == target:
                self.signal.touch()
            return super().boundary(s, stage, pending)

    paper, local = "查表里的宽度单位", "根据实际文献口径查本地"
    question = f"{paper}；{local}"
    replies = [
        decision(task("paper", "literature", paper),
                 task("local", "sql", local, parent="paper", keys=["width_unit"]),
                 actions=[propose("paper", table())]),
        [action(PUBLISH_TOOL, task_id="paper", output="width_unit", ref="[1]", quote="Width (μm)")],
        [action("describe_experiment_data", task_id="local", reason="Match Width (μm)", views=[VIEW])],
        [action("query_experiment_data", task_id="local", reason="Fetch the matched metric", sql=SQL)],
        finish("原表为 μm [1]，已查询本地字段。"),
    ]
    checksum = None
    all_requests = []
    for target in [1, 2, 3]:
        control = PauseAfterTool(tmp_path, {}, lambda _: [], checksum)
        state, prompts, requests = run(question, replies[target-1], pause_controller=control)
        assert state["status"] == "paused"
        all_requests.extend(requests)
        checksum = sha256(control.path.read_bytes()).hexdigest()
        control.signal.unlink()
    resume = PauseController(tmp_path, {}, lambda _: [], checksum)
    state, prompts, requests = run(question, *replies[3:], pause_controller=resume)
    assert state["status"] == "completed", state.get("stop_reason")
    assert [r["tool"] for r in all_requests + requests] == ["read_table", "describe_experiment_data", "query_experiment_data"]
    assert state["tool_calls"][-1]["workflow_inputs"]["paper"]["width_unit"]["value"] == "Width (μm)"
    assert len(state["resumptions"]) == 3
    assert len(state["model_calls"]) == 5
    assert state["citation_validation"]["status"] == "passed"

def test_paused_time_is_free_but_spent_budget_and_duplicate_guard_survive(tmp_path):
    from hashlib import sha256
    from literature_rag.application.agent_checkpoint import PauseController

    now = 100.0
    def clock():
        return now

    def read(request):
        nonlocal now
        now += 15
        control.signal.touch()
        return dict(status="completed", result=dict(table=dict(ref="[1]", text=TABLE_TEXT)))

    control = PauseController(tmp_path, {}, lambda _: [])
    question = "查看表格宽度单位"
    plan = decision(task("paper", "literature", question), actions=[propose("paper", table())])
    paused, _, _ = run(question, plan, executor=read, pause_controller=control, clock=clock)
    assert paused["status"] == "paused"
    now += 86400
    control.signal.unlink()
    resume = PauseController(tmp_path, {}, lambda _: [], sha256(control.path.read_bytes()).hexdigest())
    state, _, calls = run(question, [action("read_table", reason="Repeat", task_id="paper",
                                         document_id=PAPER, table_number="1")],
                          finish("表格宽度单位为 μm [1]。"), pause_controller=resume, clock=clock)
    assert state["status"] == "completed"
    assert state["resumptions"][0]["remaining"] == AgentBudget().total_seconds - 15
    assert not calls
    assert state["tool_calls"][-1]["result"]["error_code"] == "duplicate_call"


def test_source_quote_repair_accepts_fenced_json_and_rejects_empty_values():
    from literature_rag.application.agent_workflow import SourceQuoteRepair
    repair = SourceQuoteRepair('```json\n{"type":"workflow","tasks":[{"id":"t1","goal":"查数据","source_quote":"旧"}]}\n```', {'t1': 'bad'})
    merged = repair.merge({'t1': '查数据'})
    assert merged['tasks'][0]['source_quote'] == '查数据'
    with pytest.raises(ValueError, match='non-empty'):
        repair.merge({'t1': None})


def test_empty_source_quote_is_reported_as_validation_problem():
    from literature_rag.application.question_intent import _ground_source_quotes
    from types import SimpleNamespace
    with pytest.raises(Exception, match='empty'):
        _ground_source_quotes([SimpleNamespace(id='t1', source_quote='')], '用户问题')
