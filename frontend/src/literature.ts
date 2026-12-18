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
  latest_question?: string | null;
  started_at?: string | null;
  status: "processing" | "answered" | "refused" | "failed" | "interrupted";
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
  phase: string;
  headline: string;
  elapsed_ms: number | null;
  evidence_count: number;
  tasks: ProgressTask[];
  steps: ProgressStep[];
}
export interface HistoryRecord extends HistoryItem {
  result: Answer | null;
  progress?: LiveProgress | null;
}
export interface ConversationThread {
  conversation_id: string;
  turns: HistoryRecord[];
}
export const stateNames: Record<HistoryItem["status"], string> = {
  processing: "处理中", answered: "已回答", refused: "未能可靠回答", failed: "处理失败", interrupted: "处理中断",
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

/* ---------------------------------------------------------------- answer text */
/** One inline run of an answer line: plain text, **bold**, *italic*, `code` or a [n] citation token. */
export interface AnswerPart {
  text: string;
  strong?: boolean;
  em?: boolean;
  code?: boolean;
  /** a "[n]" token; the page decides whether it matches a citation */
  cite?: boolean;
  /** closing punctuation right after a citation ("。", "；"), kept on the same line as it */
  after?: string;
}

export interface AnswerListItem {
  parts: AnswerPart[];
  indent: number;
}

export type AnswerBlock =
  | { type: "heading"; level: 1 | 2 | 3 | 4; parts: AnswerPart[] }
  | { type: "paragraph"; lines: AnswerPart[][] }
  | { type: "list"; ordered: boolean; start: number; items: AnswerListItem[] }
  | {
      type: "table";
      headers: AnswerPart[][];
      alignments: ("left" | "center" | "right")[];
      rows: AnswerPart[][][];
    }
  | { type: "quote"; lines: AnswerPart[][] }
  | { type: "code"; lang: string; text: string }
  | { type: "hr" };

const CITE_TOKEN = /(\[\d+\])/;
const citeParts = (text: string, flags: { strong?: boolean; em?: boolean } = {}): AnswerPart[] =>
  text
    .split(CITE_TOKEN)
    .filter(Boolean)
    .map((t) => ({
      text: t,
      ...(flags.strong ? { strong: true } : {}),
      ...(flags.em ? { em: true } : {}),
      ...(/^\[\d+\]$/.test(t) ? { cite: true } : {}),
    }));

/* A citation chip is an atomic inline, so a browser may break right after it and start the
   next line with "。". Move such closing punctuation into the citation part. */
const CLOSERS = /^[。，、；：！？）】」』”’》,.;:!?)\]]+/;
function glueClosers(parts: AnswerPart[]): AnswerPart[] {
  const out: AnswerPart[] = [];
  for (let i = 0; i < parts.length; i++) {
    const part = parts[i]!;
    const next = parts[i + 1];
    if (part.cite && next && !next.cite && !next.code) {
      const match = CLOSERS.exec(next.text);
      if (match) {
        out.push({ ...part, after: match[0] });
        const rest = next.text.slice(match[0].length);
        if (rest) out.push({ ...next, text: rest });
        i++;
        continue;
      }
    }
    out.push(part);
  }
  return out;
}

/**
 * Parse inline Markdown (`code`, **bold**, *italic*, [n] citations) into safe text runs
 * without ever emitting HTML. Unmatched markers stay literal text.
 */
export function parseInline(text: string): AnswerPart[] {
  const tokens = text.split(/(`[^`\n]+`|\*\*[^*\n]+?\*\*|\*(?!\s)[^*\n]+?(?<!\s)\*)/).filter(Boolean);
  const parts = tokens.flatMap((seg): AnswerPart[] => {
    if (/^`[^`\n]+`$/.test(seg)) return [{ text: seg.slice(1, -1), code: true }];
    if (/^\*\*[^*\n]+?\*\*$/.test(seg)) return citeParts(seg.slice(2, -2), { strong: true });
    if (/^\*(?!\s)[^*\n]+?(?<!\s)\*$/.test(seg)) return citeParts(seg.slice(1, -1), { em: true });
    return citeParts(seg);
  });
  return glueClosers(parts);
}

const HEADING_RE = /^\s*(#{1,4})\s+(.+?)\s*#*\s*$/;
const WHOLE_BOLD_RE = /^\s*\*\*([^*\n]+?)\*\*\s*$/;
const HR_RE = /^\s*(?:---+|\*\*\*+|___+)\s*$/;
const FENCE_RE = /^\s*```([a-zA-Z0-9_+-]*)\s*$/;
const UNORDERED_RE = /^(\s*)[-*•]\s+(.+)$/;
const ORDERED_RE = /^(\s*)(\d+)[.)]\s+(.+)$/;
const QUOTE_RE = /^\s*>\s?(.*)$/;
const TABLE_SEP_RE = /^\s*\|?(?:\s*:?-{3,}:?\s*\|)+\s*:?-{3,}:?\s*\|?\s*$/;

function splitTableRow(line: string): string[] {
  let trimmed = line.trim();
  if (trimmed.startsWith("|")) trimmed = trimmed.slice(1);
  if (trimmed.endsWith("|") && !trimmed.endsWith("\\|")) trimmed = trimmed.slice(0, -1);
  const cells: string[] = [];
  let current = "";
  for (let i = 0; i < trimmed.length; i++) {
    if (trimmed[i] === "\\" && trimmed[i + 1] === "|") {
      current += "|";
      i++;
    } else if (trimmed[i] === "|") {
      cells.push(current.trim());
      current = "";
    } else {
      current += trimmed[i];
    }
  }
  cells.push(current.trim());
  return cells;
}

function parseTableAlignments(line: string): ("left" | "center" | "right")[] {
  return splitTableRow(line).map((cell) => {
    const c = cell.trim();
    const left = c.startsWith(":");
    const right = c.endsWith(":");
    if (left && right) return "center";
    if (right) return "right";
    return "left";
  });
}

function isTableStart(lines: string[], index: number): boolean {
  if (index + 1 >= lines.length) return false;
  const header = lines[index]!;
  const sep = lines[index + 1]!;
  return header.includes("|") && TABLE_SEP_RE.test(sep);
}

function isBlockBoundary(lines: string[], index: number): boolean {
  const line = lines[index]!;
  if (!line.trim()) return true;
  if (FENCE_RE.test(line) || HEADING_RE.test(line) || HR_RE.test(line)) return true;
  if (UNORDERED_RE.test(line) || ORDERED_RE.test(line) || QUOTE_RE.test(line)) return true;
  if (WHOLE_BOLD_RE.test(line) || isTableStart(lines, index)) return true;
  return false;
}

/**
 * Parse a Markdown answer into safe structured blocks (headings, lists, tables, quotes,
 * fenced code, horizontal rules, and paragraphs) without ever producing raw HTML.
 */
export function answerBlocks(answer: string): AnswerBlock[] {
  const lines = answer.replace(/\r\n/g, "\n").replace(/\r/g, "\n").split("\n");
  const blocks: AnswerBlock[] = [];
  let i = 0;

  while (i < lines.length) {
    const line = lines[i]!;
    if (!line.trim()) {
      i++;
      continue;
    }

    // Fenced code block
    const fence = FENCE_RE.exec(line);
    if (fence) {
      const lang = fence[1] ?? "";
      const codeLines: string[] = [];
      i++;
      while (i < lines.length && !/^\s*```\s*$/.test(lines[i]!)) {
        codeLines.push(lines[i]!);
        i++;
      }
      if (i < lines.length) i++;
      blocks.push({ type: "code", lang, text: codeLines.join("\n") });
      continue;
    }

    // ATX heading (# ... ####)
    const heading = HEADING_RE.exec(line);
    if (heading) {
      const level = Math.min(4, Math.max(1, heading[1]!.length)) as 1 | 2 | 3 | 4;
      blocks.push({ type: "heading", level, parts: parseInline(heading[2]!.trim()) });
      i++;
      continue;
    }

    // Horizontal rule
    if (HR_RE.test(line)) {
      blocks.push({ type: "hr" });
      i++;
      continue;
    }

    // Whole-line bold section lead (legacy style, e.g. "**1. 数据库结果**")
    const wholeBold = WHOLE_BOLD_RE.exec(line);
    if (wholeBold) {
      blocks.push({ type: "heading", level: 3, parts: parseInline(wholeBold[1]!.trim()) });
      i++;
      continue;
    }

    // GFM pipe table
    if (isTableStart(lines, i)) {
      const headers = splitTableRow(lines[i]!).map((cell) => parseInline(cell));
      const alignments = parseTableAlignments(lines[i + 1]!);
      const rows: AnswerPart[][][] = [];
      i += 2;
      while (i < lines.length && lines[i]!.trim() && lines[i]!.includes("|") && !FENCE_RE.test(lines[i]!)) {
        const rawCells = splitTableRow(lines[i]!);
        while (rawCells.length < headers.length) rawCells.push("");
        rows.push(rawCells.slice(0, headers.length).map((cell) => parseInline(cell)));
        i++;
      }
      blocks.push({ type: "table", headers, alignments, rows });
      continue;
    }

    // Blockquote
    if (QUOTE_RE.test(line)) {
      const quoteLines: AnswerPart[][] = [];
      while (i < lines.length) {
        const q = QUOTE_RE.exec(lines[i]!);
        if (!q) break;
        if (q[1]!.trim()) quoteLines.push(parseInline(q[1]!.trim()));
        i++;
      }
      if (quoteLines.length) blocks.push({ type: "quote", lines: quoteLines });
      continue;
    }

    // Unordered or ordered list (merges loose items separated by blank lines)
    const unorderedMatch = UNORDERED_RE.exec(line);
    const orderedMatch = !unorderedMatch ? ORDERED_RE.exec(line) : null;
    if (unorderedMatch || orderedMatch) {
      const ordered = Boolean(orderedMatch);
      const start = orderedMatch ? Math.max(1, Number.parseInt(orderedMatch[2]!, 10) || 1) : 1;
      const items: AnswerListItem[] = [];
      while (i < lines.length) {
        const cur = lines[i]!;
        const match = ordered ? ORDERED_RE.exec(cur) : UNORDERED_RE.exec(cur);
        if (match) {
          const spaces = match[1]!.length;
          const content = ordered ? match[3]! : match[2]!;
          items.push({ parts: parseInline(content.trim()), indent: Math.min(2, Math.floor(spaces / 2)) });
          i++;
          continue;
        }
        // Loose list: peek past blank lines to see if the same list continues
        if (!cur.trim()) {
          let lookahead = i + 1;
          while (lookahead < lines.length && !lines[lookahead]!.trim()) lookahead++;
          const nextLine = lines[lookahead];
          if (nextLine && (ordered ? ORDERED_RE.test(nextLine) : UNORDERED_RE.test(nextLine))) {
            i = lookahead;
            continue;
          }
        }
        break;
      }
      blocks.push({ type: "list", ordered, start, items });
      continue;
    }

    // Paragraph (consecutive plain prose lines)
    const paraLines: AnswerPart[][] = [];
    while (i < lines.length && !isBlockBoundary(lines, i)) {
      paraLines.push(parseInline(lines[i]!.trim()));
      i++;
    }
    if (paraLines.length) blocks.push({ type: "paragraph", lines: paraLines });
  }

  return blocks;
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
