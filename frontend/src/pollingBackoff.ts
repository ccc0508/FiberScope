export const DEFAULT_POLL_BASE_MS = 1500;
export const DEFAULT_POLL_MAX_MS = 15000;
export const DEFAULT_POLL_MAX_RETRIES = 4;

export function intakeRetryDelay(error: unknown, attempt: number): number | undefined {
  if (attempt > DEFAULT_POLL_MAX_RETRIES || isAbortError(error)) return;
  const status = (error as HttpStatusErrorLike | null)?.status;
  if (status !== undefined) {
    if (status !== 408 && status !== 429 && (status < 500 || status >= 600)) return;
  } else if (!(error instanceof TypeError || (error as HttpStatusErrorLike | null)?.transient)) {
    return;
  }
  return computeBackoffDelay(attempt, { baseMs: 3000 });
}

export interface BackoffOptions {
  baseMs?: number;
  factor?: number;
  maxMs?: number;
}

/**
 * Compute bounded exponential backoff delay (ms) for 1-based retry attempts.
 * Attempt 1 -> baseMs, Attempt 2 -> baseMs * 2, ..., capped at maxMs.
 */
export function computeBackoffDelay(
  retryAttempt: number,
  options: BackoffOptions = {},
): number {
  const baseMs = Math.max(100, options.baseMs ?? DEFAULT_POLL_BASE_MS);
  const factor = Math.max(1, options.factor ?? 2);
  const maxMs = Math.max(baseMs, options.maxMs ?? DEFAULT_POLL_MAX_MS);
  const attempt = Math.max(1, Math.floor(retryAttempt));
  return Math.min(maxMs, Math.round(baseMs * factor ** (attempt - 1)));
}

export interface HttpStatusErrorLike {
  status?: number;
  requestId?: string;
  transient?: boolean;
  message?: string;
}

export type PollingErrorKind = "abort" | "http" | "transient";

export interface ClassifiedPollingError {
  kind: PollingErrorKind;
  status?: number;
  requestId?: string;
}

export function isAbortError(error: unknown): boolean {
  if (!error || typeof error !== "object") return false;
  const name = (error as { name?: unknown }).name;
  return name === "AbortError";
}

/**
 * Distinguish caller cancellation, explicit HTTP 4xx/5xx server errors, and
 * transient network / timeout / unreadable-response failures.
 */
export function classifyPollingError(
  error: unknown,
  options: { timedOut?: boolean } = {},
): ClassifiedPollingError {
  if (options.timedOut) {
    return { kind: "transient" };
  }
  if (isAbortError(error)) {
    return { kind: "abort" };
  }
  if (error && typeof error === "object") {
    const candidate = error as HttpStatusErrorLike;
    if (
      typeof candidate.status === "number" &&
      candidate.status >= 400 &&
      candidate.transient !== true
    ) {
      return {
        kind: "http",
        status: candidate.status,
        requestId: candidate.requestId,
      };
    }
    if (candidate.transient === true) {
      return {
        kind: "transient",
        status: candidate.status,
        requestId: candidate.requestId,
      };
    }
  }
  if (error instanceof TypeError || error instanceof SyntaxError) {
    return { kind: "transient" };
  }
  return { kind: "transient" };
}

export function formatErrorWithRequestId(
  message: string,
  requestId?: string,
): string {
  const cleanMessage = message.trim();
  const cleanId = requestId?.trim();
  if (!cleanId) return cleanMessage;
  if (cleanMessage.includes(cleanId)) return cleanMessage;
  return `${cleanMessage}（请求编号：${cleanId}）`;
}
