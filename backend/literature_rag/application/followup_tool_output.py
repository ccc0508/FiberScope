"""Separate a workflow tool request from an explicit final submission."""

import json

from pydantic import ValidationError

from .question_intent import PLAN_TOOL, WorkflowAction, validation_message


def decode_workflow_action(item, *, allow_nested_binding=False):
    """Build the same name and arguments used by native function calls."""
    fields = item if isinstance(item, dict) else {}
    name = fields.get("name")
    task_id = fields.get("task_id")
    arguments = fields.get("arguments")
    if allow_nested_binding and fields.keys() == {"name", "arguments"} and isinstance(arguments, dict):
        arguments = arguments.copy()
        task_id = arguments.pop("task_id", None)
        item = dict(fields, task_id=task_id, arguments=arguments)

    def rejected(problem):
        return dict(name=name if isinstance(name, str) and name != PLAN_TOOL else "invalid_workflow_action",
                    arguments={"task_id": task_id} if isinstance(task_id, str) else {}, arguments_error=problem)

    try:
        action = WorkflowAction.model_validate(item)
    except ValidationError as error:
        return rejected("Provide one {task_id, name, arguments} action. " + validation_message(error))
    if action.name == PLAN_TOOL:
        return rejected("Task registration is handled by the runtime. Request an offered lookup instead.")
    arguments = action.arguments.copy()
    if "task_id" in arguments or arguments.pop("tool", action.name) != action.name:
        return rejected("Use task_id and name in the action itself. Put only tool parameters in arguments.")
    return dict(name=action.name, arguments=dict(arguments, task_id=action.task_id))


def _unique_keys(items):
    result = dict(items)
    if len(result) != len(items):
        raise ValueError("JSON fields must be unique.")
    return result


def workflow_tool_output(text, *, native=False):
    try:
        payload = json.loads(text, object_pairs_hook=_unique_keys)
    except (ValueError, TypeError, RecursionError):
        if native and not text.strip():
            return [], None
        return [], "Use native Function Calling or one JSON object with top-level actions, or submit answer and coverage."
    if not isinstance(payload, dict):
        return [], "The decision must be a JSON object."
    if payload.get("plan") is not None or "tasks" in payload:
        return [], "The plan is already locked. Submit actions for its ready tasks or finalize the answer."
    if "actions" not in payload:
        if not native and isinstance(payload.get("answer"), str) and payload["answer"].strip():
            return [], None
        if "sql" in payload:
            return [], ("Missing tool name. Put the SQL and reason in query_experiment_data.arguments "
                        "and include the ready task_id.")
        return [], "Use native Function Calling, top-level actions, or answer for a final submission."
    if native or payload.get("answer"):
        return [], "Submit either tool requests or an answer, using one tool-call channel."
    actions = payload["actions"]
    if (payload.keys() - {"plan", "actions", "answer", "type"} or payload.get("type", "workflow") != "workflow"
            or not isinstance(actions, list)
            or not 1 <= len(actions) <= 16 or payload.get("answer", "") != ""):
        return [], "Use a non-empty actions array of {task_id, name, arguments} objects with no additional fields."
    return [decode_workflow_action(item, allow_nested_binding=True) for item in actions], None
