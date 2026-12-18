import {
  HttpError,
  httpErrorFromResponse,
  httpFetch,
  httpJson,
  type HttpErrorOptions,
} from "./http";
import { apiPath } from "./urls";

export interface CitationImage {
  id: string;
  label: string;
  page: number;
  sha256: string;
  width: number;
  height: number;
}

export interface Citation {
  kind?: "source_text" | "source_image" | "calculation" | "experiment_query";
  ref: string;
  document_id: string;
  filename: string;
  page_start: number;
  page_end: number;
  chunk_id: string;
  excerpt: string;
  visual_assets?: CitationImage[];
  source_chunks?: {
    chunk_id: string;
    chunk_index: number;
    page_start: number;
    page_end: number;
    text: string;
    kind?: string;
  }[];
}
export interface Answer {
  status: "answered" | "refused";
  answer: string;
  citations: Citation[];
  latency_ms: number;
  review_summary?: {
    status: "completed" | "unresolved" | "incomplete" | "not_required";
    notice: string;
    unresolved: { id: string; requirement: string; reason: string }[];
    supplement_rounds: number;
    review_rounds: number;
  };
}
export interface HistoryItem {
  id: string;
  question: string;
  title?: string | null;
  pinned_at?: string | null;
  deleted_at?: string | null;
  latest_question?: string | null;
  started_at?: string | null;
  status: "processing" | "paused" | "answered" | "refused" | "failed" | "interrupted" | "cancelled";
  created_at: string;
  completed_at: string | null;
  latency_ms: number | null;
  reason_code: string | null;
  conversation_id?: string;
  turn_index?: number;
  parent_id?: string | null;
  turn_count?: number;
}
export interface ProgressTask {
  id: string;
  kind: string;
  kind_label: string;
  summary: string;
  status: string;
}
export interface ProgressStep {
  id: string;
  kind: string;
  status: "running" | "completed" | "blocked";
  label: string;
  detail: string;
}
export interface LiveProgress {
  recovering?: boolean;
  phase: string;
  headline: string;
  elapsed_ms: number | null;
  evidence_count: number;
  tasks: ProgressTask[];
  steps: ProgressStep[];
}
export interface HistoryRecord extends HistoryItem {
  can_pause?: boolean;
  pausing?: boolean;
  result: Answer | null;
  progress?: LiveProgress | null;
}
export interface ConversationThread {
  title?: string | null;
  conversation_id: string;
  turns: HistoryRecord[];
}
export const stateNames: Record<HistoryItem["status"], string> = {
  processing: "处理中", paused: "已暂停", answered: "已回答", refused: "未能可靠回答", failed: "处理失败", interrupted: "处理中断", cancelled: "已停止",
};
export const failureReasonMessages: Record<string, string> = {
  timeout: "本次问答超时，记录已保存，可以重新提问。",
  provider_error: "模型服务暂不可用，本次失败记录已保存。",
  provider_response_error: "模型服务返回异常响应，本次失败记录已保存，可以稍后重新提问。",
  retrieval_error: "文献检索失败，本次失败记录已保存。",
  initial_decision_format_failed: "首轮任务计划无法读取，本次失败记录已保存。",
  invalid_citations: "生成的回答包含无效引用编号，未能通过引用校验，本次失败记录已保存，可以重新提问。",
  missing_literature_citations: "科研问题缺少必要的文献原文引用，未能通过证据校验，本次失败记录已保存，可以重新提问。",
  invalid_research_output: "回答未包含有效科研证据或输出格式未通过校验，本次失败记录已保存，可以重新提问。",
  agent_incomplete: "智能体未能在限定步骤或时间内完成作答，本次失败记录已保存，可以重新提问。",
  worker_error: "文献问答处理失败，本次失败记录已保存。",
  recovery_uncertain: "中断时模型或工具请求已发出，无法确认结果。为避免重复执行，未自动重试。重新提问可能产生额外费用。",
  recovery_invalid: "保存的进度缺失或校验未通过，本轮未自动恢复。请重新提问。",
  recovery_busy: "原任务尚未释放执行权，为避免重复执行，已停止自动恢复。",
  service_restarted: "服务在处理期间中断，本次记录已保存，可以重新提问。",
};

export function failureReasonMessage(reasonCode?: string | null): string {
  if (!reasonCode) return "本次处理失败，可以重新提问。";
  return failureReasonMessages[reasonCode] ?? "本次处理失败，可以重新提问。";
}

export const timeLabel = (value: string) => {
  if (!value) return "—";
  const d = new Date(value);
  return Number.isNaN(d.getTime()) ? "—" : d.toLocaleString("zh-CN", { hour12: false });
};

export class LiteratureRequestError extends HttpError {
  constructor(message: string, options: HttpErrorOptions = {}) {
    super(message, options);
    this.name = "LiteratureRequestError";
  }
}

export function formatLiteratureError(
  error: unknown,
  fallback = "文献问答暂不可用，请稍后重试。",
): string {
  if (error instanceof LiteratureRequestError) {
    const message = error.message.trim() || fallback;
    const requestId = error.requestId?.trim();
    if (requestId && !message.includes(requestId)) {
      return `${message}（请求编号：${requestId}）`;
    }
    return message;
  }
  if (error instanceof Error && error.message.trim()) {
    return error.message;
  }
  return fallback;
}

export interface LiteratureRequestOptions {
  /** Internal timeout in ms (default 30s; callers with their own timer may pass 0). */
  timeoutMs?: number;
}

export async function literatureRequest<T>(
  path: string,
  body?: unknown,
  signal?: AbortSignal,
  options: LiteratureRequestOptions = {},
): Promise<T> {
  try {
    return await httpJson<T>(apiPath(`literature/${path}`), {
      method: body === undefined ? "GET" : "POST",
      json: body,
      signal,
      timeoutMs: options.timeoutMs ?? 30000,
      fallbackMessage: (status) => `问答记录服务暂不可用（HTTP ${status}），请稍后重试。`,
      unreadableMessage: "问答记录响应无法读取，请重试。",
      timeoutMessage: "文献问答服务响应超时，请稍后重试。",
      networkMessage: "暂时无法连接文献问答服务，请检查连接后重试。",
    });
  } catch (error) {
    if (error instanceof HttpError && !(error instanceof LiteratureRequestError)) {
      throw new LiteratureRequestError(error.message, {
        status: error.status,
        requestId: error.requestId,
        code: error.code,
        transient: error.transient,
        timedOut: error.timedOut,
        cause: error,
      });
    }
    throw error;
  }
}

export interface SseEvent {
  event: string;
  data: string;
}

/**
 * Incrementally parse complete SSE frames (`\n\n`-delimited) from a text buffer,
 * returning parsed events and any trailing incomplete frame fragment.
 */
export function parseSseFrames(buffer: string): { events: SseEvent[]; remainder: string } {
  const normalized = buffer.replace(/\r\n/g, "\n").replace(/\r/g, "\n");
  const blocks = normalized.split("\n\n");
  const remainder = blocks.pop() ?? "";
  const events: SseEvent[] = [];

  for (const block of blocks) {
    if (!block.trim()) continue;
    let eventName = "message";
    const dataLines: string[] = [];
    for (const line of block.split("\n")) {
      if (!line || line.startsWith(":")) continue;
      const sep = line.indexOf(":");
      const field = sep === -1 ? line : line.slice(0, sep);
      const rawValue = sep === -1 ? "" : line.slice(sep + 1);
      const value = rawValue.startsWith(" ") ? rawValue.slice(1) : rawValue;
      if (field === "event") {
        eventName = value || "message";
      } else if (field === "data") {
        dataLines.push(value);
      }
    }
    if (dataLines.length) {
      events.push({ event: eventName, data: dataLines.join("\n") });
    }
  }
  return { events, remainder };
}

export interface StreamLiteratureHandlers {
  onProgress?: (progress: LiveProgress) => void;
  onComplete?: (record: HistoryRecord) => void;
  onServerError?: (payload: { status?: number; detail?: string }) => void;
  signal?: AbortSignal;
}

/**
 * Subscribe to the SSE live-progress stream for a literature history record.
 * Resolves to `"completed"` when the server emits `event: complete`, or `"ended"`
 * if the stream closes early (so the caller can seamlessly fall back to polling).
 */
export async function streamLiteratureRecord(
  id: string,
  handlers: StreamLiteratureHandlers = {},
): Promise<"completed" | "ended"> {
  const url = apiPath(`literature/history/${encodeURIComponent(id)}/stream`);
  let response: Response;
  try {
    response = await httpFetch(url, {
      method: "GET",
      headers: { Accept: "text/event-stream" },
      signal: handlers.signal,
      timeoutMs: 0,
      fallbackMessage: (status) => `实时进度连接暂不可用（HTTP ${status}）。`,
      networkMessage: "暂时无法连接实时进度服务，将切换为定时刷新。",
    });
  } catch (error) {
    if (error instanceof HttpError && !(error instanceof LiteratureRequestError)) {
      throw new LiteratureRequestError(error.message, {
        status: error.status,
        requestId: error.requestId,
        code: error.code,
        transient: error.transient,
        timedOut: error.timedOut,
        cause: error,
      });
    }
    throw error;
  }

  if (!response.ok) {
    const httpErr = await httpErrorFromResponse(
      response,
      (status) => `实时进度连接暂不可用（HTTP ${status}）。`,
      handlers.signal,
    );
    throw new LiteratureRequestError(httpErr.message, {
      status: httpErr.status,
      requestId: httpErr.requestId,
      code: httpErr.code,
      transient: httpErr.transient,
      timedOut: httpErr.timedOut,
      cause: httpErr,
    });
  }

  if (!response.body) return "ended";
  const reader = response.body.getReader();
  const decoder = new TextDecoder("utf-8");
  let buffer = "";
  const onAbort = () => {
    void reader.cancel().catch(() => undefined);
  };
  handlers.signal?.addEventListener("abort", onAbort, { once: true });

  const dispatchEvent = (evt: SseEvent): "completed" | "ended" | null => {
    let payload: unknown;
    try {
      payload = JSON.parse(evt.data);
    } catch {
      return null;
    }
    if (evt.event === "progress" && payload && typeof payload === "object") {
      handlers.onProgress?.(payload as LiveProgress);
      return null;
    }
    if (evt.event === "complete" && payload && typeof payload === "object") {
      handlers.onComplete?.(payload as HistoryRecord);
      return "completed";
    }
    if (evt.event === "error" && payload && typeof payload === "object") {
      handlers.onServerError?.(payload as { status?: number; detail?: string });
      return "ended";
    }
    return null;
  };

  try {
    while (true) {
      const { value, done } = await reader.read();
      if (value) {
        buffer += decoder.decode(value, { stream: !done });
        const parsed = parseSseFrames(buffer);
        buffer = parsed.remainder;
        for (const evt of parsed.events) {
          const outcome = dispatchEvent(evt);
          if (outcome) {
            await reader.cancel().catch(() => undefined);
            return outcome;
          }
        }
      }
      if (done) {
        buffer += decoder.decode();
        if (buffer.trim()) {
          const parsed = parseSseFrames(`${buffer}\n\n`);
          for (const evt of parsed.events) {
            const outcome = dispatchEvent(evt);
            if (outcome) return outcome;
          }
        }
        return "ended";
      }
    }
  } finally {
    handlers.signal?.removeEventListener("abort", onAbort);
    reader.releaseLock();
  }
}

/* ---------------------------------------------------------------- citations */
export type CitationKind = "db" | "paper" | "image" | "calc" | "other";
export const citationKinds: Record<CitationKind, string> = {
  db: "实验数据库查询",
  paper: "文献原文",
  image: "原文图像",
  calc: "计算结果",
  other: "引用来源",
};
export function citationKind(c: Pick<Citation, "kind" | "document_id">): CitationKind {
  switch (c.kind) {
    case "experiment_query":
      return "db";
    case "source_text":
      return "paper";
    case "source_image":
      return "image";
    case "calculation":
      return "calc";
    default:
      return c.document_id ? "paper" : "other";
  }
}
export const VIEW_LABELS: Record<string, string> = {
  v_sample_overview: "规范样本总览",
  v_beating_analysis: "打浆实验数据",
  v_blend_analysis: "复配实验数据",
  v_fiber_paper_analysis: "纤维与成纸性能数据",
  v_recycled_cycle_summary: "再生循环汇总数据",
  v_recycled_cycle_detail: "再生循环明细数据",
  v_recycled_data_quality: "再生数据质量核查",
  v_data_lineage: "实验数据溯源记录",
};

/** Map internal PostgreSQL view identifiers (e.g. "fiber.v_beating_analysis") to Chinese dataset titles. */
export function viewLabel(raw: string): string {
  const cleaned = raw.trim().replace(/^fiber\./i, "");
  return VIEW_LABELS[cleaned] ?? (cleaned || "实验数据集");
}

/** Human-friendly citation title without redundant kind prefixes, internal view names, or raw .pdf extension. */
export function citationTitle(c: Pick<Citation, "kind" | "document_id" | "filename">): string {
  const kind = citationKind(c);
  const prefix = `${citationKinds[kind]} · `;
  const stripped =
    c.filename.startsWith(prefix) && c.filename.length > prefix.length
      ? c.filename.slice(prefix.length)
      : c.filename;
  if (kind === "db") {
    const labels = stripped
      .split(/[,，]+/)
      .map((s) => s.trim())
      .filter(Boolean)
      .map(viewLabel);
    const unique = Array.from(new Set(labels));
    return unique.length ? unique.join(" · ") : "实验数据集";
  }
  if (kind === "calc") {
    if (stripped.startsWith("计算结果")) return "派生计算（非论文原文）";
    return stripped || "派生计算（非论文原文）";
  }
  if (kind === "paper") {
    return stripped.replace(/\.pdf$/i, "");
  }
  return stripped;
}

export interface CalculationExcerpt {
  items: { label: string; value: string }[];
  formula: string | null;
}

/** Parse calculation citation text ("初值：...；终值：...。公式：...") into structured display parts. */
export function parseCalculationExcerpt(text: string): CalculationExcerpt | null {
  if (!text || !text.includes("初值：")) return null;
  const [bodyPart, formulaPart] = text.split(/[。.]\s*公式[：:]/);
  if (!bodyPart) return null;
  const items: { label: string; value: string }[] = [];
  for (const seg of bodyPart.split(/[；;]+/)) {
    const idx = seg.indexOf("：");
    if (idx <= 0) continue;
    const label = seg.slice(0, idx).trim();
    const value = seg.slice(idx + 1).trim();
    if (label && value && value !== "None" && value !== "None%") {
      items.push({ label, value });
    }
  }
  if (!items.length) return null;
  return {
    items,
    formula: formulaPart?.trim() || null,
  };
}
/** "4" or "3–4" */
export const pageRange = (start: number, end: number) => (end !== start ? `${start}–${end}` : `${start}`);

export interface QueryField {
  position: number | null;
  name: string;
  description: string;
  unit: string | null;
  unitStatus: string | null;
  unitNote: string | null;
}
export function unitLabel(field: QueryField) {
  if (field.unitStatus === "tentative") return field.unit ? `${field.unit}，单位暂定` : "单位暂定";
  if (field.unitStatus === "unconfirmed") return field.unit ? `${field.unit}，单位未确认` : "单位未确认";
  return field.unit;
}

export interface QueryExcerpt {
  sql: string | null;
  views: string[];
  columns: string[];
  rows: unknown[][];
  fields: QueryField[];
  rowCount: number | null;
  truncated: boolean;
  queriedAt: string | null;
}

/** Keep SQL aliases visible when a translated caption would hide a distinction. */
export function queryHeadings({ columns, fields }: QueryExcerpt) {
  const headings = columns.map((rawName, position) => {
    const field = fields.find((f) => f.position === position) ??
      (columns.indexOf(rawName) === columns.lastIndexOf(rawName)
        ? fields.find((f) => f.position === null && f.name === rawName)
        : undefined);
    const description = field?.description.trim();
    const label = description && description.length <= 24 ? description : rawName;
    return { rawName, label, field };
  });
  return headings.map(({ rawName, label, field }, position) => {
    const sameLabel = headings.filter((h) => h.label === label);
    const alias = sameLabel.length > 1 && label !== rawName ? ` · ${rawName}` : "";
    const ordinal = sameLabel.filter((h) => h.rawName === rawName).length > 1 ? ` · 第 ${position + 1} 列` : "";
    return { rawName, displayName: label + alias + ordinal, field };
  });
}
/**
 * Read an experiment-database citation (a JSON snapshot of one SQL query) into its parts.
 * Returns null for anything that is not a complete query snapshot: the page then shows the
 * raw excerpt as before.
 */
export function parseQueryExcerpt(text: string): QueryExcerpt | null {
  let data: unknown;
  try {
    data = JSON.parse(text);
  } catch {
    return null;
  }
  if (!data || typeof data !== "object" || Array.isArray(data)) return null;
  const o = data as Record<string, unknown>;
  if (!Array.isArray(o.columns) || !Array.isArray(o.rows)) return null;
  const str = (v: unknown) => (typeof v === "string" && v.trim() ? v : null);
  const columns = o.columns.map((c) => String(c));
  const rows = o.rows.filter(Array.isArray) as unknown[][];
  const fields = (Array.isArray(o.column_metadata) ? o.column_metadata : [])
    .filter((m): m is Record<string, unknown> => !!m && typeof m === "object")
    .map((m) => ({
      position: typeof m.position === "number" && Number.isInteger(m.position) &&
        m.position >= 0 && m.position < columns.length ? m.position : null,
      name: str(m.name) ?? "",
      description: str(m.description) ?? "",
      unit: str(m.unit),
      unitStatus: str(m.unit_status),
      unitNote: str(m.unit_note),
    }))
    .filter((f) => f.position !== null || f.name || f.description);
  const views = Array.isArray(o.views) ? o.views.map(String) : str(o.view) ? [String(o.view)] : [];
  return {
    sql: str(o.sql),
    views,
    columns,
    rows,
    fields,
    rowCount: typeof o.row_count === "number" ? o.row_count : null,
    truncated: o.truncated === true,
    queriedAt: str(o.queried_at),
  };
}
/** A query result cell as text: NULL is "—", 0 stays 0. */
export function cellText(value: unknown): string {
  if (value === null || value === undefined || value === "") return "—";
  if (typeof value === "object") return JSON.stringify(value);
  return String(value);
}
/** "6.4 秒" */
export const secondsLabel = (ms: number) => `${(ms / 1000).toFixed(1)} 秒`;
