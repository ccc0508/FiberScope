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

export class ApiError extends Error {
  constructor(
    message: string,
    public requestId?: string,
  ) {
    super(message);
  }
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
  const timeout = new AbortController();
  const timer =
    timeoutMs > 0
      ? globalThis.setTimeout(() => timeout.abort(), timeoutMs)
      : undefined;
  const abort = () => timeout.abort();
  signal?.addEventListener("abort", abort, { once: true });
  if (signal?.aborted) timeout.abort();
  try {
    const response = await fetch(`${apiPath(path)}?${params}`, {
      signal: timeout.signal,
    });
    const body = await response.json().catch(() => null);
    if (!response.ok)
      throw new ApiError(
        body?.error?.message ?? "数据服务暂时不可用，请稍后重试。",
        body?.error?.request_id,
      );
    if (!body) throw new ApiError("数据响应无法读取，请重试。");
    return body as T;
  } catch (error) {
    if (signal?.aborted) throw error;
    if (error instanceof ApiError) throw error;
    throw new ApiError("暂时无法连接数据服务，请检查连接后重试。");
  } finally {
    if (timer !== undefined) globalThis.clearTimeout(timer);
    signal?.removeEventListener("abort", abort);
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
