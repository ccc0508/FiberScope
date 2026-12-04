export type EvaluationRunMode = "full" | "first_round";

export interface RetryCaseLike {
  status: string;
  can_retry?: boolean;
}

export interface RetryRunLike {
  can_retry?: boolean;
  cases: RetryCaseLike[];
}

export interface RescoreRunLike {
  run_mode?: EvaluationRunMode;
  can_rescore?: boolean;
}

export interface RescoreDetailLike {
  can_rescore?: boolean;
  answer?: {
    status?: string;
    answer?: string;
  } | null;
}

export class EvaluationRequestError extends Error {
  readonly status?: number;
  readonly requestId?: string;
  readonly code?: string;
  readonly timedOut: boolean;

  constructor(
    message: string,
    options: {
      status?: number;
      requestId?: string;
      code?: string;
      timedOut?: boolean;
    } = {},
  ) {
    super(message);
    this.name = "EvaluationRequestError";
    this.status = options.status;
    this.requestId = options.requestId;
    this.code = options.code;
    this.timedOut = options.timedOut ?? false;
  }
}

const RETRYABLE_STATUSES = new Set(["answer_failed", "setup_failed", "interrupted"]);

const evaluationDateFormatter = new Intl.DateTimeFormat("zh-CN", {
  dateStyle: "medium",
  timeStyle: "short",
  timeZone: "Asia/Shanghai",
});

/**
 * Safely format an evaluation timestamp without throwing RangeError on malformed dates.
 */
export function formatEvaluationDate(value: string | null | undefined): string {
  if (!value) return "—";
  const d = new Date(value);
  if (Number.isNaN(d.getTime())) return "—";
  return evaluationDateFormatter.format(d);
}

/**
 * Prefer authoritative backend `can_retry` when provided; otherwise fall back to
 * row-level `can_retry` or legacy retryable failure statuses.
 */
export function canRetryRun(run: RetryRunLike | null | undefined): boolean {
  if (!run) return false;
  if (typeof run.can_retry === "boolean") return run.can_retry;
  return run.cases.some((row) =>
    typeof row.can_retry === "boolean"
      ? row.can_retry
      : RETRYABLE_STATUSES.has(row.status),
  );
}

/**
 * Prefer authoritative backend `can_rescore` when provided; otherwise require
 * non-first-round mode, completed answer status, and non-empty answer text.
 */
export function canRescoreCase(
  run: RescoreRunLike | null | undefined,
  detail: RescoreDetailLike | null | undefined,
): boolean {
  if (!run || !detail) return false;
  if (run.run_mode === "first_round") return false;
  if (typeof detail.can_rescore === "boolean") return detail.can_rescore;
  if (run.can_rescore === false) return false;
  return (
    detail.answer?.status === "completed" &&
    typeof detail.answer.answer === "string" &&
    detail.answer.answer.trim().length > 0
  );
}

/**
 * Synchronize backend capability flags (`can_retry`, `can_rescore`) from the
 * freshly fetched run summary row onto an already-open case detail without
 * issuing an extra detail fetch or clobbering calibration drafts.
 */
export function syncDetailCapabilities<
  T extends { can_retry?: boolean; can_rescore?: boolean },
>(
  opened: T,
  nextRow: { can_retry?: boolean; can_rescore?: boolean },
): T {
  if (
    nextRow.can_rescore === opened.can_rescore &&
    nextRow.can_retry === opened.can_retry
  ) {
    return opened;
  }
  return {
    ...opened,
    can_retry: nextRow.can_retry,
    can_rescore: nextRow.can_rescore,
  };
}

/**
 * Decide whether a background refresh may update the calibration score input
 * without clobbering unsaved user edits.
 */
export function shouldSyncCalibratedDraft(
  currentCalibrated: number | string | undefined,
  baselineCalibrated: number | undefined,
  reason: string,
): boolean {
  if (reason.trim().length > 0) return false;
  if (typeof currentCalibrated === "string") {
    return currentCalibrated === "" && baselineCalibrated === undefined;
  }
  if (typeof currentCalibrated === "number" && Number.isNaN(currentCalibrated)) {
    return baselineCalibrated === undefined;
  }
  return currentCalibrated === baselineCalibrated;
}

/**
 * Allow only valid https:// URLs for external trace links.
 */
export function safeHttpsUrl(url: string | null | undefined): string | undefined {
  if (!url) return undefined;
  try {
    const parsed = new URL(url);
    return parsed.protocol === "https:" ? parsed.toString() : undefined;
  } catch {
    return undefined;
  }
}
