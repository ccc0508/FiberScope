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
    elif (allow_nested_binding and "arguments" not in fields
          and isinstance(name, str) and isinstance(task_id, str)
          and (fields.keys() - {"task_id", "name", "tool"})):
        if "tool" not in fields or fields["tool"] == name:
            flat_args = {k: v for k, v in fields.items() if k not in ("task_id", "name", "tool")}
            item = dict(task_id=task_id, name=name, arguments=flat_args)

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
    result = {}
    for key, value in items:
        if key in result and (type(value) is not type(result[key]) or value != result[key]):
            raise ValueError("Conflicting JSON fields must be unique.")
        result[key] = value
    return result


_DSML_TAIL = re.compile(r"(?:\s*</?[|｜]+\s*DSML\s*[|｜]+[^>]*>)+\s*$", re.I)


def strip_dsml_tail(raw):
    """Strip leaked trailing DeepSeek DSML closing/markup tags after a JSON payload."""
    if not isinstance(raw, str):
        return raw
    return _DSML_TAIL.sub("", raw).strip()


def _strip_json_fence(raw):
    text = strip_dsml_tail(raw.strip().lstrip("\ufeff").strip())
    wrapped = re.fullmatch(r"```(?:json)?[ \t]*\r?\n(.*?)\r?\n[ \t]*```", text, re.I | re.S)
    return strip_dsml_tail(wrapped[1].strip()) if wrapped else text


def _extract_pure_action_list(payload):
    """Return list of raw action dicts if payload is a pure tool-action object, else None."""
    if not isinstance(payload, dict):
        return None
    has_nonempty_tasks = "tasks" in payload and not (isinstance(payload["tasks"], list) and not payload["tasks"])
    if payload.get("plan") is not None or has_nonempty_tasks or payload.get("answer"):
        return None
    has_actions = "actions" in payload
    has_singular = not has_actions and "action" in payload and isinstance(payload["action"], (list, dict))
    if not (has_actions or has_singular):
        return [payload] if _is_single_action_payload(payload) else None
    actions = (
        payload["actions"] if has_actions
        else ([payload["action"]] if isinstance(payload["action"], dict) else payload["action"])
    )
    allowed_keys = {"plan", "actions", "answer", "type", "tasks"} | ({"action"} if has_singular else set())
    if (payload.keys() - allowed_keys
            or payload.get("type", "workflow") not in FOLLOWUP_ACTION_TYPES
            or not isinstance(actions, list) or not actions
            or payload.get("answer", "") != ""):
        return None
    return actions


def _decode_concatenated_actions(body):
    """Merge back-to-back pure action JSON objects (e.g. {"actions":[...]}{"actions":[...]})."""
    decoder = json.JSONDecoder(object_pairs_hook=_unique_keys)
    pos = 0
    length = len(body)
    objects = []
    while pos < length:
        while pos < length and body[pos].isspace():
            pos += 1
        if pos >= length:
            break
        try:
            obj, end = decoder.raw_decode(body, pos)
        except (json.JSONDecodeError, ValueError, TypeError, RecursionError):
            return None
        objects.append(obj)
        pos = end
    if len(objects) < 2:
        return None
    merged = []
    for obj in objects:
        part = _extract_pure_action_list(obj)
        if not part:
            return None
        merged.extend(part)
    if not 1 <= len(merged) <= 16:
        return None
    return {"actions": merged}


def _loads_with_newline_recovery(body):
    try:
        return json.loads(body, object_pairs_hook=_unique_keys)
    except json.JSONDecodeError as error:
        if body[error.pos:error.pos + 1] in ("\r", "\n") and error.msg == "Invalid control character at":
            from .unified_research import _escape_json_string_newlines

            escaped, _ = _escape_json_string_newlines(body)
            return json.loads(escaped, object_pairs_hook=_unique_keys)
        if error.msg == "Extra data":
            merged = _decode_concatenated_actions(body)
            if merged is not None:
                return merged
        raise


FOLLOWUP_ACTION_TYPES = frozenset({"workflow", "workflow_actions", "actions"})
LOCKED_PLAN_MESSAGE = (
    "The plan is already locked. Omit top-level tasks/plan and submit only "
    '{"actions": [{"task_id": "...", "name": "...", "arguments": {...}}]} '
    "(or native Function Calling), or finalize the answer."
)


def _is_single_action_payload(payload):
    keys = payload.keys()
    if ((keys == {"task_id", "name", "arguments"} or keys == {"name", "arguments"})
            and isinstance(payload.get("name"), str)
            and isinstance(payload.get("arguments"), dict)):
        return True
    return (
        "arguments" not in payload and "actions" not in payload and "action" not in payload
        and "answer" not in payload and "tasks" not in payload and "plan" not in payload
        and isinstance(payload.get("task_id"), str) and isinstance(payload.get("name"), str)
        and bool(keys - {"task_id", "name", "tool"})
    )


def _json_syntax_hint(body, error):
    start = max(0, error.pos - 40)
    end = min(len(body), error.pos + 40)
    caret = error.pos - start
    excerpt = body[start:end]
    return (
        f"Invalid JSON ({error.msg} at line {error.lineno}, column {error.colno}; "
        f"near: {excerpt[:caret]}<<<HERE>>>{excerpt[caret:]}). "
        "Use native Function Calling or one JSON object with top-level actions, or submit answer and coverage."
    )


def workflow_tool_output(text, *, native=False):
    raw = text or ""
    body = _strip_json_fence(raw)
    try:
        payload = _loads_with_newline_recovery(body)
    except json.JSONDecodeError as error:
        if native:
            return [], None
        from .unified_research import extract_research_submission

        recovered, _ = extract_research_submission(raw)
        if (isinstance(recovered, dict) and recovered.get("plan") is None and "tasks" not in recovered
                and "actions" not in recovered
                and isinstance(recovered.get("answer"), str) and recovered["answer"].strip()):
            return [], None
        return [], _json_syntax_hint(body, error)
    except (ValueError, TypeError, RecursionError):
        return [], "Use native Function Calling or one JSON object with top-level actions, or submit answer and coverage."
    if not isinstance(payload, dict):
        if native:
            return [], None
        return [], "The decision must be a JSON object."
    has_nonempty_tasks = "tasks" in payload and not (isinstance(payload["tasks"], list) and not payload["tasks"])
    if payload.get("plan") is not None or has_nonempty_tasks:
        return [], LOCKED_PLAN_MESSAGE
    has_actions = "actions" in payload
    has_singular_action = (
        not has_actions and "action" in payload
        and isinstance(payload["action"], (list, dict))
    )
    if "tasks" in payload and not (has_actions or has_singular_action):
        return [], LOCKED_PLAN_MESSAGE
    if not (has_actions or has_singular_action):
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
    actions = (
        payload["actions"] if has_actions
        else ([payload["action"]] if isinstance(payload["action"], dict) else payload["action"])
    )
    allowed_keys = {"plan", "actions", "answer", "type", "tasks"} | ({"action"} if has_singular_action else set())
    if (payload.keys() - allowed_keys
            or payload.get("type", "workflow") not in FOLLOWUP_ACTION_TYPES
            or not isinstance(actions, list)
            or not 1 <= len(actions) <= 16 or payload.get("answer", "") != ""):
        return [], "Use a non-empty actions array of {task_id, name, arguments} objects with no additional fields."
    return [decode_workflow_action(item, allow_nested_binding=True) for item in actions], None
