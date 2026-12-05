import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import ts from "typescript";
const source = readFileSync(
  new URL("../src/analysis.ts", import.meta.url),
  "utf8",
);
const compiled = ts.transpile(source, {
  target: ts.ScriptTarget.ES2022,
  module: ts.ModuleKind.ES2022,
});
const { pearson, axisDomain, niceTicks } = await import(
  `data:text/javascript;base64,${Buffer.from(compiled).toString("base64")}`
);
test("Pearson handles positive, negative and uncorrelated data", () => {
  assert.equal(
    pearson([
      [0, 0],
      [1, 2],
      [2, 4],
    ]),
    1,
  );
  assert.equal(
    pearson([
      [0, 4],
      [1, 2],
      [2, 0],
    ]),
    -1,
  );
  assert.equal(
    pearson([
      [-1, 1],
      [0, -2],
      [1, 1],
    ]),
    0,
  );
  assert.ok(
    Math.abs(
      pearson([
        [1, 1],
        [2, 3],
        [3, 2],
      ]) - 0.5,
    ) < 1e-12,
  );
});
test("Pearson excludes nonfinite pairs and rejects insufficient or constant data", () => {
  assert.equal(
    pearson([
      [1, 2],
      [2, 3],
    ]),
    null,
  );
  assert.equal(
    pearson([
      [1, 2],
      [1, 3],
      [1, 4],
    ]),
    null,
  );
  assert.equal(
    pearson([
      [1, 2],
      [2, 2],
      [3, 2],
    ]),
    null,
  );
  assert.equal(
    pearson([
      [0, 0],
      [1, 2],
      [2, 4],
      [NaN, 1],
      [1, Infinity],
    ]),
    1,
  );
});
test("Axes contain observations including constant zero and negative values", () => {
  for (const values of [
    [0, 0, 0],
    [2, 2, 2],
    [-8, -5, -1],
    [-1, 0, 1],
  ]) {
    const [min, max] = axisDomain(values);
    assert.ok(min < max);
    assert.ok(values.every((v) => v >= min && v <= max));
  }
  assert.deepEqual(axisDomain([]), [0, 1]);
});

test("analysis niceTicks handles reversed bounds, tiny spans, and iteration bounds", () => {
  assert.deepEqual(niceTicks(100, 0, 5), niceTicks(0, 100, 5));

  const tinyRelative = niceTicks(1e12, 1e12 + 1e-6, 5);
  assert.ok(tinyRelative.length >= 2 && tinyRelative.length <= 201);
  assert.ok(tinyRelative[0] <= 1e12 && tinyRelative[tinyRelative.length - 1] >= 1e12 + 1e-6);

  const subnormal = niceTicks(0, 1e-320, 5);
  assert.ok(subnormal.length >= 2 && subnormal.every(Number.isFinite));

  const hugeCount = niceTicks(0, 100, 1e9);
  assert.ok(hugeCount.length >= 2 && hugeCount.length <= 201);

  const overflow = niceTicks(-1e308, 1e308, 5);
  assert.ok(overflow.length >= 2 && overflow.every(Number.isFinite));

  assert.deepEqual(niceTicks(Number.NaN, 1), [0, 1]);
});
