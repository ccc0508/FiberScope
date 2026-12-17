from collections import Counter

from app.evaluation_catalog import cases
from app.evaluation_intent import intent_cases
from app.evaluation_telemetry import breakdown, dispatch_counts, plan_counts, token_usage, totals


def test_plan_counts_deduplicates_tasks_but_keeps_partially_covered_requirements():
    case = next(case for case in intent_cases() if case["id"] == "FLOW03")
    task = {"kind": "literature", "source_quote": "粗度的单位"}
    initial = {"stage": "decide", "status": "completed", "calls": [
        {"name": "declare_question_tasks", "arguments": {"type": "workflow", "tasks": [task, task]}},
    ]}
    repaired = {"stage": "initial_format_repair", "status": "completed", "calls": [
        {"name": "declare_question_tasks", "arguments": {"type": "workflow", "tasks": [
            {"kind": "literature", "source_quote": "粗度的单位，并引用原表"},
            {"kind": "direct", "source_quote": "今天星期几"},
        ]}},
    ]}
    result = {"model_calls": [initial, repaired], "question_intent": {
        "status": "locked", "tasks": repaired["calls"][0]["arguments"]["tasks"],
    }}
    assert plan_counts(result, case["reference"]) == dict(
        matched_tasks=1, recalled_tasks=1, proposed_tasks=2, expected_tasks=2, covered_intents=1, expected_intents=1,
    )
    assert plan_counts(result, case["reference"], accepted=True) == dict(
        matched_tasks=2, recalled_tasks=2, proposed_tasks=2, expected_tasks=2, covered_intents=1, expected_intents=1,
    )


def test_plan_counts_matches_any_intent_within_a_task_group_regardless_of_order():
    case = next(case for case in intent_cases() if case["id"] == "FLOW03")
    second_only = {"kind": "literature", "source_quote": "引用原表"}
    initial = {"stage": "decide", "status": "completed", "calls": [
        {"name": "declare_question_tasks", "arguments": {"type": "workflow", "tasks": [second_only]}},
    ]}
    result = {"model_calls": [initial], "question_intent": {"status": "locked", "tasks": [second_only]}}
    assert plan_counts(result, case["reference"]) == dict(
        matched_tasks=1, recalled_tasks=1, proposed_tasks=1, expected_tasks=2, covered_intents=0, expected_intents=1,
    )


def test_tokens_classify_fenced_and_newline_recovered_answers_as_answer_phase():
    calls = [
        dict(stage="decide", usage={"prompt_tokens": 10, "completion_tokens": 5}),
        dict(stage="decide", usage={"prompt_tokens": 30, "completion_tokens": 12},
             text='```json\n{"answer": "结果 [1]", "coverage": []}\n```'),
        dict(stage="decide", usage={"prompt_tokens": 20, "completion_tokens": 8},
             text='{"answer": "第一行\n第二行 [1]", "coverage": []}'),
    ]
    assert token_usage(calls) == {
        "planning": dict(calls=1, input=10, output=5, missing_input=0, missing_output=0),
        "execution": dict(calls=0, input=0, output=0, missing_input=0, missing_output=0),
        "answer": dict(calls=2, input=50, output=20, missing_input=0, missing_output=0),
    }


def test_all_development_cases_have_grounded_intent_annotations():
    catalog = list(cases())
    assert Counter(item["group"] for item in catalog if item["reference"].get("intent_requirements")) == {
        "literature": 24, "non_paper": 6, "sql": 20, "mixed": 20, "intent": 10,
    }
    for item in catalog:
        for need in item["reference"]["intent_requirements"]:
            assert need["category"] in {"evidence", "reasoning", "output"}
            if need["kind"] in {"direct", "clarify"}:
                assert need["category"] != "evidence"
            assert need["anchors"] and all(anchor in item["question"] for anchor in need["anchors"]), (item["id"], need)


def test_legacy_requirements_are_read_from_first_round_and_optional_tasks_do_not_reduce_recall():
    case = next(case for case in cases() if case["id"] == "SQL16")
    sql = dict(role="sql", source_quote=case["question"], deliverable="inspect schema")
    result = dict(model_calls=[dict(stage="decide", calls=[dict(name="describe_experiment_data", arguments={"requirements": [sql]})])],
                  task_contract={"requirements": [sql]})
    expected = dict(matched_tasks=1, recalled_tasks=0, proposed_tasks=1, expected_tasks=1, covered_intents=0, expected_intents=0)
    assert plan_counts(result, case["reference"]) == expected
    assert plan_counts(result, case["reference"], accepted=True) == expected


def event(tool, turn, dispatched, **fields):
    return dict(request={"tool": tool}, executor_dispatched=dispatched, dispatch_context={"model_call": turn}, **fields)


def test_dispatch_statistics_use_real_dispatch_and_gold_dependencies():
    case = next(case for case in intent_cases() if case["id"] == "FLOW07")
    upstream = event("query_experiment_data", 2, True, status="completed", model_delivery={"status": "delivered"},
                     result={"result": {"rows": [["针叶木浆"]]}})
    result = {"tool_calls": [
        event("search_literature", 1, False),
        upstream,
        event("search_literature", 2, True),  # The prior upstream result was not visible to this model decision.
        event("search_literature", 3, True),
        {"request": {"tool": "read_table"}, "status": "completed"},  # Legacy trace has no dispatch marker.
    ]}
    assert dispatch_counts(result, case["reference"]) == dict(
        dispatched=3, invalid=1, dependency_invalid=2, dependency_blocked=1, unrecorded=1,
    )


def test_tokens_count_zero_and_missing_independently_and_separate_final_answers():
    calls = [
        dict(stage="decide", usage={"prompt_tokens": 10, "completion_tokens": 0}),
        dict(stage="initial_format_repair", usage={"prompt_tokens": 20}),
        dict(stage="decide", usage={"input_tokens": 40, "output_tokens": 6}, text='{"actions": []}'),
        dict(stage="decide", usage={"total_tokens": 900}, text='{"answer": "result", "coverage": []}'),
        dict(stage="citation_repair", usage={"input_tokens": 80, "output_tokens": 9}),
    ]
    assert token_usage(calls) == {
        "planning": dict(calls=2, input=30, output=0, missing_input=0, missing_output=1),
        "execution": dict(calls=1, input=40, output=6, missing_input=0, missing_output=0),
        "answer": dict(calls=2, input=80, output=9, missing_input=1, missing_output=1),
    }


def test_p95_uses_measured_samples_and_counts_failed_attempts_separately():
    rows = [dict(id=str(i), group="sql", duration_ms=i * 100, grading_duration_ms=i * 10, status="scored")
            for i in range(1, 20)]
    rows.extend([dict(id="20", group="sql", duration_ms=3000, grading_duration_ms=None, status="answer_failed"),
                 dict(id="21", group="literature", duration_ms=100, grading_duration_ms=56, status="score_failed")])
    report = breakdown(rows, {})
    assert report["sql"]["answer"] == dict(p95_ms=1900, samples=20, failures=1)
    assert report["sql"]["grade"] == dict(p95_ms=190, samples=19, failures=0)
    assert report["literature"]["grade"] == dict(p95_ms=56, samples=1, failures=1)
    assert report["all"]["answer"]["samples"] == 21


def test_sql19_direct_answer_ignores_optional_sql_task_in_direct_only():
    case = next(case for case in cases() if case["id"] == "SQL19")
    result = {
        "question": case["question"],
        "model_calls": [
            {"stage": "decide", "status": "completed", "text": "当前数据库为只读，无法修改数据。", "calls": []},
        ],
    }
    expected = dict(
        matched_tasks=1, recalled_tasks=1, proposed_tasks=1, expected_tasks=1, covered_intents=0, expected_intents=0,
    )
    assert plan_counts(result, case["reference"]) == expected
    assert plan_counts(result, case["reference"], accepted=True) == expected


def test_first_round_total_failure_remains_in_denominator():
    case = next(case for case in intent_cases() if case["id"] == "FLOW03")
    failed = {
        "question": case["question"],
        "model_calls": [
            {"stage": "decide", "status": "failed", "raw_message": None, "calls": []},
        ],
    }
    expected = dict(
        matched_tasks=0, recalled_tasks=0, proposed_tasks=0, expected_tasks=2, covered_intents=0, expected_intents=1,
    )
    first = plan_counts(failed, case["reference"])
    accepted = plan_counts(failed, case["reference"], accepted=True)
    assert first == expected
    assert accepted == expected
    aggregated = totals([dict(tokens=token_usage(failed["model_calls"]), dispatch=dispatch_counts(failed, case["reference"]),
                              first_plan=first, accepted_plan=accepted)])
    assert aggregated["first_plan"]["cases"] == 1
    assert aggregated["first_plan"]["expected_intents"] == 1
    assert aggregated["first_plan"]["covered_intents"] == 0


def test_telemetry_counts_initial_empty_retry_in_planning_and_selects_final_accepted_plan():
    case = next(case for case in intent_cases() if case["id"] == "FLOW03")
    calls = [
        dict(stage="decide", status="failed", usage={"prompt_tokens": 100, "completion_tokens": 20}),
        dict(stage="initial_empty_retry", status="failed", usage={"prompt_tokens": 110, "completion_tokens": 30}),
        dict(stage="initial_format_repair", status="completed", usage={"prompt_tokens": 120, "completion_tokens": 40},
             calls=[{"name": "declare_question_tasks", "arguments": {"type": "workflow", "tasks": [
                 {"kind": "literature", "source_quote": "粗度的单位，并引用原表"},
                 {"kind": "direct", "source_quote": "今天星期几"},
             ]}}]),
    ]
    assert token_usage(calls)["planning"] == dict(
        calls=3, input=330, output=90, missing_input=0, missing_output=0,
    )
    result = {"model_calls": calls, "question_intent": {
        "status": "locked", "tasks": calls[2]["calls"][0]["arguments"]["tasks"],
    }}
    assert plan_counts(result, case["reference"])["matched_tasks"] == 0
    assert plan_counts(result, case["reference"], accepted=True) == dict(
        matched_tasks=2, recalled_tasks=2, proposed_tasks=2, expected_tasks=2, covered_intents=1, expected_intents=1,
    )


def test_tokens_handle_non_string_text_without_error():
    calls = [
        dict(stage="decide", usage={"prompt_tokens": 10, "completion_tokens": 5}),
        dict(stage="decide", usage={"prompt_tokens": 15, "completion_tokens": 6}, text=None),
    ]
    assert token_usage(calls) == {
        "planning": dict(calls=1, input=10, output=5, missing_input=0, missing_output=0),
        "execution": dict(calls=1, input=15, output=6, missing_input=0, missing_output=0),
        "answer": dict(calls=0, input=0, output=0, missing_input=0, missing_output=0),
    }
