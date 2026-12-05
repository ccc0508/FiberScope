import { HttpError, httpJson, type HttpErrorOptions } from "./http";
import { apiPath } from "./urls";

export interface Measurement {
  record_id: string;
  raw_material: string;
  metric: string;
  measurement_state: string;
  raw_value: string;
  value: number;
  raw_unit: string;
  source_bbox_pt: number[];
  source_pdf_page: number;
  source_table: string;
  label_word_ids: string[];
  header_word_ids: string[];
  unit_word_ids: string[];
  state_word_ids: string[];
  context_word_ids?: string[];
  source_quote?: string;
  source_kind?: "table" | "text";
  source_value_text?: string;
  value_qualifier?: string;
}
export interface ReviewData {
  raw_material: string;
  metric: string;
  measurement_state: string;
  raw_value: string;
  raw_unit: string;
  experiment_condition: string;
  condition_source: string;
}
export interface Review {
  revision: number;
  status: "pending" | "confirmed" | "rejected";
  suitability: "unassessed" | "suitable" | "unsuitable";
  note: string;
  current: ReviewData;
  updated_at: string | null;
  approved_for_training: boolean;
}
export interface ExtractionTask {
  id: string;
  status: "processing" | "completed" | "failed" | "interrupted";
  created_at: string;
  /** set once the task stops processing (list and detail responses) */
  completed_at?: string | null;
  /** processing time in ms; null while processing */
  latency_ms?: number | null;
  message: string | null;
  has_reviewable_result?: boolean;
  can_review?: boolean;
  source: { filename: string; page: number | null; table: string; mode?: "document" | "table" };
  progress?: { page: number; page_count: number; stage: string; measurement_count: number };
  reviews?: Record<string, Review>;
  review_summary?: {
    total: number;
    confirmed: number;
    rejected: number;
    pending: number;
    suitable: number;
  };
  snapshot?: {
    evidence?: {
      page_count?: number;
      width_pt?: number;
      height_pt?: number;
      words?: { id: string; text: string; bbox: number[] }[];
      pages?: Record<string, {width_pt: number; height_pt: number; words: {id: string; text: string; bbox: number[]}[]}>;
    };
    result?: {
      measurements: Measurement[]; warnings: string[]; coverage_complete?: boolean;
      discovered_tables?: {page: number; table: string; reason: string; status: string; measurement_count?: number}[];
      coverage?: {page: number; status: string; reason?: string; notes: string[]}[];
    };
  } | null;
}
export const metricNames: Record<string, string> = {
  fiber_length: "纤维长度",
  fiber_width: "纤维宽度",
  wall_thickness: "细胞壁厚度",
  slender_ratio: "长宽比",
  runkel_ratio: "Runkel 比",
  flexibility_coefficient: "柔性系数",
  tensile_index: "抗张指数",
  burst_index: "耐破指数",
  tear_index: "撕裂指数",
  fines: "细小纤维",
  curl_index: "卷曲指数",
  kink_index: "扭结指数",
  coarseness: "粗度",
  fibrillation: "纤维化",
  cooking_temperature: "蒸煮温度",
  cooking_time: "蒸煮时间",
  active_alkali: "有效碱用量",
  pulp_yield: "纸浆得率",
  beating_degree: "打浆度",
  refining_time: "打浆时间",
  refining_revolutions: "打浆转数",
  basis_weight: "定量",
  brightness: "白度",
  kappa_number: "卡伯值",
  klason_lignin: "Klason 木质素",
  acid_soluble_lignin: "酸溶木质素",
  holocellulose: "综纤维素",
  alpha_cellulose: "α-纤维素",
};
export const measurementStates: Record<string, string> = {
  raw_material: "原料形态",
  unrefined: "未打浆",
  refined: "打浆后",
  unspecified: "未说明",
};
export const taskStates = {
  processing: "提取中",
  completed: "提取完成",
  failed: "提取失败",
  interrupted: "处理中断",
};
export const reviewStates = {
  pending: "待核对",
  confirmed: "已确认",
  rejected: "已驳回",
};
export const scanReasonNames: Record<string,string> = {
  provider_error: "模型调用失败",
  model_balance_exhausted: "模型服务余额不足",
  model_rate_limited: "模型服务限流",
  model_auth_failed: "模型服务认证失败",
  validation_failed: "结果未通过原文证据校验",
  text_unavailable: "页面没有可提取文字",
  page_too_complex: "页面文字超过处理上限",
  budget_exhausted: "处理时间预算已用完",
  discovery_limit: "候选数量达到单页上限",
};
export function currentReview(task: ExtractionTask, r: Measurement): Review {
  return (
    task.reviews?.[r.record_id] ?? {
      revision: 0,
      status: "pending",
      suitability: "unassessed",
      note: "",
      updated_at: null,
      approved_for_training: false,
      current: {
        raw_material: r.raw_material,
        metric: r.metric,
        measurement_state: r.measurement_state,
        raw_value: r.raw_value,
        raw_unit: r.raw_unit,
        experiment_condition: "",
        condition_source: "",
      },
    }
  );
}
export function groups(records: Measurement[]) {
  const result = new Map<string, Measurement[]>();
  for (const r of records) {
    const group = result.get(r.raw_material) ?? [];
    group.push(r);
    result.set(r.raw_material, group);
  }
  return [...result].map(([name, records]) => ({ name, records }));
}

const STRICT_NUMERIC_PATTERN =
  /^[+-]?(?:[1-9]\d{0,2}(?:,\d{3})+(?:\.\d*)?|\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$/;

export type ParsedNumericValue =
  | { ok: true; value: number }
  | { ok: false; error: string };

/**
 * Strictly validate and parse a review numeric string.
 * Commas are accepted only as valid thousands grouping (e.g. "1,200", "1,234.56");
 * European decimal commas such as "1,36" or malformed commas are rejected.
 */
export function parseReviewNumber(raw: string): ParsedNumericValue {
  const normalized = raw.trim().replaceAll("−", "-");
  if (!normalized) {
    return { ok: false, error: "请输入有效数值，不包含单位或误差范围。" };
  }
  if (!STRICT_NUMERIC_PATTERN.test(normalized)) {
    if (normalized.includes(",")) {
      return {
        ok: false,
        error: "数值格式无效：小数请使用英文小数点“.”，逗号仅用于规范千分位（如 1,234.56），且不包含单位或误差范围。",
      };
    }
    return { ok: false, error: "请输入有效数值，不包含单位或误差范围。" };
  }
  const numeric = Number(normalized.replaceAll(",", ""));
  if (!Number.isFinite(numeric) || Math.abs(numeric) > 1e100) {
    return { ok: false, error: "请输入有效数值，不包含单位或误差范围。" };
  }
  return { ok: true, value: numeric };
}
export class ExtractionRequestError extends HttpError {
  constructor(message: string, options: HttpErrorOptions = {}) {
    super(message, options);
    this.name = "ExtractionRequestError";
  }
}

/** Re-type any HttpError as ExtractionRequestError (keeps status/code/requestId/transient). */
export function toExtractionError(error: unknown): unknown {
  if (error instanceof HttpError && !(error instanceof ExtractionRequestError)) {
    return new ExtractionRequestError(error.message, {
      status: error.status,
      requestId: error.requestId,
      code: error.code,
      transient: error.transient,
      timedOut: error.timedOut,
      cause: error,
    });
  }
  return error;
}

export function formatExtractionError(
  error: unknown,
  fallback = "文献数据服务暂时不可用。",
): string {
  if (error instanceof ExtractionRequestError) {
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

export const MAX_EXTRACTION_FILENAME_LENGTH = 200;

/**
 * Strip path segments and truncate an uploaded filename to at most `maxLength`
 * Unicode code points (matching FastAPI's `max_length=200` constraint) while
 * preserving a short file extension such as `.pdf`.
 */
export function truncateExtractionFilename(
  filename: string,
  maxLength = MAX_EXTRACTION_FILENAME_LENGTH,
): string {
  const base = (filename.replace(/\\/g, "/").split("/").pop() ?? "").trim();
  if (!base) return "paper.pdf";
  const chars = Array.from(base);
  if (chars.length <= maxLength) return base;
  const dotIndex = base.lastIndexOf(".");
  if (dotIndex > 0) {
    const ext = base.slice(dotIndex);
    const extChars = Array.from(ext);
    if (extChars.length > 1 && extChars.length <= 16 && extChars.length < maxLength) {
      const stemBudget = maxLength - extChars.length;
      const stem = Array.from(base.slice(0, dotIndex)).slice(0, stemBudget).join("");
      if (stem) return stem + ext;
    }
  }
  return chars.slice(0, Math.max(1, maxLength)).join("");
}

/**
 * Only synchronize `tableNo` from `source.table` when the task used table mode;
 * document-mode tasks store placeholders such as "全文自动" that must not overwrite `tableNo`.
 */
export function syncTableNoFromSource(
  source: Pick<ExtractionTask["source"], "mode" | "table">,
  currentTableNo: string,
): string {
  if ((source.mode ?? "table") !== "table") return currentTableNo;
  const cleaned = source.table.replace(/^table\s+/i, "").trim();
  return cleaned || currentTableNo;
}

export type ExtractionRequestInit = Omit<RequestInit, "headers"> & {
  headers?: HeadersInit;
  /** Internal timeout in ms (default 60s for PDF uploads; 0 = caller-managed). */
  timeoutMs?: number;
};

function headerRecord(headers?: HeadersInit): Record<string, string> | undefined {
  if (!headers) return undefined;
  if (Array.isArray(headers)) return Object.fromEntries(headers);
  if (typeof Headers !== "undefined" && headers instanceof Headers) return Object.fromEntries(headers.entries());
  return { ...(headers as Record<string, string>) };
}

export async function extractionRequest<T>(
  path = "",
  options: ExtractionRequestInit = {},
): Promise<T> {
  try {
    return await httpJson<T>(apiPath(`literature/extractions${path}`), {
      method: options.method,
      headers: headerRecord(options.headers),
      body: options.body,
      signal: options.signal,
      credentials: options.credentials ?? "same-origin",
      timeoutMs: options.timeoutMs ?? 60000,
      fallbackMessage: (status) => `文献数据服务暂时不可用（HTTP ${status}）。`,
      unreadableMessage: "无法读取服务响应，请刷新任务列表重试。",
      timeoutMessage: "文献数据服务响应超时，请稍后重试。",
      networkMessage: "暂时无法连接文献数据服务，请检查连接后重试。",
    });
  } catch (error) {
    throw toExtractionError(error);
  }
}

export interface ReviewCounts {
  confirmed: number;
  pending: number;
  rejected: number;
}
/**
 * Garden hero signature: one dot per candidate (or one per `per` candidates when there are
 * more than `max`), confirmed first, then rejected, then pending, on a 10-unit grid about
 * 2.8 times as wide as it is tall. Returns zero-length path data for the filled dots and
 * ring path data for the pending ones, or null when there is nothing to draw.
 */
export function waffleLayout(c: ReviewCounts, max = 900) {
  const total = c.confirmed + c.pending + c.rejected;
  if (!total) return null;
  const per = Math.max(1, Math.ceil(total / max));
  const dots = Math.ceil(total / per);
  const share = (n: number) => (n > 0 ? Math.min(dots, Math.max(1, Math.round(n / per))) : 0);
  const ok = share(c.confirmed);
  const bad = Math.min(dots - ok, share(c.rejected));
  const cols = Math.max(10, Math.min(60, Math.ceil(Math.sqrt(dots * 2.8))));
  const rows = Math.ceil(dots / cols);
  let okPath = "",
    badPath = "",
    waitPath = "";
  for (let i = 0; i < dots; i++) {
    const x = (i % cols) * 10 + 5,
      y = Math.floor(i / cols) * 10 + 5;
    if (i < ok) okPath += `M${x},${y}h0`;
    else if (i < ok + bad) badPath += `M${x},${y}h0`;
    else waitPath += `M${x - 2.5},${y}a2.5,2.5 0 1,0 5,0a2.5,2.5 0 1,0 -5,0`;
  }
  return { per, width: cols * 10, height: rows * 10, ok: okPath, bad: badPath, wait: waitPath };
}
