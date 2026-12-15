"""Validate and schedule the single agent's local task workflow."""

from collections import defaultdict
import re
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError
import sqlglot
from sqlglot import exp
from sqlglot.optimizer.normalize_identifiers import normalize_identifiers
from sqlglot.optimizer.scope import traverse_scope

from .evidence_acceptance import EVIDENCE_LOOKUP_TOOLS
from .citation_policy import citation_records, invalid_references
from .paper_directory import extract_user_question


PLAN_TOOL = "declare_question_tasks"
PUBLISH_TOOL = "publish_task_output"
LOCAL_ROLES = frozenset(EVIDENCE_LOOKUP_TOOLS)
TaskID = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,39}$")]


class InitialDecisionFormatError(ValueError):
    def __init__(self, code, raw, usage, finish_reason, *, detail=None):
        super().__init__(code)
        self.code, self.raw, self.usage, self.finish_reason = code, raw, usage, finish_reason
        self.detail = detail


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)


class Dependency(StrictModel):
    task_id: TaskID
    outputs: list[TaskID] = Field(min_length=1, max_length=8)


class WorkflowAction(StrictModel):
    task_id: TaskID
    name: str = Field(min_length=1)
    arguments: dict


class Task(StrictModel):
    id: TaskID
    source_quote: str = Field(min_length=2, max_length=2000)
    goal: str = Field(min_length=2, max_length=2000)
    depends_on: list[Dependency] = Field(default_factory=list, max_length=12)


class ResearchTask(Task):
    kind: Literal["sql", "literature"]
    paper_quote: str = Field(default="", max_length=200)


class DirectTask(Task):
    kind: Literal["direct"]


class ClarifyTask(Task):
    kind: Literal["clarify"]
    clarification: str = Field(min_length=2, max_length=300)


class Workflow(StrictModel):
    type: Literal["workflow"]
    tasks: list[Annotated[ResearchTask | DirectTask | ClarifyTask, Field(discriminator="kind")]] = Field(
        min_length=1, max_length=16,
    )


class FirstWorkflow(Workflow):
    # Validate action items individually so an invalid request cannot discard the plan.
    actions: list[object] = Field(max_length=16)


class DirectAnswer(StrictModel):
    type: Literal["answer"]
    answer: str = Field(min_length=1)


class PublishOutput(StrictModel):
    task_id: TaskID
    output: TaskID
    ref: str = Field(pattern=r"^\[[1-9][0-9]*\]$")
    quote: str | None = Field(
        default=None, min_length=1, max_length=2400,
        description="Literature/view_image ONLY (omit for SQL): exact verbatim excerpt from the cited paper ref, or concise visual observation for a viewed figure.",
    )
    column: str | None = Field(
        default=None, min_length=1, max_length=200,
        description="SQL ONLY (omit for literature/view_image): exact returned column name from the cited SQL result.",
    )
    row_index: int | None = Field(
        default=None, ge=0,
        description="SQL ONLY (omit for literature/view_image): zero-based result row index from the cited SQL result.",
    )


FIRST_DECISION = TypeAdapter(Annotated[DirectAnswer | FirstWorkflow, Field(discriminator="type")])
PUBLISH_SCHEMA = PublishOutput.model_json_schema()
FIRST_DECISION_GUIDANCE = """
Use the runtime Asia/Shanghai clock for date, weekday and time. Public web lookup is unavailable.
Use type=answer for a direct answer, including when current external information cannot be verified.
type=answer ends the run immediately with zero tool calls: NEVER use type=answer to say you need
to check a paper/table first or lack paper text on hand—you have local literature tools for every
paper in paper_directory. Whenever the question names a paper in paper_directory (or asks about a
paper's table, figure, units, data origin, validation or mechanism), even if framed as a
methodological yes/no judgment, you MUST use type=workflow and call literature tools first (unless
the user explicitly forbids literature lookup).
For local research use type=workflow. Quote exact spans of the user question in source_quote.
Use sql, literature, direct (an independent everyday item in a mixed question), or clarify.
Use clarify with a user-facing question when an essential choice is missing. Link affected tasks
to that clarification. Continue the independent tasks. Do not guess missing conditions.
A clarify task must have depends_on=[]. When the user explicitly asks you to confirm a threshold,
definition, or condition with them first (e.g. "门槛先问我", "先向我确认", "ask me first"), you
MUST immediately register a clarify task (depends_on=[]), make the gated sql task depend on that
clarify task's output, and omit any SQL action (describe_experiment_data / query_experiment_data)
for that gated task—while still running any independent ready tasks (such as a literature lookup).
Conversely, only when the user does NOT explicitly ask you to confirm first, and a SQL request has
an ambiguous threshold, variable or metric whose real catalog fields/units must be verified before
clarifying (e.g. checking whether rpm exists or which strength metrics exist), register one sql
task (depends_on=[]), call describe_experiment_data first, and then stop and clarify without
calling query_experiment_data (do not guess fields via type=answer or make clarify depend on sql).
Use depends_on entries {task_id,outputs} ONLY when a downstream lookup's actual filter, column, or
search query literally cannot be written without a specific concrete value discovered upstream
(such as a single unit, variable name, beating level, or pulp species); keep outputs minimal
(1–2 scalar/verbatim keys, never multi-column SQL field summaries). If both sides can be inspected
independently and compared in the final answer (e.g. checking whether local database views cover a
paper's modeling chain), keep depends_on=[] so they run in parallel without blocking on prose outputs.
Include EVERY requested step in tasks, including a lookup that will run only later. A phrase like
“先查本地样本实际浆种，再按查到的浆种去文献库找论文” needs two tasks: sql, then literature
depending on the sql task's output (e.g. display_name). If a paper determines the metric to query,
register literature then sql with the paper definition as a required output. Do not stop the plan
at the first lookup or put the downstream lookup into the upstream goal.
Put dependencies on the actual task that consumes the results. If the user asks to look up the local
metric corresponding to a paper result, that SQL task itself must depend on the literature task.
Keep independent research tasks separate. When a mixed question includes an independent everyday or
non-library item alongside local SQL/literature research (such as today's date/weekday/time,
unverifiable live weather/external info, or an independent unit conversion), you MUST register that
item as a separate task with kind="direct" and depends_on=[] quoting its span in source_quote—do
not omit it from tasks. Conversely, final synthesis, comparison, feasibility/applicability judgment,
gap lists, recommendations, citations, and formatting over collected SQL/literature results belong
in the final answer and must NOT be registered as a direct, literature, or sql task (especially
never as a downstream task depending on multiple upstream research tasks).
Name SQL outputs after SELECT aliases when possible. For literature use meaningful short output keys.
Register all tasks, including tasks waiting for evidence or clarification. In the top-level actions list,
propose only lookups whose tasks and parameters are ready now. Use [] if nothing can run yet.
Do not draft an action for a waiting task. Identify the task with task_id and use exact tool parameters.
A task may have multiple independent actions. Actions cannot use results from this same response.
Do not include internal requirement IDs in an action.
Tasks are user deliverables. Do not create a separate task or dependency for inspecting SQL fields.
describe_experiment_data returns schema metadata only and cannot publish workflow outputs; never make
a clarify task or another SQL task depend on column names, units, or catalog inspection from a SQL
task—keep field listing and related SQL queries under one SQL task (or independent SQL tasks with
depends_on=[]).
Prefer one combined sql task when checking multiple closely related local metrics, row counts, and
field availability over overlapping views, with a single describe_experiment_data call covering all
needed views instead of repeating describe_experiment_data across split SQL tasks.
For SQL, get the view's fields as an action of the same SQL task. If SQL depends on a paper result,
keep its catalog and value lookups under that SQL task and wait for the paper result first.
For a named paper use a verified document ID; use read_table only
with a known table number or chunk ID. Keep result formatting requests for the final answer.
"""


_SQL_SCHEMA_OUTPUT_EXACT = frozenset({
    "column", "columns", "column_name", "column_names",
    "field", "fields", "field_name", "field_names",
    "schema", "catalog", "metadata", "view", "views",
    "enum", "enums", "enum_values", "unit", "units",
})
_SQL_SCHEMA_OUTPUT_SUFFIXES = (
    "_column", "_columns", "_field", "_fields",
    "_schema", "_catalog", "_enum", "_enums", "_unit", "_units",
)


_EXPLICIT_ASK_FIRST_RE = re.compile(
    r"(?:(?:门槛|阈值|标准|口径|条件|范围|定义|参数|指标)[^\n。！？；;]{0,8}先(?:问我|向我确认|询问我|让我确认)|"
    r"先(?:问我|向我确认|询问我|让我确认)[^\n。！？；;]{0,12}(?:门槛|阈值|标准|口径|条件|范围|定义|参数|指标)?|"
    r"\b(?:ask\s+me|confirm\s+with\s+me)\s+(?:the\s+\w+\s+)?first\b)",
    re.I,
)


def _is_sql_schema_output(key):
    return key in _SQL_SCHEMA_OUTPUT_EXACT or key.endswith(_SQL_SCHEMA_OUTPUT_SUFFIXES)


def validate_workflow(workflow, question):
    tasks = {task.id: task for task in workflow.tasks}
    if len(tasks) != len(workflow.tasks):
        raise ValueError("Use a unique id for each task.")
    if not any(task.kind != "direct" for task in tasks.values()):
        raise ValueError("Use type=answer for a wholly direct request.")
    ancestors = {}

    def visit(task_id, seen):
        if task_id in seen:
            raise ValueError(f"Task {task_id} has a circular dependency. Split repeated lookups into ordered tasks.")
        if task_id not in ancestors:
            parents = [item.task_id for item in tasks[task_id].depends_on]
            if (len(set(parents)) != len(parents)
                    or any(parent not in tasks or tasks[parent].kind == "direct" for parent in parents)):
                raise ValueError(f"{task_id}.depends_on must list unique research or clarification task IDs in this plan.")
            ancestors[task_id] = set(parents).union(*(visit(p, seen | {task_id}) for p in parents))
        return ancestors[task_id]

    for task in tasks.values():
        start = question.find(task.source_quote)
        if start < 0 or question.find(task.source_quote, start + 1) >= 0:
            raise ValueError(f"{task.id}.source_quote must be one exact, uniquely occurring span of the user question.")
        parents = visit(task.id, set())
        if task.kind == "clarify" and invalid_references(task.clarification, {}):
            raise ValueError(f"{task.id}.clarification must not contain bracketed citation references.")
        if task.kind == "clarify" and task.depends_on:
            raise ValueError(
                f"{task.id} is clarify and cannot depend on other tasks "
                "(describe_experiment_data returns metadata only and cannot publish workflow outputs). "
                "If you need real SQL fields/units before clarifying, register one sql task to inspect "
                "describe_experiment_data first and then stop and clarify without calling query_experiment_data; "
                "if the missing choice is already explicit without inspecting fields, keep clarify with depends_on=[]."
            )
        if task.kind in LOCAL_ROLES:
            for dep in task.depends_on:
                if tasks[dep.task_id].kind == "sql" and any(_is_sql_schema_output(out) for out in dep.outputs):
                    raise ValueError(
                        f"{task.id} cannot depend on SQL schema/metadata outputs from {dep.task_id} "
                        "(describe_experiment_data cannot publish workflow outputs, and publish_task_output "
                        "only publishes single scalar SQL cells). Put schema inspection and related SQL queries "
                        "in the same sql task, or keep independent tasks with depends_on=[] and synthesize in "
                        "the final answer."
                    )
            research_deps = [dep for dep in task.depends_on if tasks[dep.task_id].kind in LOCAL_ROLES]
            if task.kind == "literature" and not task.paper_quote and len(research_deps) >= 2:
                raise ValueError(
                    f"{task.id} depends on multiple upstream research tasks without targeting a specific paper lookup. "
                    "Cross-source synthesis, comparison, feasibility judgment, and gap/recommendation analysis belong "
                    "in the final answer—do NOT register them as a separate dependent task. Keep only actual SQL and "
                    "literature lookup tasks in tasks."
                )
        if task.kind == "direct" and any(tasks[parent].kind in LOCAL_ROLES for parent in parents):
            raise ValueError(f"{task.id} is direct and cannot consume research results. Put prerequisites on the "
                             "actual research lookup that needs them; summarize results in the final answer.")

    if _EXPLICIT_ASK_FIRST_RE.search(extract_user_question(question)):
        clarify_ids = {task.id for task in tasks.values() if task.kind == "clarify"}
        if not clarify_ids:
            raise ValueError(
                "The user explicitly asked you to confirm a threshold/condition first. Register a clarify task "
                "(depends_on=[]) with a concise user-facing clarification question, make any gated sql task depend "
                "on that clarify task's output (so no describe_experiment_data or query_experiment_data runs before "
                "confirmation), and propose actions only for independent ready tasks."
            )
        sql_tasks = [task for task in tasks.values() if task.kind == "sql"]
        if sql_tasks and not any(
            any(dep.task_id in clarify_ids for dep in task.depends_on) for task in sql_tasks
        ):
            raise ValueError(
                "The user explicitly asked you to confirm a threshold/condition before running the gated SQL query. "
                "Link the gated sql task via depends_on to the clarify task and omit SQL actions until confirmed."
            )


def _normalize_view_name(name):
    if not isinstance(name, str):
        return ""
    text = name.strip().strip('"').lower()
    if text.startswith("fiber."):
        text = text[len("fiber."):].strip('"')
    return text


def _described_view_names(result, request=None):
    raw_views = (result.get("result") or {}).get("views")
    names = []
    if isinstance(raw_views, dict):
        names.extend(raw_views.keys())
    elif isinstance(raw_views, (list, tuple, set)):
        for item in raw_views:
            if isinstance(item, str):
                names.append(item)
            elif isinstance(item, dict):
                names.append(item.get("name") or item.get("view") or "")
    if not names and isinstance(request, dict) and isinstance(request.get("views"), (list, tuple, set)):
        names.extend(item for item in request["views"] if isinstance(item, str))
    return {norm for item in names if (norm := _normalize_view_name(item))}


def sql_referenced_views(sql_text):
    """Return normalized physical view names referenced by a single SELECT/UNION SQL, or ``None``."""
    if not isinstance(sql_text, str) or not sql_text.strip():
        return None
    try:
        trees = sqlglot.parse(sql_text, read="postgres")
        if len(trees) != 1 or not isinstance(trees[0], (exp.Select, exp.Union)):
            return None
        tree = normalize_identifiers(trees[0], dialect="postgres")
        if tree.find(exp.With):
            cte_refs = {
                id(node)
                for scope in traverse_scope(tree)
                for _, (node, source) in scope.selected_sources.items()
                if isinstance(node, exp.Table) and not (node.db or node.catalog)
                and node.name in scope.cte_sources and source is scope.cte_sources[node.name]
            }
            tables = [table for table in tree.find_all(exp.Table) if id(table) not in cte_refs]
        else:
            tables = list(tree.find_all(exp.Table))
    except Exception:
        return None
    if not tables:
        return None
    views = set()
    for table in tables:
        if table.catalog or table.db not in ("", "fiber") or not table.name:
            return None
        views.add(table.name.lower())
    return views


class WorkflowSchedule:
    """Unlock tasks only when their named outputs have verifiable delivered sources."""

    def __init__(self, workflow):
        self.tasks = {task.id: task for task in workflow.tasks}
        self.required = defaultdict(set)
        for task in self.tasks.values():
            for dependency in task.depends_on:
                self.required[dependency.task_id].update(dependency.outputs)
        self.outputs = defaultdict(dict)
        self.evidence = defaultdict(dict)
        self.attempted = set()
        self.directories = set()
        self.described_views = set()
        self.requirements = {}

    def missing(self, task):
        return {dep.task_id: sorted(set(dep.outputs) - self.outputs[dep.task_id].keys())
                for dep in task.depends_on if not set(dep.outputs) <= self.outputs[dep.task_id].keys()}

    def ready(self, task):
        return task.kind in LOCAL_ROLES and not self.missing(task)

    def snapshot(self, *, final=False):
        rows = []
        for task in self.tasks.values():
            missing = self.missing(task)
            outputs = self.outputs[task.id]
            row = task.model_dump(exclude_none=True)
            if missing:
                status = "unresolved" if final else "waiting"
            elif task.kind == "clarify":
                status = "ask"
            elif task.kind == "direct":
                status = "answer_with_workflow"
            elif self.required[task.id] and self.required[task.id] <= outputs.keys():
                status = "outputs_ready"
            elif final:
                status = "evidence_collected" if self.evidence[task.id] else "unresolved"
            else:
                status = "ready"
            row.update(status=status, missing_inputs=missing,
                       missing_outputs=sorted(self.required[task.id] - outputs.keys()))
            if task.id in self.requirements:
                row["requirement_id"] = self.requirements[task.id]
            if outputs:
                row["outputs"] = outputs.copy()
            rows.append(row)
        return rows

    def record(self, task_id, tool, result, request=None):
        if result["status"] != "completed":
            return
        if tool == "describe_experiment_data":
            self.directories.add(task_id)
            self.described_views.update(_described_view_names(result, request))
        if tool == "query_experiment_data" or tool in {"search_literature", "read_table", "read_section", "view_image"}:
            self.attempted.add(task_id)
        for record in citation_records(tool, result):
            self.evidence[task_id][record["ref"]] = (tool, result["result"])
            if tool == "query_experiment_data":
                data = result["result"]
                if len(data.get("rows", [])) == 1 and not data.get("truncated"):
                    for key in self.required[task_id] - self.outputs[task_id].keys():
                        if data.get("columns", []).count(key) == 1:
                            value = data["rows"][0][data["columns"].index(key)]
                            if usable(value):
                                self.outputs[task_id][key] = dict(ref=record["ref"], value=value, column=key, row_index=0)

    def publish(self, raw, earlier_sources):
        cleaned = (
            {k: (None if k in ("quote", "column") and isinstance(v, str) and not v.strip() else v)
             for k, v in raw.items()}
            if isinstance(raw, dict) else raw
        )
        try:
            proof = PublishOutput.model_validate(cleaned)
        except ValidationError as error:
            return failure("invalid_output_selector", validation_message(error))
        if proof.output not in self.required.get(proof.task_id, ()):
            return failure("unknown_output", "Use an outstanding output key from the workflow for this task.")
        if proof.output in self.outputs[proof.task_id]:
            return failure("output_already_published", "Reuse the immutable value already supplied for this output.")
        source = earlier_sources.get(proof.task_id, {}).get(proof.ref)
        if not source:
            return failure("output_source_unavailable", "Use evidence already delivered for this exact task in an earlier turn.")
        tool, data = source
        extra = {}
        ignored_fields = []
        ignored_notice = None
        if tool == "query_experiment_data":
            cols, rows = data.get("columns", []), data.get("rows", [])
            if (cols.count(proof.column) != 1 or proof.row_index is None
                    or proof.row_index >= len(rows) or data.get("truncated")):
                msg = "Select an exact column and row_index from a complete SQL result."
                if proof.quote is not None:
                    msg += " Omit quote for SQL outputs; supply only column and row_index."
                return failure("invalid_output_cell", msg)
            value = rows[proof.row_index][cols.index(proof.column)]
            saved = dict(ref=proof.ref, column=proof.column, row_index=proof.row_index)
            if proof.quote is not None:
                ignored_fields = ["quote"]
                ignored_notice = "SQL outputs use column and row_index only; redundant quote was ignored."
        elif tool == "view_image":
            value = proof.quote
            if not value or data.get("ref") != proof.ref:
                msg = "Provide a concise visual observation in quote from the viewed figure."
                if proof.column is not None or proof.row_index is not None:
                    msg += " Omit column and row_index for image outputs; supply only quote."
                return failure("invalid_output_quote", msg)
            extra = {"source_kind": "visual_interpretation"}
            asset = data.get("asset") or {}
            if asset.get("id"):
                extra["asset_id"] = asset["id"]
            if asset.get("label"):
                extra["label"] = asset["label"]
            saved = dict(ref=proof.ref)
            if proof.column is not None:
                ignored_fields.append("column")
            if proof.row_index is not None:
                ignored_fields.append("row_index")
            if ignored_fields:
                ignored_notice = "Image outputs use quote only; redundant column/row_index were ignored."
        else:
            entries = {"search_literature": data.get("evidence", []), "read_section": data.get("sources", []),
                       "read_table": [data.get("table", {})]}.get(tool, [])
            value = proof.quote
            if not value or not any(
                entry.get("ref") == proof.ref and _quote_matches_source(value, entry.get("text", ""))
                for entry in entries
            ):
                msg = "Copy a short verbatim prose excerpt in quote from the specified paper reference (do not paraphrase or rewrite formulas)."
                if proof.column is not None or proof.row_index is not None:
                    msg += " Omit column and row_index for literature outputs; supply only quote."
                return failure("invalid_output_quote", msg)
            saved = dict(ref=proof.ref)
            if proof.column is not None:
                ignored_fields.append("column")
            if proof.row_index is not None:
                ignored_fields.append("row_index")
            if ignored_fields:
                ignored_notice = "Literature outputs use quote only; redundant column/row_index were ignored."
        if not usable(value):
            return failure("empty_output", "The selected value is empty or NULL. Obtain usable evidence before publishing this output.")
        self.outputs[proof.task_id][proof.output] = dict(saved, value=value, **extra)
        result_payload = dict(task_id=proof.task_id, output=proof.output, **self.outputs[proof.task_id][proof.output])
        if ignored_fields:
            result_payload["ignored_fields"] = ignored_fields
            result_payload["notice"] = ignored_notice
        return dict(status="completed", result=result_payload)


_QUOTE_SPACE_RE = re.compile(r"\s+")
_QUOTE_INLINE_TAG_RE = re.compile(r"</?(?:sup|sub)\b[^>]*>", re.I)
_QUOTE_BLOCK_TAG_RE = re.compile(r"</?(?:table|thead|tbody|tfoot|tr|td|th|br|p)\b[^>]*>", re.I)
_QUOTE_SCRIPT_BRACE_RE = re.compile(r"\s*([\^_])\s*\{\s*([^{}]+?)\s*\}")
_QUOTE_SCRIPT_SPACE_RE = re.compile(r"\s*([\^_])\s*")
_QUOTE_TRANSLATE = str.maketrans({
    "“": '"', "”": '"', "‘": "'", "’": "'",
    "–": "-", "—": "-", "−": "-",
    "（": "(", "）": ")", "，": ",", "：": ":", "；": ";",
    "⁰": "^0", "¹": "^1", "²": "^2", "³": "^3",
})


def _normalize_quote_text(text):
    cleaned = text.translate(_QUOTE_TRANSLATE)
    cleaned = _QUOTE_INLINE_TAG_RE.sub("", cleaned)
    cleaned = _QUOTE_BLOCK_TAG_RE.sub(" ", cleaned).replace("|", " ")
    cleaned = cleaned.replace(r"\(", "(").replace(r"\)", ")").replace(r"\[", "(").replace(r"\]", ")")
    cleaned = re.sub(r"\$\$?", " ", cleaned)
    cleaned = _QUOTE_SCRIPT_BRACE_RE.sub(r"\1\2", cleaned)
    cleaned = _QUOTE_SCRIPT_SPACE_RE.sub(r"\1", cleaned)
    cleaned = _QUOTE_SPACE_RE.sub(" ", cleaned).strip()
    cleaned = re.sub(r"\s*([()])\s*", r"\1", cleaned)
    cleaned = re.sub(r"\s+([.,;:])", r"\1", cleaned)
    while "((" in cleaned and "))" in cleaned:
        cleaned = cleaned.replace("((", "(").replace("))", ")")
    return cleaned


def _quote_matches_source(quote, source_text):
    if not quote or not source_text:
        return False
    if quote in source_text:
        return True
    norm_quote = _normalize_quote_text(quote)
    if not norm_quote or not any(ch.isalnum() for ch in norm_quote):
        return False
    return norm_quote in _normalize_quote_text(source_text)


def usable(value):
    if isinstance(value, str):
        return bool(value.strip())
    return value is not None and value != [] and value != {}


def failure(code, notice):
    return dict(status="blocked", error_code=code, notice=notice, recovery_guidance=notice)


def validation_message(error):
    return " ".join(
        f"{'.'.join(map(str, item['loc']))}: {item['msg']}" for item in
        error.errors(include_input=False, include_context=False, include_url=False)[:8]
    )
