// Pure helpers for recycled pulp data (review QC status & sparkline tray scaling).
// Self-contained on purpose so unit tests can transpile and import it standalone.

/**
 * 统一判定再生纸浆原始观测是否带有长度分布待复核标记。
 * 忽略空值/空白与 "PASS"（大小写不敏感），将 "REVIEW" 等非通过 QC 标记统一视为待复核。
 */
export function isLengthDistributionReview(qc: unknown): boolean {
  if (typeof qc !== "string") return false;
  const normalized = qc.trim().toUpperCase();
  return normalized.length > 0 && normalized !== "PASS";
}

export interface TrayScale {
  /** Shared max relative change |(v - f0) / f0| across blocks with non-zero first cycle. */
  relMax: number;
  /** Shared max |v| across blocks whose first valid cycle value is 0. */
  zeroBaseMax: number;
}

/**
 * Compute shared vertical scaling for recycled block sparklines.
 * Blocks with f0 === 0 use an absolute zero-baseline scale instead of dividing by 1 / relMax,
 * preventing curves from overflowing the 0..28 SVG viewBox.
 */
export function computeTrayScale(seriesList: readonly (readonly (number | null)[])[]): TrayScale {
  let relMax = 0.01;
  let zeroBaseMax = 0;
  for (const series of seriesList) {
    const f0 = series.find((v): v is number => v !== null && Number.isFinite(v));
    if (f0 === undefined) continue;
    if (f0 === 0) {
      for (const v of series) {
        if (v !== null && Number.isFinite(v)) {
          zeroBaseMax = Math.max(zeroBaseMax, Math.abs(v));
        }
      }
      continue;
    }
    const denom = Math.abs(f0);
    for (const v of series) {
      if (v !== null && Number.isFinite(v)) {
        relMax = Math.max(relMax, Math.abs(v - f0) / denom);
      }
    }
  }
  return { relMax, zeroBaseMax };
}

/**
 * Map a cycle value onto the sparkline vertical axis inside viewBox="0 0 64 28" (clamped to [3, 25]).
 */
export function traySparkY(value: number, f0: number, scale: TrayScale): number {
  if (!Number.isFinite(value) || !Number.isFinite(f0)) return 14;
  let norm: number;
  if (f0 === 0) {
    norm = scale.zeroBaseMax > 0 ? value / scale.zeroBaseMax : 0;
  } else {
    norm = (value - f0) / Math.abs(f0) / (scale.relMax > 0 ? scale.relMax : 0.01);
  }
  const clamped = Math.max(-1, Math.min(1, norm));
  return 14 - clamped * 11;
}
