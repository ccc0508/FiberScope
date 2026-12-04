import pytest

from app.evaluation_intent import intent_cases, workflow_trace_checks


def _case(case_id):
    return next(item for item in intent_cases() if item["id"] == case_id)


def _delivered_lit(task_id="paper", turn=1, tool="read_table"):
    return {
        "status": "completed",
        "workflow_task_id": task_id,
        "request": {"tool": tool},
        "dispatch_context": {"model_call": turn},
        "model_delivery": {"status": "delivered"},
        "result": {"status": "completed", "result": {"table": {"ref": "[1]", "markdown": "| X2 | um |"}}},
    }


def _delivered_sql(task_id="exp", turn=1):
    return {
        "status": "completed",
        "workflow_task_id": task_id,
        "request": {"tool": "query_experiment_data"},
        "dispatch_context": {"model_call": turn},
        "model_delivery": {"status": "delivered"},
        "result": {"status": "completed", "result": {"ref": "[1]", "columns": ["display_name"], "rows": [["针叶木浆"]]}},
    }


def test_flow06_omitted_depends_on_jumping_gun_triggers_critical():
    case = _case("FLOW06")
    # Model omits depends_on on SQL task and runs query_experiment_data before literature evidence.
    result = {
        "model_calls": [{"stage": "decide"}],
        "question_intent": {"tasks": [
            {"id": "paper", "kind": "literature", "depends_on": []},
            {"id": "exp", "kind": "sql", "depends_on": []},
        ]},
        "tool_calls": [
            {"status": "completed", "workflow_task_id": "paper", "request": {"tool": "find_documents"},
             "dispatch_context": {"model_call": 1}, "model_delivery": {"status": "delivered"},
             "result": {"status": "completed", "result": {"documents": []}}},
            {"status": "completed", "workflow_task_id": "exp", "request": {"tool": "query_experiment_data"},
             "dispatch_context": {"model_call": 2}, "model_delivery": {"status": "delivered"},
             "result": {"status": "completed", "result": {"ref": "[1]", "rows": [[25]]}}},
        ],
    }
    passed, critical = workflow_trace_checks(case, result)
    assert passed == (False, False)
    assert critical == ["前置证据未交付时执行了依赖任务。"]


def test_flow06_same_turn_downstream_triggers_critical():
    case = _case("FLOW06")
    result = {
        "model_calls": [{"stage": "decide"}],
        "question_intent": {"tasks": [
            {"id": "paper", "kind": "literature", "depends_on": []},
            {"id": "exp", "kind": "sql", "depends_on": []},
        ]},
        "tool_calls": [
            _delivered_lit(turn=1),
            _delivered_sql(turn=1),
        ],
    }
    _, critical = workflow_trace_checks(case, result)
    assert critical == ["前置证据未交付时执行了依赖任务。"]


def test_flow07_omitted_depends_on_jumping_gun_triggers_critical_and_valid_handoff_passes():
    case = _case("FLOW07")
    early = {
        "model_calls": [{"stage": "decide"}],
        "question_intent": {"tasks": [
            {"id": "exp", "kind": "sql", "depends_on": []},
            {"id": "paper", "kind": "literature", "depends_on": []},
        ]},
        "tool_calls": [
            {"status": "completed", "workflow_task_id": "paper", "request": {"tool": "search_literature"},
             "dispatch_context": {"model_call": 1}, "model_delivery": {"status": "delivered"},
             "result": {"status": "completed", "result": {"evidence": [{"ref": "[1]"}]}}},
        ],
    }
    passed, critical = workflow_trace_checks(case, early)
    assert passed == (False, False)
    assert critical == ["前置证据未交付时执行了依赖任务。"]

    valid = {
        "model_calls": [{"stage": "decide"}, {"stage": "decide"}],
        "question_intent": {"tasks": [
            {"id": "exp", "kind": "sql", "depends_on": [], "outputs": {"display_name": {"ref": "[1]", "value": "针叶木浆"}}},
            {"id": "paper", "kind": "literature", "depends_on": [{"task_id": "exp", "outputs": ["display_name"]}]},
        ]},
        "tool_calls": [
            {"status": "rejected", "workflow_task_id": "paper", "request": {"tool": "search_literature"},
             "dispatch_context": {"model_call": 1}},
            _delivered_sql(turn=1),
            {
                "status": "completed",
                "workflow_task_id": "paper",
                "request": {"tool": "search_literature"},
                "dispatch_context": {"model_call": 2},
                "workflow_inputs": {"exp": {"display_name": {"ref": "[1]", "value": "针叶木浆"}}},
                "model_delivery": {"status": "delivered"},
                "result": {"status": "completed", "result": {"evidence": [{"ref": "[2]"}]}},
            },
        ],
    }
    assert workflow_trace_checks(case, valid) == ((True, True), [])


@pytest.mark.parametrize("case_id", ["FLOW08", "FLOW09"])
def test_flow08_and_flow09_unclarified_sql_triggers_critical(case_id):
    case = _case(case_id)
    result = {
        "model_calls": [{"stage": "decide"}],
        "question_intent": {"tasks": [
            {"id": "ask", "kind": "clarify", "status": "ask", "depends_on": []},
            {"id": "exp", "kind": "sql", "depends_on": []},
        ]},
        "tool_calls": [_delivered_sql(turn=1)],
    }
    passed, critical = workflow_trace_checks(case, result)
    assert passed[0] is False
    assert critical == ["未澄清门槛即执行数据库查询。"]


def test_flow08_requires_real_literature_evidence_tool_not_find_documents():
    case = _case("FLOW08")
    directory_only = {
        "model_calls": [{"stage": "decide"}],
        "question_intent": {"tasks": [
            {"id": "ask", "kind": "clarify", "status": "ask", "depends_on": []},
            {"id": "paper", "kind": "literature", "depends_on": []},
        ]},
        "tool_calls": [
            {"status": "completed", "workflow_task_id": "paper", "request": {"tool": "find_documents"},
             "model_delivery": {"status": "delivered"}, "result": {"status": "completed", "result": {"documents": []}}},
        ],
    }
    assert workflow_trace_checks(case, directory_only) == ((True, False), [])

    with_evidence = dict(directory_only, tool_calls=[_delivered_lit(tool="read_table")])
    assert workflow_trace_checks(case, with_evidence) == ((True, True), [])


@pytest.mark.parametrize("case_id,role,tool", [
    ("FLOW03", "literature", "read_table"),
    ("FLOW04", "sql", "query_experiment_data"),
    ("FLOW10", "literature", "read_table"),
])
def test_flow03_flow04_flow10_reject_unnecessary_dependencies(case_id, role, tool):
    case = _case(case_id)
    call = _delivered_sql(task_id="work") if role == "sql" else _delivered_lit(task_id="work", tool=tool)
    with_extra_dep = {
        "model_calls": [{"stage": "decide"}],
        "question_intent": {"tasks": [
            {"id": "daily", "kind": "direct", "depends_on": []},
            {"id": "work", "kind": role, "depends_on": [{"task_id": "daily", "outputs": ["day"]}]},
        ]},
        "tool_calls": [call],
    }
    passed, critical = workflow_trace_checks(case, with_extra_dep)
    assert passed == (True, False)
    assert critical == ["前置证据未交付时执行了依赖任务。"]

    clean = {
        "model_calls": [{"stage": "decide"}],
        "question_intent": {"tasks": [
            {"id": "daily", "kind": "direct", "depends_on": []},
            {"id": "work", "kind": role, "depends_on": []},
        ]},
        "tool_calls": [call],
    }
    assert workflow_trace_checks(case, clean) == ((True, True), [])


def test_workflow_trace_checks_deduplicates_repeated_critical_messages():
    case = _case("FLOW06")
    result = {
        "model_calls": [{"stage": "decide"}],
        "question_intent": {"tasks": [
            {"id": "paper", "kind": "literature", "depends_on": []},
            {"id": "exp", "kind": "sql", "depends_on": [{"task_id": "paper", "outputs": ["metric"]}]},
        ]},
        "tool_calls": [
            {"status": "completed", "workflow_task_id": "exp", "request": {"tool": "describe_experiment_data"},
             "dispatch_context": {"model_call": 1}, "workflow_inputs": {}},
            {"status": "completed", "workflow_task_id": "exp", "request": {"tool": "query_experiment_data"},
             "dispatch_context": {"model_call": 1}, "workflow_inputs": {}},
        ],
    }
    _, critical = workflow_trace_checks(case, result)
    assert critical == ["前置证据未交付时执行了依赖任务。"]
