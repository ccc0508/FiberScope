/**
 * Shared HTTP core for every FiberScope request wrapper.
 *
 * - one timeout + caller AbortSignal combination (`linkSignals`)
 * - one JSON/error envelope parser producing `HttpError`
 *   (`status` / `code` / `requestId` / `transient` / `timedOut` / `message`)
 * - one `fetch -> Blob -> <a download>` helper (`downloadBlob`) so that export
 *   endpoints never navigate the SPA away to a bare JSON error page.
 *
 * The module has no imports so domain wrappers (api.ts, literature.ts,
 * extraction.ts, pages) and the node unit tests can load it in isolation.
 */

export interface HttpErrorOptions {
  status?: number;
  requestId?: string;
  code?: string;
  transient?: boolean;
  timedOut?: boolean;
  cause?: unknown;
}

export class HttpError extends Error {
  readonly status?: number;
  readonly requestId?: string;
  readonly code?: string;
  readonly transient: boolean;
  readonly timedOut: boolean;

  constructor(message: string, options: HttpErrorOptions = {}) {
    super(message);
    this.name = "HttpError";
    this.status = options.status;
    this.requestId = options.requestId;
    this.code = options.code;
    this.timedOut = options.timedOut ?? false;
    this.transient = options.transient ?? this.timedOut;
    if (options.cause !== undefined) {
      (this as { cause?: unknown }).cause = options.cause;
    }
  }
}

export const DEFAULT_TIMEOUT_MS = 15000;
export const DEFAULT_TIMEOUT_MESSAGE = "请求超时，请稍后重试。";
export const DEFAULT_NETWORK_MESSAGE = "暂时无法连接服务，请检查连接后重试。";
export const DEFAULT_UNREADABLE_MESSAGE = "服务响应无法读取，请重试。";

export function isAbortError(error: unknown): boolean {
  return !!error && typeof error === "object" && (error as { name?: unknown }).name === "AbortError";
}

/** `{ error: { request_id } }` in the body first, then the `X-Request-ID` response header. */
export function requestIdFrom(body: unknown, headers?: Headers | null): string | undefined {
  const fromBody = (body as { error?: { request_id?: unknown } } | null)?.error?.request_id;
  if (typeof fromBody === "string" && fromBody.trim()) return fromBody.trim();
  const fromHeader = headers?.get?.("X-Request-ID");
  return fromHeader && fromHeader.trim() ? fromHeader.trim() : undefined;
}

/** `error.message`, else a string FastAPI `detail` (validation arrays are ignored). */
export function errorMessageFrom(body: unknown): string | undefined {
  const envelope = body as { error?: { message?: unknown }; detail?: unknown } | null;
  const message = envelope?.error?.message;
  if (typeof message === "string" && message.trim()) return message;
  const detail = envelope?.detail;
  if (typeof detail === "string" && detail.trim()) return detail;
  return undefined;
}

export function errorCodeFrom(body: unknown): string | undefined {
  const code = (body as { error?: { code?: unknown } } | null)?.error?.code;
  return typeof code === "string" ? code : undefined;
}

/** Message with a trailing "（请求编号：…）" when a request id is known and not already present. */
export function describeHttpError(error: unknown, fallback = "操作未完成，请稍后重试。"): string {
  const message = error instanceof Error && error.message.trim() ? error.message.trim() : fallback;
  const requestId = (error as { requestId?: unknown } | null)?.requestId;
  if (typeof requestId === "string" && requestId.trim() && !message.includes(requestId.trim())) {
    return `${message}（请求编号：${requestId.trim()}）`;
  }
  return message;
}

function isHttpStatusError(error: unknown): boolean {
  return error instanceof HttpError && typeof error.status === "number" && error.status >= 400;
}

/** Normalise whatever surfaced after a caller abort into an AbortError. */
function abortErrorFrom(error: unknown, signal?: AbortSignal | null): unknown {
  if (isAbortError(error)) return error;
  if (isAbortError(signal?.reason)) return signal!.reason;
  return new DOMException("The operation was aborted.", "AbortError");
}

export interface LinkedSignal {
  signal: AbortSignal;
  timedOut(): boolean;
  /** true when the caller's own signal (not the timeout) aborted the request */
  callerAborted(): boolean;
  cleanup(): void;
}

/** Combine an optional caller signal with an optional timeout (<= 0 disables it). */
export function linkSignals(signal?: AbortSignal, timeoutMs = DEFAULT_TIMEOUT_MS): LinkedSignal {
  const controller = new AbortController();
  let didTimeout = false;
  const onAbort = () => controller.abort(signal?.reason);
  if (signal?.aborted) controller.abort(signal.reason);
  else signal?.addEventListener("abort", onAbort, { once: true });
  const timer =
    timeoutMs > 0 && Number.isFinite(timeoutMs)
      ? globalThis.setTimeout(() => {
          didTimeout = true;
          controller.abort();
        }, timeoutMs)
      : undefined;
  return {
    signal: controller.signal,
    timedOut: () => didTimeout,
    callerAborted: () => !!signal?.aborted,
    cleanup() {
      if (timer !== undefined) globalThis.clearTimeout(timer);
      signal?.removeEventListener("abort", onAbort);
    },
  };
}

export interface HttpRequestOptions {
  method?: string;
  headers?: Record<string, string>;
  /** Raw body (FormData, Blob, File, string ...). */
  body?: BodyInit | null;
  /** JSON body; sets `Content-Type: application/json` and defaults the method to POST. */
  json?: unknown;
  signal?: AbortSignal | null;
  /** Request timeout in ms; <= 0 disables the internal timer (caller-managed). */
  timeoutMs?: number;
  credentials?: RequestCredentials;
  /** Message for HTTP errors whose body carries no usable message. */
  fallbackMessage?: string | ((status: number) => string);
  timeoutMessage?: string;
  networkMessage?: string;
  unreadableMessage?: string;
}

function resolveFallback(fallback: HttpRequestOptions["fallbackMessage"], status: number): string {
  if (typeof fallback === "function") return fallback(status);
  return fallback ?? `服务暂时不可用（HTTP ${status}），请稍后重试。`;
}

function raceAbort<T>(signal: AbortSignal | undefined, task: Promise<T>): Promise<T> {
  if (!signal) return task;
  if (signal.aborted) {
    task.catch(() => undefined);
    return Promise.reject(abortErrorFrom(signal.reason, signal));
  }
  return new Promise<T>((resolve, reject) => {
    const onAbort = () => {
      task.catch(() => undefined);
      reject(abortErrorFrom(signal.reason, signal));
    };
    signal.addEventListener("abort", onAbort, { once: true });
    task.then(
      (value) => {
        signal.removeEventListener("abort", onAbort);
        resolve(value);
      },
      (err) => {
        signal.removeEventListener("abort", onAbort);
        reject(err);
      },
    );
  });
}

/** Build an `HttpError` from a non-OK response (reads the JSON envelope when present). */
export async function httpErrorFromResponse(
  response: Response,
  fallbackMessage?: HttpRequestOptions["fallbackMessage"],
  signal?: AbortSignal,
): Promise<HttpError> {
  const body = await raceAbort(signal, response.json()).catch((err) => {
    if (signal?.aborted) throw err;
    return null;
  });
  return new HttpError(errorMessageFrom(body) ?? resolveFallback(fallbackMessage, response.status), {
    status: response.status,
    requestId: requestIdFrom(body, response.headers),
    code: errorCodeFrom(body),
  });
}

/**
 * fetch with timeout + caller signal. Caller aborts are re-thrown unchanged
 * (an AbortError), timeouts and network failures become transient `HttpError`s.
 *
 * When `timeoutMs <= 0`, `options.signal` is passed directly to `fetch()` without
 * creating or cleaning up an inner AbortController so callers (such as `httpJson`,
 * `httpArrayBuffer`, and `downloadBlob`) retain full timeout/abort control while
 * streaming the response body.
 */
export async function httpFetch(url: string, options: HttpRequestOptions = {}): Promise<Response> {
  const timeoutMs = options.timeoutMs ?? DEFAULT_TIMEOUT_MS;
  const useInternalTimeout = timeoutMs > 0 && Number.isFinite(timeoutMs);
  const link = useInternalTimeout ? linkSignals(options.signal ?? undefined, timeoutMs) : undefined;
  const signal = link ? link.signal : (options.signal ?? undefined);
  const hasJson = options.json !== undefined;
  const headers: Record<string, string> = { ...(options.headers ?? {}) };
  if (hasJson && !Object.keys(headers).some((key) => key.toLowerCase() === "content-type")) {
    headers["Content-Type"] = "application/json";
  }
  try {
    return await fetch(url, {
      method: options.method ?? (hasJson || options.body != null ? "POST" : "GET"),
      credentials: options.credentials ?? "same-origin",
      headers: Object.keys(headers).length ? headers : undefined,
      body: hasJson ? JSON.stringify(options.json) : (options.body ?? undefined),
      signal,
    });
  } catch (error) {
    if (link ? link.callerAborted() : !!options.signal?.aborted) {
      throw abortErrorFrom(error, options.signal);
    }
    if (link?.timedOut()) {
      throw new HttpError(options.timeoutMessage ?? DEFAULT_TIMEOUT_MESSAGE, {
        code: "timeout",
        timedOut: true,
        transient: true,
        cause: error,
      });
    }
    if (error instanceof HttpError || isAbortError(error)) throw error;
    throw new HttpError(options.networkMessage ?? DEFAULT_NETWORK_MESSAGE, {
      code: "network_error",
      transient: true,
      cause: error,
    });
  } finally {
    link?.cleanup();
  }
}

/**
 * JSON request: non-OK responses throw `HttpError` with the server message,
 * `code` and `requestId`; an unreadable success body throws a transient one.
 * Both headers and response-body reading share the same timeout + caller signal.
 */
export async function httpJson<T>(url: string, options: HttpRequestOptions = {}): Promise<T> {
  const link = linkSignals(options.signal ?? undefined, options.timeoutMs ?? DEFAULT_TIMEOUT_MS);
  try {
    const response = await httpFetch(url, { ...options, signal: link.signal, timeoutMs: 0 });
    const body = await raceAbort(link.signal, response.json()).catch((err) => {
      if (link.signal.aborted) throw err;
      return null;
    });
    const requestId = requestIdFrom(body, response.headers);
    if (!response.ok) {
      throw new HttpError(errorMessageFrom(body) ?? resolveFallback(options.fallbackMessage, response.status), {
        status: response.status,
        requestId,
        code: errorCodeFrom(body),
      });
    }
    if (body === null || body === undefined) {
      throw new HttpError(options.unreadableMessage ?? DEFAULT_UNREADABLE_MESSAGE, {
        status: response.status,
        requestId,
        transient: true,
      });
    }
    return body as T;
  } catch (error) {
    if (link.callerAborted()) throw abortErrorFrom(error, options.signal);
    if (link.timedOut() && !isHttpStatusError(error)) {
      throw new HttpError(options.timeoutMessage ?? DEFAULT_TIMEOUT_MESSAGE, {
        code: "timeout",
        timedOut: true,
        transient: true,
        cause: error,
      });
    }
    throw error;
  } finally {
    link.cleanup();
  }
}

/**
 * Binary request returning an ArrayBuffer while keeping timeout + caller abort
 * active across both response headers and body streaming.
 */
export async function httpArrayBuffer(
  url: string,
  options: Omit<HttpRequestOptions, "json" | "unreadableMessage"> = {},
): Promise<ArrayBuffer> {
  const link = linkSignals(options.signal ?? undefined, options.timeoutMs ?? 60000);
  try {
    const response = await httpFetch(url, { ...options, signal: link.signal, timeoutMs: 0 });
    if (!response.ok) {
      throw await httpErrorFromResponse(response, options.fallbackMessage, link.signal);
    }
    return await raceAbort(link.signal, response.arrayBuffer());
  } catch (error) {
    if (link.callerAborted()) throw abortErrorFrom(error, options.signal);
    if (link.timedOut() && !isHttpStatusError(error)) {
      throw new HttpError(options.timeoutMessage ?? DEFAULT_TIMEOUT_MESSAGE, {
        code: "timeout",
        timedOut: true,
        transient: true,
        cause: error,
      });
    }
    throw error;
  } finally {
    link.cleanup();
  }
}

/* ---------------------------------------------------------------- downloads */

function cleanFilename(name: string): string | undefined {
  const base = name.replace(/\\/g, "/").split("/").pop() ?? "";
  // eslint-disable-next-line no-control-regex
  const cleaned = base.replace(/[\u0000-\u001f\u007f<>:"|?*]/g, "_").trim();
  return cleaned && cleaned !== "." && cleaned !== ".." ? cleaned : undefined;
}

/** Read the file name from a Content-Disposition header (RFC 6266 / 5987 `filename*` first). */
export function filenameFromContentDisposition(header: string | null | undefined): string | undefined {
  if (!header) return undefined;
  const extended = /filename\*\s*=\s*([^']*)'[^']*'([^;]+)/i.exec(header);
  if (extended?.[2]) {
    try {
      const decoded = cleanFilename(decodeURIComponent(extended[2].trim().replace(/^"|"$/g, "")));
      if (decoded) return decoded;
    } catch {
      // fall through to the plain filename parameter
    }
  }
  const quoted = /filename\s*=\s*"((?:\\.|[^"\\])*)"/i.exec(header);
  if (quoted?.[1]) return cleanFilename(quoted[1].replace(/\\(.)/g, "$1"));
  const bare = /filename\s*=\s*([^;\s]+)/i.exec(header);
  if (bare?.[1]) return cleanFilename(bare[1]);
  return undefined;
}

/** Hand a Blob to the browser as a download via a temporary object URL. */
export function saveBlob(blob: Blob, filename: string): void {
  const href = URL.createObjectURL(blob);
  const anchor = document.createElement("a");
  anchor.href = href;
  anchor.download = filename;
  anchor.rel = "noopener";
  anchor.style.display = "none";
  document.body.appendChild(anchor);
  try {
    anchor.click();
  } finally {
    anchor.remove();
    // Revoke after the click has been dispatched so the download can start.
    globalThis.setTimeout(() => URL.revokeObjectURL(href), 0);
  }
}

export interface DownloadBlobOptions extends Omit<HttpRequestOptions, "json" | "unreadableMessage"> {
  /** Used when the response has no usable Content-Disposition file name. */
  filename?: string;
  /** Injected for tests or alternate sinks; defaults to `saveBlob`. */
  save?: (blob: Blob, filename: string) => void;
}

export interface DownloadResult {
  filename: string;
  size: number;
  type: string;
  requestId?: string;
}

/**
 * Download an attachment without navigating away: fetch, check `res.ok`
 * (error envelopes become `HttpError` with `requestId`), then save the Blob.
 */
export async function downloadBlob(url: string, options: DownloadBlobOptions = {}): Promise<DownloadResult> {
  const { filename: fallbackName, save = saveBlob, ...request } = options;
  const link = linkSignals(request.signal ?? undefined, request.timeoutMs ?? 60000);
  try {
    const response = await httpFetch(url, { ...request, signal: link.signal, timeoutMs: 0 });
    if (!response.ok) {
      throw await httpErrorFromResponse(
        response,
        request.fallbackMessage ?? ((status) => `导出失败（HTTP ${status}），请稍后重试。`),
        link.signal,
      );
    }
    const blob = await raceAbort(link.signal, response.blob());
    const filename =
      filenameFromContentDisposition(response.headers.get("Content-Disposition")) ??
      cleanFilename(fallbackName ?? "") ??
      "download";
    save(blob, filename);
    return {
      filename,
      size: blob.size,
      type: blob.type,
      requestId: response.headers.get("X-Request-ID") ?? undefined,
    };
  } catch (error) {
    if (link.callerAborted()) throw abortErrorFrom(error, request.signal);
    if (link.timedOut() && !isHttpStatusError(error)) {
      throw new HttpError(request.timeoutMessage ?? "导出超时，请稍后重试。", {
        code: "timeout",
        timedOut: true,
        transient: true,
        cause: error,
      });
    }
    throw error;
  } finally {
    link.cleanup();
  }
}
