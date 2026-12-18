"""Sanitized live progress projection from agent checkpoint state for SSE and polling."""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import re

from .catalog import INDICATORS, VIEWS

ROOT = Path(__file__).resolve().parents[2]
_VIEW_NAMES = {v.view for v in VIEWS.values()}
_FIELD_NAMES = ({i["key"] for i in INDICATORS} | {name for v in VIEWS.values() for name in (*v.order, *v.filters)}
                | {"beating_degree", "beating_degree_sr", "revolutions", "sample_id"})
_NUMBER = re.compile(r"(?:Fig(?:ure)?\.? *|图 *)?[Ss]?[0-9]{1,4}(?:[.][0-9]{1,3})?(?:[a-zA-Z]|\([a-zA-Z]\))?", re.I)
_TASK_STATUS = {
    "ready": "可执行", "waiting": "等待前置结果", "ask": "需要补充条件",
    "answer_with_workflow": "随结果一并回答", "outputs_ready": "前置结果已就绪",
    "evidence_collected": "已收集证据", "unresolved": "尚未解决",
}

_TASK_KIND_LABELS = {
    "sql": "实验数据",
    "literature": "文献检索",
    "direct": "直接作答",
    "clarify": "待澄清",
}


def _clip(text: object, limit: int = 140) -> str:
    if not isinstance(text, str):
        return ""
    cleaned = " ".join(text.split())
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: limit - 1].rstrip() + "…"


def _elapsed_from_iso(created_at: str | None) -> int | None:
    if not created_at:
        return None
    try:
        started = datetime.fromisoformat(created_at)
        if started.tzinfo is None:
            started = started.replace(tzinfo=timezone.utc)
        delta = (datetime.now(timezone.utc) - started).total_seconds()
        return max(0, int(delta * 1000))
    except ValueError:
        return None


def _items(value):
    return value if isinstance(value, list) else []


def _mapping(value):
    return value if isinstance(value, dict) else {}


def _paper_labels(state: dict) -> dict[str, str]:
    labels = {}
    for index, entry in enumerate(_items(state.get("paper_directory")), 1):
        entry = _mapping(entry)
        doc_id = entry.get("document_id")
        if not isinstance(doc_id, str) or not doc_id:
            continue
        # Use author/year labels from the catalog only. Never copy filenames or paths.
        label = entry.get("label")
        if isinstance(label, str) and re.fullmatch(r"[\w .、，,&·-]{1,64}[（(](?:19|20)\d{2}[a-z]?[）)]", label):
            labels[doc_id] = label
        else:
            labels[doc_id] = f"文献 {index}"
    return labels


def _views(value):
    names = []
    for v in _items(value):
        name = v.get("name") if isinstance(v, dict) else v
        if isinstance(name, str) and (view := name.removeprefix("fiber.")) in _VIEW_NAMES and view not in names:
            names.append(view)
    return names


def _number(value):
    text = str(value) if isinstance(value, (str, int)) else ""
    return text if _NUMBER.fullmatch(text) else ""


def _step_status(raw_status: object) -> str:
    if raw_status == "completed":
        return "completed"
    if raw_status in ("failed", "blocked"):
        return "blocked"
    return "running"


def _project_tool_step(index: int, call: dict, papers: dict[str, str]) -> dict | None:
    request = _mapping(call.get("request"))
    tool = request.get("tool")
    if not isinstance(tool, str) or not tool:
        return None
    status = _step_status(call.get("status"))
    result_outer = call.get("result") or {}
    result_data = result_outer.get("result") if isinstance(result_outer, dict) else None
    if not isinstance(result_data, dict):
        result_data = {}

    doc_id = request.get("document_id")
    paper_name = papers.get(doc_id, "") if isinstance(doc_id, str) else ""

    if tool == "describe_experiment_data":
        views = _views(result_data.get("views")) or _views(request.get("views"))
        label = "查看实验数据视图结构"
        if views:
            shown = ", ".join(views[:4]) + (" 等" if len(views) > 4 else "")
            detail = f"视图：{shown}"
        else:
            detail = "核对可用实验视图与字段单位"
        return dict(id=f"tool-{index}", kind="sql", status=status, label=label, detail=_clip(detail))

    if tool == "query_experiment_data":
        views = _views(result_data.get("views"))[:4]
        rows = result_data.get("rows")
        row_count = result_data.get("row_count")
        if not isinstance(row_count, int):
            row_count = len(rows) if isinstance(rows, list) else None
        cols = result_data.get("columns")
        if status == "completed" and isinstance(row_count, int):
            label = f"查询实验数据（返回 {row_count} 行）"
        elif status == "blocked":
            label = "调整实验数据查询条件"
        else:
            label = "正在查询实验数据"
        parts = []
        if views:
            parts.append("视图：" + ", ".join(views))
        fields = [c for c in _items(cols) if isinstance(c, str) and c in _FIELD_NAMES]
        if status == "completed" and fields:
            parts.append("字段：" + ", ".join(fields[:6]) + (" 等" if len(fields) > 6 else ""))
        detail = " · ".join(parts) if parts else "执行只读实验数据查询"
        return dict(id=f"tool-{index}", kind="sql", status=status, label=label, detail=_clip(detail))

    if tool == "search_literature":
        hits = result_data.get("evidence")
        target = f"：{paper_name}" if paper_name else ("（指定文献）" if doc_id else "（全库检索）")
        if status == "completed" and isinstance(hits, list):
            label = f"检索文献{target} · 命中 {len(hits)} 段"
        elif status == "blocked":
            label = f"文献检索已跳过{target}"
        else:
            label = f"检索文献{target}"
        detail = "检索指定论文的相关段落" if doc_id else "检索文献库中的相关段落"
        return dict(id=f"tool-{index}", kind="literature", status=status, label=label, detail=_clip(detail))

    if tool in ("read_table", "find_table"):
        table_no = _number(request.get("table_number") or request.get("table_id"))
        table_tag = f"Table {table_no}" if table_no else "目标表格"
        suffix = f" · {paper_name}" if paper_name else ""
        verb = "定位论文表格" if tool == "find_table" else "读取论文表格"
        label = f"{verb}：{table_tag}{suffix}" if table_no or tool == "read_table" else f"{verb}{suffix}"
        detail = f"核对{table_tag}的表头与数据行"
        return dict(id=f"tool-{index}", kind="literature", status=status, label=label, detail=detail)

    if tool in ("read_section", "list_sections"):
        suffix = f" · {paper_name}" if paper_name else ""
        label = ("查看论文章节目录" if tool == "list_sections" else "阅读论文原文段落") + suffix
        detail = "定位相关论文章节"
        return dict(id=f"tool-{index}", kind="literature", status=status, label=label, detail=detail)

    if tool in ("find_figure", "view_image"):
        suffix = f" · {paper_name}" if paper_name else ""
        fig = _number(request.get("figure_number") or request.get("label"))
        fig_tag = f" {fig}" if fig else ""
        label = ("定位论文图表" if tool == "find_figure" else "查看论文原图") + fig_tag + suffix
        detail = "核对原图与图注"
        return dict(id=f"tool-{index}", kind="literature", status=status, label=label, detail=detail)

    if tool == "list_papers":
        label = "核对文献库目录"
        detail = "检查当前入库论文列表与元数据"
        return dict(id=f"tool-{index}", kind="literature", status=status, label=label, detail=detail)

    if tool == "publish_task_output":
        label = "校核前置任务交付证据" if status == "blocked" else "传递前置证据给下游任务"
        detail = "核对前置查询结果与交付条件"
        return dict(id=f"tool-{index}", kind="workflow", status=status, label=label, detail=detail)

    if tool in ("calculate", "calculate_change", "convert_units"):
        label = "执行数值计算与单位换算"
        detail = "核对数值与单位换算"
        return dict(id=f"tool-{index}", kind="calc", status=status, label=label, detail=detail)

    return None


def _evidence_count(state: dict) -> int:
    validation = _mapping(state.get("citation_validation"))
    records = validation.get("available_records")
    if validation.get("status") != "pending" and isinstance(records, list):
        return len(_citable_refs(records))

    # A tool can finish before its result is delivered (or be withheld for budget).
    refs = set()
    for call in _items(state.get("tool_calls")):
        call = _mapping(call)
        if call.get("status") != "completed" or _mapping(call.get("model_delivery")).get("status") != "delivered":
            continue
        tool = _mapping(call.get("request")).get("tool")
        if tool == "publish_task_output":
            continue
        data = _mapping(_mapping(call.get("result")).get("result"))
        entries = data.get("citation_records")
        if not isinstance(entries, list):
            entries = [data, data.get("table"), *_items(data.get("evidence")), *_items(data.get("sources"))]
        refs.update(_citable_refs(entries))
    return len(refs)


def _citable_refs(entries):
    return {rec["ref"] for rec in entries if isinstance(rec, dict) and rec.get("citable", True) is True
            and isinstance(rec.get("ref"), str) and re.fullmatch(r"\[[1-9][0-9]*\]", rec["ref"])}


def project_progress(state: dict | None, *, status: str = "processing", elapsed_ms: int | None = None) -> dict:
    """Build a sanitized, user-facing live progress snapshot from agent state."""
    if not isinstance(state, dict):
        return {
            "phase": "planning" if status == "processing" else status,
            "headline": "正在分析问题并规划检索路径…",
            "elapsed_ms": elapsed_ms,
            "evidence_count": 0,
            "tasks": [],
            "steps": [
                {
                    "id": "plan",
                    "kind": "plan",
                    "status": "running" if status == "processing" else "completed",
                    "label": "分析问题并规划检索任务",
                    "detail": "正在识别所需实验数据视图与文献范围",
                }
            ],
        }

    papers = _paper_labels(state)
    intent = _mapping(state.get("question_intent"))
    tasks = []
    # Model-authored text can repeat SQL, file paths or private user input.
    # Public progress uses only known kinds, statuses and generated identifiers.
    for index, item in enumerate(_items(intent.get("tasks"))[:8], 1):
        item = _mapping(item)
        kind = item.get("kind")
        if not isinstance(kind, str) or kind not in _TASK_KIND_LABELS:
            continue
        task_status = item.get("status")
        if not isinstance(task_status, str) or task_status not in _TASK_STATUS:
            task_status = "ready"
        tasks.append({
            "id": f"task-{index}",
            "kind": kind,
            "kind_label": _TASK_KIND_LABELS[kind],
            "summary": _TASK_STATUS[task_status],
            "status": task_status,
        })

    steps: list[dict] = []
    if tasks:
        distinct_kinds = list(dict.fromkeys(t["kind_label"] for t in tasks))
        plan_detail = "；".join(f"{i}. {t['kind_label']}：{t['summary']}" for i, t in enumerate(tasks, 1) if t["summary"])
        steps.append({
            "id": "plan",
            "kind": "plan",
            "status": "completed",
            "label": f"已拆解为 {len(tasks)} 项任务（{' · '.join(distinct_kinds)}）",
            "detail": _clip(plan_detail, 180),
        })
    elif state.get("model_calls"):
        steps.append({
            "id": "plan",
            "kind": "plan",
            "status": "completed",
            "label": "已完成首轮意图判定",
            "detail": "直接生成答复或澄清",
        })
    else:
        steps.append({
            "id": "plan",
            "kind": "plan",
            "status": "running",
            "label": "分析问题并规划检索任务",
            "detail": "正在识别所需实验数据视图与文献范围",
        })

    for idx, call in enumerate(_items(state.get("tool_calls")), 1):
        if not isinstance(call, dict):
            continue
        step = _project_tool_step(idx, call, papers)
        if step is not None:
            steps.append(step)

    model_calls = _items(state.get("model_calls"))
    stages = [str(mc.get("stage") or "") for mc in model_calls if isinstance(mc, dict)]
    finalizing = any(stage in ("finalize", "citation_repair", "research_format_repair", "review") for stage in stages)
    citation_status = _mapping(state.get("citation_validation")).get("status")
    has_draft = bool(state.get("draft") or state.get("answer"))

    if finalizing or has_draft or citation_status in ("passed", "repaired"):
        fin_done = state.get("status") == "completed" and status != "processing"
        steps.append({
            "id": "finalize",
            "kind": "finalize",
            "status": "completed" if fin_done else "running",
            "label": "整理最终回答并核验原文引用",
            "detail": "正在校验引用编号与已交付证据的一致性" if not fin_done else "已完成引用与证据边界核验",
        })

    # Determine phase & headline
    running_step = next((s for s in reversed(steps) if s["status"] == "running"), None)
    if status in ("answered", "refused"):
        phase = "completed"
        headline = "已完成查阅与引用核验"
    elif status in ("failed", "interrupted"):
        phase = "failed"
        headline = "本次处理未能完成"
    elif finalizing or has_draft:
        phase = "finalizing"
        headline = "正在整理回答并核验原文引用…"
    elif running_step is not None:
        phase = "planning" if running_step["kind"] == "plan" else "investigating"
        headline = running_step["label"]
    elif len(steps) > 1:
        phase = "investigating"
        headline = "正在综合已收集的证据并规划下一步…"
    else:
        phase = "planning"
        headline = "正在分析问题并规划检索路径…"

    return {
        "phase": phase,
        "headline": headline,
        "elapsed_ms": elapsed_ms,
        "evidence_count": _evidence_count(state),
        "tasks": tasks,
        "steps": steps,
    }


def _find_state_path(data_root: Path, run_id: str | None) -> Path | None:
    if not run_id or "/" in run_id or "\\" in run_id or ".." in run_id:
        return None
    candidates = [
        data_root / "agent-runs" / run_id / "state.json",
        ROOT / ".rag-data/agent-runs" / run_id / "state.json",
    ]
    for path in candidates:
        if path.is_file():
            return path
    return None


def read_live_progress(data_root: Path, run_id: str | None, *, created_at: str | None = None,
                       status: str = "processing") -> dict:
    """Safely read and project live progress for a running job without throwing on transient writes."""
    elapsed = _elapsed_from_iso(created_at)
    state_path = _find_state_path(data_root, run_id)
    if state_path is None:
        return project_progress(None, status=status, elapsed_ms=elapsed)
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return project_progress(None, status=status, elapsed_ms=elapsed)
    return project_progress(state, status=status, elapsed_ms=elapsed)
