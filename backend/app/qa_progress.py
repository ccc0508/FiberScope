"""Sanitized live progress projection from agent checkpoint state for SSE and polling."""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[2]
_VIEW_NAME_RE = re.compile(r"\b(?:fiber\.)?(v_[a-z0-9_]+)\b", re.I)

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


def _paper_labels(state: dict) -> dict[str, str]:
    labels: dict[str, str] = {}
    for entry in state.get("paper_directory") or []:
        if not isinstance(entry, dict):
            continue
        doc_id = entry.get("document_id")
        if not isinstance(doc_id, str) or not doc_id:
            continue
        label = entry.get("label") or entry.get("title") or entry.get("filename")
        if isinstance(label, str) and label.strip():
            labels[doc_id] = _clip(label, 64)
    return labels


def _extract_views_from_sql(sql_text: object) -> list[str]:
    if not isinstance(sql_text, str):
        return []
    found: list[str] = []
    for match in _VIEW_NAME_RE.finditer(sql_text):
        view = match.group(1).lower()
        if view not in found:
            found.append(view)
    return found[:4]


def _step_status(raw_status: object) -> str:
    if raw_status == "completed":
        return "completed"
    if raw_status in ("failed", "blocked"):
        return "blocked"
    return "running"


def _project_tool_step(index: int, call: dict, papers: dict[str, str]) -> dict | None:
    request = call.get("request") or {}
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
        raw_views = request.get("views") or []
        views = [str(v).replace("fiber.", "") for v in raw_views if isinstance(v, str) and v.strip()]
        if not views and isinstance(result_data.get("views"), list):
            for v in result_data["views"]:
                name = v.get("name") if isinstance(v, dict) else v if isinstance(v, str) else ""
                if isinstance(name, str) and name.strip():
                    views.append(name.replace("fiber.", ""))
        label = "查看实验数据视图结构"
        if views:
            shown = ", ".join(views[:4]) + (" 等" if len(views) > 4 else "")
            detail = f"视图：{shown}"
        else:
            detail = "核对可用实验视图与字段单位"
        return dict(id=f"tool-{index}", kind="sql", status=status, label=label, detail=_clip(detail))

    if tool == "query_experiment_data":
        raw_views = result_data.get("views")
        if isinstance(raw_views, list) and raw_views:
            views = [str(v).replace("fiber.", "") for v in raw_views if isinstance(v, str) and v.strip()][:4]
        else:
            views = _extract_views_from_sql(request.get("sql"))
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
        if status == "completed" and isinstance(cols, list) and cols:
            parts.append("字段：" + ", ".join(str(c) for c in cols[:6]) + (" 等" if len(cols) > 6 else ""))
        elif request.get("reason"):
            parts.append(_clip(request.get("reason"), 80))
        detail = " · ".join(parts) if parts else "执行只读实验数据查询"
        return dict(id=f"tool-{index}", kind="sql", status=status, label=label, detail=_clip(detail))

    if tool == "search_literature":
        hits = result_data.get("evidence")
        target = f"：{paper_name}" if paper_name else "（全库检索）"
        if status == "completed" and isinstance(hits, list):
            label = f"检索文献{target} · 命中 {len(hits)} 段"
        elif status == "blocked":
            label = f"文献检索已跳过{target}"
        else:
            label = f"检索文献{target}"
        query = _clip(request.get("query"), 96)
        detail = f"检索词：{query}" if query else "检索相关论文段落"
        return dict(id=f"tool-{index}", kind="literature", status=status, label=label, detail=_clip(detail))

    if tool in ("read_table", "find_table"):
        table_no = request.get("table_number") or request.get("table_id")
        table_tag = f"Table {table_no}" if table_no else "目标表格"
        suffix = f" · {paper_name}" if paper_name else ""
        verb = "定位论文表格" if tool == "find_table" else "读取论文表格"
        label = f"{verb}：{table_tag}{suffix}" if table_no or tool == "read_table" else f"{verb}{suffix}"
        detail = _clip(request.get("reason") or request.get("query") or f"{paper_name} {table_tag}".strip(), 110)
        return dict(id=f"tool-{index}", kind="literature", status=status, label=label, detail=detail)

    if tool in ("read_section", "list_sections"):
        suffix = f" · {paper_name}" if paper_name else ""
        label = ("查看论文章节目录" if tool == "list_sections" else "阅读论文原文段落") + suffix
        detail = _clip(request.get("reason") or paper_name or "定位相关论文章节", 110)
        return dict(id=f"tool-{index}", kind="literature", status=status, label=label, detail=detail)

    if tool in ("find_figure", "view_image"):
        suffix = f" · {paper_name}" if paper_name else ""
        fig = request.get("figure_number") or request.get("label")
        fig_tag = f" {fig}" if fig else ""
        label = ("定位论文图表" if tool == "find_figure" else "查看论文原图") + fig_tag + suffix
        detail = _clip(request.get("reason") or f"核对{paper_name}图表细节", 110)
        return dict(id=f"tool-{index}", kind="literature", status=status, label=label, detail=detail)

    if tool == "list_papers":
        label = "核对文献库目录"
        detail = "检查当前入库论文列表与元数据"
        return dict(id=f"tool-{index}", kind="literature", status=status, label=label, detail=detail)

    if tool == "publish_task_output":
        out_key = _clip(request.get("output"), 40)
        label = "校核前置任务交付证据" if status == "blocked" else "传递前置证据给下游任务"
        detail = f"交付字段：{out_key}" if out_key else "交付前置查询结果"
        return dict(id=f"tool-{index}", kind="workflow", status=status, label=label, detail=detail)

    if tool in ("calculate", "calculate_change", "convert_units"):
        label = "执行数值计算与单位换算"
        detail = _clip(request.get("expression") or request.get("reason") or "核对数值与单位换算", 100)
        return dict(id=f"tool-{index}", kind="calc", status=status, label=label, detail=detail)

    return None


def _evidence_count(state: dict) -> int:
    validation = state.get("citation_validation")
    if isinstance(validation, dict) and isinstance(validation.get("available_records"), list):
        return len(validation["available_records"])
    refs: set[str] = set()
    fallback_count = 0
    for call in state.get("tool_calls") or []:
        if not isinstance(call, dict) or call.get("status") != "completed":
            continue
        tool = (call.get("request") or {}).get("tool")
        if tool == "publish_task_output":
            continue
        res = (call.get("result") or {}).get("result")
        if not isinstance(res, dict):
            continue
        records = res.get("citation_records")
        if isinstance(records, list):
            for rec in records:
                if isinstance(rec, dict) and rec.get("citable", True) and isinstance(rec.get("ref"), str):
                    refs.add(rec["ref"])
            continue
        if isinstance(res.get("evidence"), list):
            for ev in res["evidence"]:
                if isinstance(ev, dict) and isinstance(ev.get("ref"), str):
                    refs.add(ev["ref"])
                else:
                    fallback_count += 1
        elif isinstance(res.get("sources"), list):
            fallback_count += len(res["sources"])
        elif isinstance(res.get("ref"), str):
            refs.add(res["ref"])
        elif isinstance(res.get("table"), dict) and isinstance(res["table"].get("ref"), str):
            refs.add(res["table"]["ref"])
    return len(refs) + fallback_count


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
    intent = state.get("question_intent") or {}
    raw_tasks = intent.get("tasks") if isinstance(intent.get("tasks"), list) else []
    tasks = []
    for item in raw_tasks[:8]:
        if not isinstance(item, dict):
            continue
        kind = str(item.get("kind") or "direct")
        tasks.append({
            "id": str(item.get("id") or ""),
            "kind": kind,
            "kind_label": _TASK_KIND_LABELS.get(kind, kind),
            "summary": _clip(item.get("goal") or item.get("source_quote") or "", 96),
            "status": str(item.get("status") or "ready"),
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

    for idx, call in enumerate(state.get("tool_calls") or [], 1):
        if not isinstance(call, dict):
            continue
        step = _project_tool_step(idx, call, papers)
        if step is not None:
            steps.append(step)

    model_calls = state.get("model_calls") or []
    stages = [str(mc.get("stage") or "") for mc in model_calls if isinstance(mc, dict)]
    finalizing = any(stage in ("finalize", "citation_repair", "research_format_repair", "review") for stage in stages)
    citation_status = (state.get("citation_validation") or {}).get("status")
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
