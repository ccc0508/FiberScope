import { HttpError, httpJson, type HttpErrorOptions } from "./http";
import { apiPath } from "./urls";

export type SampleType = "softwood" | "hardwood" | "blend";
export interface Sample {
  sample_id: number;
  canonical_code: string;
  sample_type: SampleType;
  display_name: string;
  notes: string | null;
  component_count: number;
  sw_proportion_pct: number;
  hw_proportion_pct: number;
  sw_beating_revolutions: number | null;
  hw_beating_revolutions: number | null;
  sw_beating_degree_sr: number | null;
  hw_beating_degree_sr: number | null;
}
export interface ListResult<T> {
  data: T[];
  pagination: {
    page: number;
    page_size: number;
    total: number;
    total_pages: number;
  };
  meta: { view: string; notes: string[] };
}
export interface Metadata {
  indicators: {
    key: string;
    name: string;
    unit: string | null;
    group: string;
    scope: string[];
    unit_status: string;
  }[];
  counts: Record<string, number>;
  blocks: {
    block_code: string;
    block_name: string;
    block_order: number;
    raw_material_grade: string | null;
    condition_label: string | null;
  }[];
  notes: string[];
  sample_types: Record<SampleType, string>;
}
export type Lineage = {
  source_id: number;
  file_name: string;
  sheet_name: string;
  source_row: number;
  usage_type: string;
  canonical_code: string | null;
};
export type Query = Record<string, string | number | undefined>;

/** Data-API error; shares status/code/requestId/transient with the HttpError core. */
export class ApiError extends HttpError {
  constructor(message: string, requestId?: string, options: Omit<HttpErrorOptions, "requestId"> = {}) {
    super(message, { ...options, requestId });
    this.name = "ApiError";
  }
}

const NETWORK_MESSAGE = "暂时无法连接数据服务，请检查连接后重试。";

function toApiError(error: unknown): ApiError {
  if (error instanceof ApiError) return error;
  if (error instanceof HttpError) {
    return new ApiError(error.message, error.requestId, {
      status: error.status,
      code: error.code,
      transient: error.transient,
      timedOut: error.timedOut,
      cause: error,
    });
  }
  return new ApiError(NETWORK_MESSAGE, undefined, { transient: true, cause: error });
}

export async function get<T>(
  path: string,
  query: Query = {},
  signal?: AbortSignal,
  timeoutMs = 15000,
): Promise<T> {
  const params = new URLSearchParams();
  Object.entries(query).forEach(([key, value]) => {
    if (value !== undefined && value !== "") params.set(key, String(value));
  });
  try {
    return await httpJson<T>(`${apiPath(path)}?${params}`, {
      signal,
      timeoutMs,
      fallbackMessage: "数据服务暂时不可用，请稍后重试。",
      unreadableMessage: "数据响应无法读取，请重试。",
      timeoutMessage: "数据读取超时，请稍后重试。",
      networkMessage: NETWORK_MESSAGE,
    });
  } catch (error) {
    if (signal?.aborted) throw error;
    throw toApiError(error);
  }
}

export interface GetAllPagesOptions {
  pageSize?: number;
  signal?: AbortSignal;
  /** Overall timeout in ms across all pages (default 60s). */
  timeoutMs?: number;
  /** Per-page timeout in ms (default 15s). */
  perPageTimeoutMs?: number;
  /** Hard upper bound on pages to prevent runaway loops (default 200). */
  maxPages?: number;
}

export async function getAllPages<T>(
  path: string,
  query: Query = {},
  signalOrOptions?: AbortSignal | GetAllPagesOptions,
): Promise<T[]> {
  const opts: GetAllPagesOptions =
    signalOrOptions && "aborted" in signalOrOptions
      ? { signal: signalOrOptions }
      : (signalOrOptions ?? {});
  const {
    signal,
    pageSize = 500,
    timeoutMs = 60000,
    perPageTimeoutMs = 15000,
    maxPages = 200,
  } = opts;
  const effectivePageSize =
    typeof query.page_size === "number" &&
    Number.isFinite(query.page_size) &&
    query.page_size > 0
      ? Math.trunc(query.page_size)
      : pageSize;

  const controller = new AbortController();
  let timedOut = false;
  const onAbort = () => controller.abort(signal?.reason);
  signal?.addEventListener("abort", onAbort, { once: true });
  if (signal?.aborted) controller.abort(signal.reason);

  const deadline = timeoutMs > 0 ? Date.now() + timeoutMs : Number.POSITIVE_INFINITY;
  const timer =
    timeoutMs > 0
      ? globalThis.setTimeout(() => {
          timedOut = true;
          controller.abort();
        }, timeoutMs)
      : undefined;

  const pageTimeout = () => {
    if (!Number.isFinite(deadline)) return perPageTimeoutMs;
    const remaining = deadline - Date.now();
    return Math.max(1, Math.min(perPageTimeoutMs, remaining));
  };

  try {
    const first = await get<ListResult<T>>(
      path,
      { ...query, page: 1, page_size: effectivePageSize },
      controller.signal,
      pageTimeout(),
    );
    const rows = [...first.data];
    const rawTotalPages = Number(first.pagination?.total_pages ?? 1);
    const totalPages =
      Number.isFinite(rawTotalPages) && rawTotalPages > 1
        ? Math.min(Math.floor(rawTotalPages), Math.max(1, Math.floor(maxPages)))
        : 1;
    for (let page = 2; page <= totalPages; page++) {
      if (controller.signal.aborted) break;
      const next = await get<ListResult<T>>(
        path,
        { ...query, page, page_size: effectivePageSize },
        controller.signal,
        pageTimeout(),
      );
      rows.push(...next.data);
    }
    if (timedOut && !signal?.aborted) {
      throw new ApiError("数据读取超时，请稍后重试。");
    }
    if (signal?.aborted) {
      throw (
        signal.reason ??
        new DOMException("The operation was aborted.", "AbortError")
      );
    }
    return rows;
  } catch (error) {
    if (timedOut && !signal?.aborted) {
      throw new ApiError("数据读取超时，请稍后重试。");
    }
    throw error;
  } finally {
    if (timer !== undefined) globalThis.clearTimeout(timer);
    signal?.removeEventListener("abort", onAbort);
  }
}

export const typeNames: Record<SampleType, string> = {
  softwood: "针叶木浆",
  hardwood: "阔叶木浆",
  blend: "针阔复配",
};
export const typeKeys: SampleType[] = ["softwood", "hardwood", "blend"];
export function number(value: number | null | undefined, digits = 0) {
  return value == null
    ? "—"
    : value.toLocaleString("zh-CN", {
        minimumFractionDigits: digits,
        maximumFractionDigits: digits,
      });
}
