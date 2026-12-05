export interface CurvePoint {
  x: number;
  y: number;
}

// 按 x 升序、只保留有限值，同一 x 保留第一条
export function sortedCurve(points: CurvePoint[]): CurvePoint[] {
  const seen = new Set<number>();
  return points
    .filter((p) => Number.isFinite(p.x) && Number.isFinite(p.y))
    .sort((a, b) => a.x - b.x)
    .filter((p) => (seen.has(p.x) ? false : (seen.add(p.x), true)));
}

// 相邻两个实测点之间线性插值；超出实测范围返回 null，不外推
export function interpolateAt(points: CurvePoint[], x: number): number | null {
  const curve = sortedCurve(points);
  if (!curve.length || x < curve[0]!.x || x > curve[curve.length - 1]!.x)
    return null;
  for (let i = 0; i < curve.length; i++) {
    const b = curve[i]!;
    if (b.x === x) return b.y;
    if (b.x > x) {
      const a = curve[i - 1]!;
      return a.y + ((b.y - a.y) * (x - a.x)) / (b.x - a.x);
    }
  }
  return null;
}

// 曲线首次达到 target 的 x（线性插值估算）；第一个点已达到时返回该点，始终未达到返回 null
export function firstReach(
  points: CurvePoint[],
  target: number,
): number | null {
  const curve = sortedCurve(points);
  if (!curve.length) return null;
  if (curve[0]!.y >= target) return curve[0]!.x;
  for (let i = 1; i < curve.length; i++) {
    const a = curve[i - 1]!,
      b = curve[i]!;
    if (b.y >= target)
      return a.x + ((b.x - a.x) * (target - a.y)) / (b.y - a.y);
  }
  return null;
}

// 描述两种原料达到目标打浆度所需转数差（SW - HW）的先后关系
export function describeReachGap(reachGap: number | null): string {
  if (reachGap === null || !Number.isFinite(reachGap)) return "";
  if (reachGap === 0) return "两种原料同时达到目标。";
  return `${reachGap > 0 ? "阔叶木浆" : "针叶木浆"}更早达到目标。`;
}

// 可见筛选集合与勾选集合的交集口径：保证表头勾选计数、全选/半选状态与 CSV 导出一致
export interface VisibleSelectionState<T extends { canonical_code: string }> {
  visibleChecked: T[];
  checkedCount: number;
  allChecked: boolean;
  someChecked: boolean;
  exportRows: T[];
  exportingChecked: boolean;
}

export function resolveVisibleSelection<T extends { canonical_code: string }>(
  listed: readonly T[],
  checked: ReadonlySet<string>,
): VisibleSelectionState<T> {
  const visibleChecked = listed.filter((r) => checked.has(r.canonical_code));
  const checkedCount = visibleChecked.length;
  const allChecked = listed.length > 0 && checkedCount === listed.length;
  const someChecked = checkedCount > 0 && checkedCount < listed.length;
  const exportingChecked = checkedCount > 0;
  return {
    visibleChecked,
    checkedCount,
    allChecked,
    someChecked,
    exportRows: exportingChecked ? visibleChecked : [...listed],
    exportingChecked,
  };
}

const MAX_NICE_TICKS = 200;

function normalizeTick(v: number): number {
  const rounded = Number(v.toPrecision(12));
  return Object.is(rounded, -0) ? 0 : rounded;
}

// 1/2/5 × 10^n 的整齐刻度，覆盖 [min, max]
export function niceTicks(min: number, max: number, count = 5): number[] {
  if (!Number.isFinite(min) || !Number.isFinite(max)) return [0, 1];
  if (min > max) [min, max] = [max, min];
  const targetCount = Number.isFinite(count)
    ? Math.max(1, Math.min(100, Math.round(count)))
    : 5;
  if (min === max) {
    const pad = Math.abs(min) || 1;
    min -= pad;
    max += pad;
  }
  const span = max - min;
  if (!Number.isFinite(span)) return [min, 0, max];
  const mag = Math.max(Math.abs(min), Math.abs(max));
  const minSpan = Math.max(1e-300, mag * 1e-11);
  if (span < minSpan) {
    const mid = (min + max) / 2;
    min = mid - minSpan / 2;
    max = mid + minSpan / 2;
  }
  const raw = (max - min) / targetCount;
  if (!Number.isFinite(raw) || raw <= 0) return [min, max];
  const power = 10 ** Math.floor(Math.log10(raw));
  const step =
    [1, 2, 2.5, 5, 10].map((m) => m * power).find((s) => s >= raw) ??
    10 * power;
  if (!Number.isFinite(step) || step <= 0) return [min, max];
  const startIdx = Math.floor(min / step + 1e-9);
  let endIdx = Math.ceil(max / step - 1e-9);
  if (endIdx <= startIdx) endIdx = startIdx + 1;
  if (
    !Number.isFinite(startIdx) ||
    !Number.isFinite(endIdx) ||
    endIdx - startIdx > MAX_NICE_TICKS
  ) {
    const fallbackStep = (max - min) / targetCount;
    if (!Number.isFinite(fallbackStep) || fallbackStep <= 0) return [min, max];
    const out: number[] = [];
    for (let i = 0; i <= targetCount; i++) {
      out.push(normalizeTick(i === targetCount ? max : min + i * fallbackStep));
    }
    return out;
  }
  const ticks: number[] = [];
  for (let i = startIdx; i <= endIdx && ticks.length <= MAX_NICE_TICKS; i++) {
    ticks.push(normalizeTick(i * step));
  }
  if (ticks.length && ticks[ticks.length - 1]! < max && ticks.length <= MAX_NICE_TICKS) {
    ticks.push(normalizeTick((endIdx + 1) * step));
  }
  return ticks.length > 1 ? ticks : [normalizeTick(min), normalizeTick(max)];
}

// 与设计稿相同的确定性伪随机数（mulberry32），保证纹理每次渲染一致
export function mulberry32(seed: number): () => number {
  let a = seed;
  return () => {
    a |= 0;
    a = (a + 0x6d2b79f5) | 0;
    let t = Math.imul(a ^ (a >>> 15), 1 | a);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

// 图表纸面上的纤维纹理：每 900 px² 一根略弯的短纤维，约三成稍粗
export function fiberPaths(
  width: number,
  height: number,
  seed = 7301,
): { d: string; wide: boolean }[] {
  const rng = mulberry32(seed),
    n = Math.round((width * height) / 900),
    out: { d: string; wide: boolean }[] = [];
  const f = (v: number) => v.toFixed(1);
  for (let i = 0; i < n; i++) {
    const len = 20 + rng() * 40,
      ang = rng() * Math.PI;
    const cx = rng() * width,
      cy = rng() * height;
    const dx = Math.cos(ang),
      dy = Math.sin(ang),
      nx = -dy,
      ny = dx;
    const bend = (rng() - 0.5) * len * 0.35,
      bend2 = (rng() - 0.5) * len * 0.35;
    const x0 = cx - (dx * len) / 2,
      y0 = cy - (dy * len) / 2,
      x3 = cx + (dx * len) / 2,
      y3 = cy + (dy * len) / 2;
    const c1x = x0 + (dx * len) / 3 + nx * bend,
      c1y = y0 + (dy * len) / 3 + ny * bend;
    const c2x = x3 - (dx * len) / 3 + nx * bend2,
      c2y = y3 - (dy * len) / 3 + ny * bend2;
    out.push({
      d: `M${f(x0)},${f(y0)} C${f(c1x)},${f(c1y)} ${f(c2x)},${f(c2y)} ${f(x3)},${f(y3)}`,
      wide: rng() < 0.3,
    });
  }
  return out;
}
