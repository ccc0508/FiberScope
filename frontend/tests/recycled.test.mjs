import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import ts from "typescript";

const source = readFileSync(
  new URL("../src/recycled.ts", import.meta.url),
  "utf8",
);
const compiled = ts.transpile(source, {
  target: ts.ScriptTarget.ES2022,
  module: ts.ModuleKind.ES2022,
});
const { isLengthDistributionReview, computeTrayScale, traySparkY } = await import(
  `data:text/javascript;base64,${Buffer.from(compiled).toString("base64")}`
);

test("isLengthDistributionReview unifies QC review detection across Recycled and OverviewDials", () => {
  assert.equal(isLengthDistributionReview("REVIEW"), true);
  assert.equal(isLengthDistributionReview("review"), true);
  assert.equal(isLengthDistributionReview(" REVIEW "), true);
  assert.equal(isLengthDistributionReview("WARN"), true);
  assert.equal(isLengthDistributionReview("FAIL"), true);

  assert.equal(isLengthDistributionReview("PASS"), false);
  assert.equal(isLengthDistributionReview("pass"), false);
  assert.equal(isLengthDistributionReview(" PASS "), false);
  assert.equal(isLengthDistributionReview(""), false);
  assert.equal(isLengthDistributionReview("   "), false);
  assert.equal(isLengthDistributionReview(null), false);
  assert.equal(isLengthDistributionReview(undefined), false);
  assert.equal(isLengthDistributionReview(0), false);
});

test("tray sparkline stays inside SVG viewBox when first cycle value is zero (f0 === 0)", () => {
  const normalBlock = [100, 102, 104];
  const zeroFirstBlock = [0, 5, 10];
  const scale = computeTrayScale([normalBlock, zeroFirstBlock]);

  // Normal block relative scale is preserved (not squashed by f0 === 0 block)
  assert.ok(Math.abs(scale.relMax - 0.04) < 1e-12);
  assert.equal(scale.zeroBaseMax, 10);

  // f0 === 0 series maps smoothly inside [3, 25] of viewBox="0 0 64 28"
  const ysZero = zeroFirstBlock.map((v) => traySparkY(v, 0, scale));
  assert.deepEqual(ysZero, [14, 8.5, 3]);
  assert.ok(ysZero.every((y) => Number.isFinite(y) && y >= 3 && y <= 25));

  // Normal block also uses full [3, 25] range
  const ysNormal = normalBlock.map((v) => traySparkY(v, 100, scale));
  assert.ok(Math.abs(ysNormal[0] - 14) < 1e-9);
  assert.ok(Math.abs(ysNormal[2] - 3) < 1e-9);
  assert.ok(ysNormal.every((y) => Number.isFinite(y) && y >= 3 && y <= 25));
});

test("tray sparkline handles all-zero, negative, and null values cleanly", () => {
  const scaleAllZero = computeTrayScale([[0, 0, null]]);
  assert.equal(traySparkY(0, 0, scaleAllZero), 14);

  const scaleSigned = computeTrayScale([
    [0, -5, 10],
    [-10, -15, -5],
  ]);
  for (const v of [0, -5, 10]) {
    const y = traySparkY(v, 0, scaleSigned);
    assert.ok(Number.isFinite(y) && y >= 3 && y <= 25);
  }
  for (const v of [-10, -15, -5]) {
    const y = traySparkY(v, -10, scaleSigned);
    assert.ok(Number.isFinite(y) && y >= 3 && y <= 25);
  }
  assert.equal(traySparkY(Number.NaN, 0, scaleSigned), 14);
});
