import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import ts from "typescript";
const source = readFileSync(
  new URL("../src/beating.ts", import.meta.url),
  "utf8",
);
const compiled = ts.transpile(source, {
  target: ts.ScriptTarget.ES2022,
  module: ts.ModuleKind.ES2022,
});
const {
  sortedCurve,
  interpolateAt,
  firstReach,
  describeReachGap,
  resolveVisibleSelection,
  niceTicks,
  fiberPaths,
  mulberry32,
} = await import(
  `data:text/javascript;base64,${Buffer.from(compiled).toString("base64")}`
);
const curve = [
  { x: 2000, y: 20 },
  { x: 0, y: 10 },
  { x: 4000, y: 40 },
  { x: 1000, y: Number.NaN },
];

test("curve is sorted and drops non-finite points", () => {
  assert.deepEqual(
    sortedCurve(curve).map((p) => p.x),
    [0, 2000, 4000],
  );
});

test("interpolation stays inside measured range", () => {
  assert.equal(interpolateAt(curve, 2000), 20);
  assert.equal(interpolateAt(curve, 3000), 30);
  assert.equal(interpolateAt(curve, 1000), 15);
  assert.equal(interpolateAt(curve, -1), null);
  assert.equal(interpolateAt(curve, 4001), null);
  assert.equal(interpolateAt([], 0), null);
});

test("first reach interpolates the first crossing only", () => {
  assert.equal(firstReach(curve, 30), 3000);
  assert.equal(firstReach(curve, 5), 0);
  assert.equal(firstReach(curve, 41), null);
  const wavy = [
    { x: 0, y: 10 },
    { x: 10, y: 50 },
    { x: 20, y: 30 },
    { x: 30, y: 60 },
  ];
  assert.equal(firstReach(wavy, 40), 7.5);
});

test("nice ticks cover the range with round steps", () => {
  assert.deepEqual(niceTicks(0, 100, 5), [0, 20, 40, 60, 80, 100]);
  assert.deepEqual(niceTicks(11.5, 88, 5), [0, 20, 40, 60, 80, 100]);
  const t = niceTicks(0.31, 0.47, 4);
  assert.ok(t[0] <= 0.31 && t[t.length - 1] >= 0.47);
  assert.ok(niceTicks(5, 5).length >= 2);
});

test("niceTicks handles reversed bounds, tiny spans, extreme magnitudes and iteration caps", () => {
  assert.deepEqual(niceTicks(100, 0, 5), [0, 20, 40, 60, 80, 100]);

  const tinyRelative = niceTicks(1e12, 1e12 + 1e-6, 5);
  assert.ok(tinyRelative.length >= 2 && tinyRelative.length <= 201);
  assert.ok(tinyRelative[0] <= 1e12 && tinyRelative[tinyRelative.length - 1] >= 1e12 + 1e-6);

  const smallRange = niceTicks(1e-12, 2e-12, 4);
  assert.ok(smallRange.length >= 2);
  assert.ok(smallRange[0] <= 1e-12 && smallRange[smallRange.length - 1] >= 2e-12);
  assert.ok(smallRange[smallRange.length - 1] > smallRange[0]);

  const subnormal = niceTicks(0, 1e-320, 5);
  assert.ok(subnormal.length >= 2 && subnormal.every(Number.isFinite));

  const hugeCount = niceTicks(0, 100, 1e9);
  assert.ok(hugeCount.length >= 2 && hugeCount.length <= 201);

  const invalidCount = niceTicks(0, 100, Number.NaN);
  assert.deepEqual(invalidCount, [0, 20, 40, 60, 80, 100]);

  const overflow = niceTicks(-1e308, 1e308, 5);
  assert.ok(overflow.length >= 2 && overflow.every(Number.isFinite));

  assert.deepEqual(niceTicks(Number.NaN, 10), [0, 1]);
  assert.deepEqual(niceTicks(0, Number.POSITIVE_INFINITY), [0, 1]);
});

test("describeReachGap handles zero gap and both material directions", () => {
  assert.equal(describeReachGap(0), "两种原料同时达到目标。");
  assert.equal(describeReachGap(500), "阔叶木浆更早达到目标。");
  assert.equal(describeReachGap(-300), "针叶木浆更早达到目标。");
  assert.equal(describeReachGap(null), "");
  assert.equal(describeReachGap(Number.NaN), "");
});

test("resolveVisibleSelection keeps header checked count and CSV export aligned with visible rows", () => {
  const sw = [
    { canonical_code: "SW_0" },
    { canonical_code: "SW_1000" },
  ];
  const hw = [
    { canonical_code: "HW_0" },
    { canonical_code: "HW_1000" },
    { canonical_code: "HW_2000" },
  ];

  // Hidden checked SW rows must not inflate visible checkedCount or override HW export
  const hiddenOnly = resolveVisibleSelection(hw, new Set(["SW_0", "SW_1000"]));
  assert.equal(hiddenOnly.checkedCount, 0);
  assert.equal(hiddenOnly.allChecked, false);
  assert.equal(hiddenOnly.someChecked, false);
  assert.equal(hiddenOnly.exportingChecked, false);
  assert.deepEqual(
    hiddenOnly.exportRows.map((r) => r.canonical_code),
    ["HW_0", "HW_1000", "HW_2000"],
  );

  // Mixed hidden + visible checked rows: count and export include only visible checked rows
  const partial = resolveVisibleSelection(hw, new Set(["SW_0", "HW_0", "HW_2000"]));
  assert.equal(partial.checkedCount, 2);
  assert.equal(partial.allChecked, false);
  assert.equal(partial.someChecked, true);
  assert.equal(partial.exportingChecked, true);
  assert.deepEqual(
    partial.exportRows.map((r) => r.canonical_code),
    ["HW_0", "HW_2000"],
  );

  // All visible checked (+ hidden) -> allChecked is true, checkedCount equals visible count
  const allVis = resolveVisibleSelection(sw, new Set(["SW_0", "SW_1000", "HW_0"]));
  assert.equal(allVis.checkedCount, 2);
  assert.equal(allVis.allChecked, true);
  assert.equal(allVis.someChecked, false);
  assert.equal(allVis.exportingChecked, true);
  assert.deepEqual(
    allVis.exportRows.map((r) => r.canonical_code),
    ["SW_0", "SW_1000"],
  );

  // Empty visible set -> zero checked, empty export
  const empty = resolveVisibleSelection([], new Set(["SW_0"]));
  assert.equal(empty.checkedCount, 0);
  assert.equal(empty.allChecked, false);
  assert.equal(empty.someChecked, false);
  assert.equal(empty.exportRows.length, 0);
});

test("fibre texture is deterministic and scales with area", () => {
  const a = fiberPaths(300, 300),
    b = fiberPaths(300, 300);
  assert.equal(a.length, 100);
  assert.deepEqual(a, b);
  assert.equal(fiberPaths(600, 300).length, 200);
  assert.match(a[0].d, /^M[\d.-]+,[\d.-]+ C/);
  const r = mulberry32(1);
  const v = [r(), r(), r()];
  assert.ok(v.every((x) => x >= 0 && x < 1));
});
