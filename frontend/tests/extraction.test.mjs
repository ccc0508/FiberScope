import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import ts from "typescript";
const urlsSource = ts.transpile(readFileSync(new URL("../src/urls.ts", import.meta.url), "utf8"),
  { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.ES2022 });
const urlsModule = `data:text/javascript;base64,${Buffer.from(urlsSource).toString("base64")}`;
const httpSource = ts.transpile(readFileSync(new URL("../src/http.ts", import.meta.url), "utf8"),
  { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.ES2022 });
const httpModule = `data:text/javascript;base64,${Buffer.from(httpSource).toString("base64")}`;
const compiled = ts.transpile(
  readFileSync(new URL("../src/extraction.ts", import.meta.url), "utf8"),
  { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.ES2022 },
).replace('from "./urls"', `from "${urlsModule}"`).replace('from "./http"', `from "${httpModule}"`);
const {
  ExtractionRequestError,
  currentReview,
  extractionRequest,
  formatExtractionError,
  groups,
  parseReviewNumber,
  syncTableNoFromSource,
  truncateExtractionFilename,
} = await import(
  `data:text/javascript;base64,${Buffer.from(compiled).toString("base64")}`
);
const original = {
  record_id: "r1",
  raw_material: "bagasse",
  metric: "fiber_length",
  measurement_state: "raw_material",
  raw_value: "1.20",
  value: 1.2,
  raw_unit: "mm",
};
test("unreviewed extraction keeps printed precision and does not imply training approval", () => {
  const r = currentReview({ reviews: {} }, original);
  assert.equal(r.current.raw_value, "1.20");
  assert.equal(r.status, "pending");
  assert.equal(r.suitability, "unassessed");
  assert.equal(r.approved_for_training, false);
  r.current.raw_value = "9";
  assert.equal(original.raw_value, "1.20");
});
test("grouping keeps original sample association and distinct measurement states", () => {
  const refined = {
    ...original,
    record_id: "r2",
    measurement_state: "refined",
  };
  const second = { ...original, record_id: "r3", raw_material: "bamboo" };
  const input = [original, refined, second];
  const result = groups(input);
  assert.equal(result.length, 2);
  assert.deepEqual(result[0].records, [original, refined]);
  assert.equal(input.length, 3);
  const reviewed = {
    revision: 1,
    status: "confirmed",
    suitability: "unassessed",
    current: { ...original, raw_value: "1.40" },
    approved_for_training: false,
  };
  assert.equal(
    currentReview({ reviews: { r1: reviewed } }, original).current.raw_value,
    "1.40",
  );
  assert.equal(original.raw_value, "1.20");
});

test("parseReviewNumber accepts standard numbers, Unicode minus and valid thousands groupings", () => {
  const validCases = [
    ["0", 0],
    ["1.36", 1.36],
    ["-1.20", -1.2],
    ["−1.36", -1.36],
    ["+42.5", 42.5],
    [".5", 0.5],
    ["-.5", -0.5],
    ["−.5", -0.5],
    ["+.5", 0.5],
    [".5e-2", 0.005],
    ["1.", 1],
    ["1234", 1234],
    ["1,200", 1200],
    ["1,200.", 1200],
    ["1,234.56", 1234.56],
    ["  1,234,567.89  ", 1234567.89],
    ["−1,200.5", -1200.5],
    ["+1,200e-3", 1.2],
    ["1.5e-3", 0.0015],
    ["-2.5E+4", -25000],
    ["1e100", 1e100],
  ];
  for (const [input, expected] of validCases) {
    const res = parseReviewNumber(input);
    assert.equal(res.ok, true, `expected ${JSON.stringify(input)} to be valid`);
    assert.equal(res.value, expected, `unexpected parsed value for ${JSON.stringify(input)}`);
  }
});

test("parseReviewNumber rejects European decimal commas and malformed comma inputs", () => {
  const commaInvalidCases = [
    "1,36",
    "0,45",
    "0,450",
    "-0,450",
    "−0,450",
    "0,025",
    "00,123",
    "−1,36",
    "-1,36",
    "+0,45",
    ",,,1,,,",
    "1,2,3",
    "+,1",
    ".,5",
    ",123",
    "123,",
    "1234,567",
    "1,2345",
    "1,234,56",
    "1.2,345",
    "1,200.5,0",
    "１,２００",
    "1,200 mm",
  ];
  for (const input of commaInvalidCases) {
    const res = parseReviewNumber(input);
    assert.equal(res.ok, false, `expected ${JSON.stringify(input)} to be rejected`);
    assert.match(res.error, /小数点/, `expected comma-specific Chinese hint for ${JSON.stringify(input)}`);
  }
});

test("parseReviewNumber rejects empty, non-numeric, units, ranges and out-of-range values", () => {
  const invalidCases = [
    "",
    "   ",
    "nan",
    "NaN",
    "Infinity",
    "1.2±0.1",
    "12 mm",
    "10–20",
    ".",
    "１２３",
    "1e101",
    "1e400",
  ];
  for (const input of invalidCases) {
    const res = parseReviewNumber(input);
    assert.equal(res.ok, false, `expected ${JSON.stringify(input)} to be rejected`);
    assert.match(res.error, /有效数值/, `expected Chinese validation error for ${JSON.stringify(input)}`);
  }
});

test("extractionRequest preserves HTTP 409 status, error message and requestId", async () => {
  const originalFetch = globalThis.fetch;
  globalThis.fetch = async () =>
    new Response(
      JSON.stringify({
        error: {
          code: "HTTP_ERROR",
          message: "这条记录已被更新，请重新读取后再保存。",
          request_id: "req-409-conflict",
        },
      }),
      {
        status: 409,
        headers: {
          "Content-Type": "application/json",
          "X-Request-ID": "req-409-header",
        },
      },
    );
  try {
    await assert.rejects(
      () => extractionRequest("/task-1/reviews/r1", { method: "POST" }),
      (error) => {
        assert.ok(error instanceof ExtractionRequestError);
        assert.equal(error.status, 409);
        assert.equal(error.requestId, "req-409-conflict");
        assert.equal(error.code, "HTTP_ERROR");
        assert.equal(error.transient, false);
        assert.equal(error.message, "这条记录已被更新，请重新读取后再保存。");
        assert.equal(
          formatExtractionError(error),
          "这条记录已被更新，请重新读取后再保存。（请求编号：req-409-conflict）",
        );
        return true;
      },
    );
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test("extractionRequest falls back to X-Request-ID header and marks unreadable 200 body as transient", async () => {
  const originalFetch = globalThis.fetch;
  try {
    globalThis.fetch = async () =>
      new Response("not-json", {
        status: 503,
        headers: { "X-Request-ID": "hdr-503" },
      });
    await assert.rejects(
      () => extractionRequest("/task-1"),
      (error) => {
        assert.ok(error instanceof ExtractionRequestError);
        assert.equal(error.status, 503);
        assert.equal(error.requestId, "hdr-503");
        assert.equal(error.transient, false);
        return true;
      },
    );

    globalThis.fetch = async () =>
      new Response("", {
        status: 200,
        headers: { "X-Request-ID": "hdr-200" },
      });
    await assert.rejects(
      () => extractionRequest("/task-1"),
      (error) => {
        assert.ok(error instanceof ExtractionRequestError);
        assert.equal(error.status, 200);
        assert.equal(error.requestId, "hdr-200");
        assert.equal(error.transient, true);
        return true;
      },
    );
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test("truncateExtractionFilename strips path segments and caps length at 200 chars while keeping .pdf", () => {
  assert.equal(truncateExtractionFilename(""), "paper.pdf");
  assert.equal(truncateExtractionFilename("   "), "paper.pdf");
  assert.equal(truncateExtractionFilename("C:\\docs\\folder\\fiber.pdf"), "fiber.pdf");
  assert.equal(truncateExtractionFilename("/tmp/uploads/sample.pdf"), "sample.pdf");

  const longAscii = `${"a".repeat(250)}.pdf`;
  const truncatedAscii = truncateExtractionFilename(longAscii);
  assert.equal(Array.from(truncatedAscii).length, 200);
  assert.ok(truncatedAscii.endsWith(".pdf"));

  const longCjk = `${"纤".repeat(210)}.pdf`;
  const truncatedCjk = truncateExtractionFilename(longCjk);
  assert.equal(Array.from(truncatedCjk).length, 200);
  assert.ok(truncatedCjk.endsWith(".pdf"));

  const longEmoji = `${"📄".repeat(205)}.pdf`;
  const truncatedEmoji = truncateExtractionFilename(longEmoji);
  assert.equal(Array.from(truncatedEmoji).length, 200);
  assert.ok(truncatedEmoji.endsWith(".pdf"));

  const noExt = "x".repeat(230);
  assert.equal(Array.from(truncateExtractionFilename(noExt)).length, 200);
});

test("syncTableNoFromSource updates tableNo only for table mode and ignores document placeholders", () => {
  assert.equal(syncTableNoFromSource({ mode: "table", table: "Table 4a" }, "3"), "4a");
  assert.equal(syncTableNoFromSource({ mode: undefined, table: "table 12" }, "3"), "12");
  assert.equal(syncTableNoFromSource({ mode: "document", table: "全文自动" }, "3"), "3");
  assert.equal(syncTableNoFromSource({ mode: "document", table: "Table 9" }, "5"), "5");
});
