"""Separate a workflow tool request from an explicit final submission."""

import json
import re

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
    nested_task_id = arguments.pop("task_id", action.task_id)
    if nested_task_id != action.task_id or arguments.pop("tool", action.name) != action.name:
        return rejected("Use task_id and name in the action itself. Put only tool parameters in arguments.")
    return dict(name=action.name, arguments=dict(arguments, task_id=action.task_id))


def _unique_keys(items):
    result = dict(items)
    if len(result) != len(items):
        raise ValueError("JSON fields must be unique.")
    return result


def _strip_json_fence(raw):
    text = raw.strip().lstrip("\ufeff").strip()
    wrapped = re.fullmatch(r"```(?:json)?[ \t]*\r?\n(.*?)\r?\n[ \t]*```", text, re.I | re.S)
    return wrapped[1].strip() if wrapped else text


def _loads_with_newline_recovery(body):
    try:
        return json.loads(body, object_pairs_hook=_unique_keys)
    except json.JSONDecodeError as error:
        if body[error.pos:error.pos + 1] in ("\r", "\n") and error.msg == "Invalid control character at":
            from .unified_research import _escape_json_string_newlines

            escaped, _ = _escape_json_string_newlines(body)
            return json.loads(escaped, object_pairs_hook=_unique_keys)
        raise


FOLLOWUP_ACTION_TYPES = frozenset({"workflow", "workflow_actions", "actions"})
LOCKED_PLAN_MESSAGE = (
    "The plan is already locked. Omit top-level tasks/plan and submit only "
    '{"actions": [{"task_id": "...", "name": "...", "arguments": {...}}]} '
    "(or native Function Calling), or finalize the answer."
)


def _is_single_action_payload(payload):
    keys = payload.keys()
    return (
        (keys == {"task_id", "name", "arguments"} or keys == {"name", "arguments"})
        and isinstance(payload.get("name"), str)
        and isinstance(payload.get("arguments"), dict)
    )


def workflow_tool_output(text, *, native=False):
    raw = text or ""
    body = _strip_json_fence(raw)
    try:
        payload = _loads_with_newline_recovery(body)
    except json.JSONDecodeError:
        if native:
            return [], None
        from .unified_research import extract_research_submission

        recovered, _ = extract_research_submission(raw)
        if (isinstance(recovered, dict) and recovered.get("plan") is None and "tasks" not in recovered
                and "actions" not in recovered
                and isinstance(recovered.get("answer"), str) and recovered["answer"].strip()):
            return [], None
        return [], "Use native Function Calling or one JSON object with top-level actions, or submit answer and coverage."
    except (ValueError, TypeError, RecursionError):
        return [], "Use native Function Calling or one JSON object with top-level actions, or submit answer and coverage."
    if not isinstance(payload, dict):
        if native:
            return [], None
        return [], "The decision must be a JSON object."
    has_nonempty_tasks = "tasks" in payload and not (isinstance(payload["tasks"], list) and not payload["tasks"])
    if payload.get("plan") is not None or has_nonempty_tasks:
        return [], LOCKED_PLAN_MESSAGE
    if "tasks" in payload and "actions" not in payload:
        return [], LOCKED_PLAN_MESSAGE
    if "actions" not in payload:
        if _is_single_action_payload(payload):
            if native:
                return [], "Submit either tool requests or an answer, using one tool-call channel."
            return [decode_workflow_action(payload, allow_nested_binding=True)], None
        if not native and isinstance(payload.get("answer"), str) and payload["answer"].strip():
            return [], None
        if native and not payload.get("answer"):
            return [], None
        if native:
            return [], "Submit either tool requests or an answer, using one tool-call channel."
        if "sql" in payload:
            return [], ("Missing tool name. Put the SQL and reason in query_experiment_data.arguments "
                        "and include the ready task_id.")
        return [], "Use native Function Calling, top-level actions, or answer for a final submission."
    if native or payload.get("answer"):
        return [], "Submit either tool requests or an answer, using one tool-call channel."
    actions = payload["actions"]
    if (payload.keys() - {"plan", "actions", "answer", "type", "tasks"}
            or payload.get("type", "workflow") not in FOLLOWUP_ACTION_TYPES
            or not isinstance(actions, list)
            or not 1 <= len(actions) <= 16 or payload.get("answer", "") != ""):
        return [], "Use a non-empty actions array of {task_id, name, arguments} objects with no additional fields."
    return [decode_workflow_action(item, allow_nested_binding=True) for item in actions], None
