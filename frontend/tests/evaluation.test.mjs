import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import ts from "typescript";

const compiled = ts.transpile(
  readFileSync(new URL("../src/evaluationHelpers.ts", import.meta.url), "utf8"),
  { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.ES2022 },
);
const {
  canRescoreCase,
  canRetryRun,
  formatEvaluationDate,
  safeHttpsUrl,
  shouldSyncCalibratedDraft,
  syncDetailCapabilities,
} = await import(
  `data:text/javascript;base64,${Buffer.from(compiled).toString("base64")}`
);

test("formatEvaluationDate safely handles invalid timestamps without throwing RangeError", () => {
  assert.equal(formatEvaluationDate(""), "—");
  assert.equal(formatEvaluationDate(null), "—");
  assert.equal(formatEvaluationDate(undefined), "—");
  assert.equal(formatEvaluationDate("not-a-timestamp"), "—");
  assert.equal(formatEvaluationDate("2026-99-99T99:99:99Z"), "—");

  const valid = formatEvaluationDate("2026-05-01T08:30:00Z");
  assert.notEqual(valid, "—");
  assert.match(valid, /2026/);
  assert.match(valid, /16:30/);
});

test("canRetryRun prefers authoritative backend can_retry and falls back safely", () => {
  assert.equal(canRetryRun(null), false);
  assert.equal(canRetryRun(undefined), false);

  // Authoritative backend boolean overrides legacy status heuristics.
  assert.equal(
    canRetryRun({
      can_retry: false,
      cases: [{ status: "interrupted" }, { status: "answer_failed" }],
    }),
    false,
  );
  assert.equal(
    canRetryRun({
      can_retry: true,
      cases: [{ status: "scored" }],
    }),
    true,
  );

  // Row-level authoritative boolean is respected when run-level flag is absent.
  assert.equal(
    canRetryRun({
      cases: [{ status: "interrupted", can_retry: false }],
    }),
    false,
  );
  assert.equal(
    canRetryRun({
      cases: [
        { status: "scored", can_retry: false },
        { status: "interrupted", can_retry: true },
      ],
    }),
    true,
  );

  // Legacy fallback when backend omits can_retry.
  assert.equal(canRetryRun({ cases: [{ status: "scored" }] }), false);
  assert.equal(canRetryRun({ cases: [{ status: "score_failed" }] }), false);
  assert.equal(canRetryRun({ cases: [{ status: "answer_failed" }] }), true);
  assert.equal(canRetryRun({ cases: [{ status: "setup_failed" }] }), true);
  assert.equal(canRetryRun({ cases: [{ status: "interrupted" }] }), true);
});

test("canRescoreCase prefers backend can_rescore and enforces completed non-empty answer fallback", () => {
  assert.equal(canRescoreCase(null, null), false);
  assert.equal(
    canRescoreCase(
      { run_mode: "first_round" },
      { can_rescore: true, answer: { status: "completed", answer: "ok" } },
    ),
    false,
  );

  // Authoritative detail.can_rescore wins for full runs.
  assert.equal(
    canRescoreCase(
      { run_mode: "full" },
      { can_rescore: true, answer: null },
    ),
    true,
  );
  assert.equal(
    canRescoreCase(
      { run_mode: "full" },
      { can_rescore: false, answer: { status: "completed", answer: "ok" } },
    ),
    false,
  );

  // Run-level can_rescore=false blocks rescore when detail.can_rescore is omitted.
  assert.equal(
    canRescoreCase(
      { run_mode: "full", can_rescore: false },
      { answer: { status: "completed", answer: "valid answer" } },
    ),
    false,
  );

  // Safe fallback requires BOTH status === "completed" AND non-empty answer text.
  assert.equal(
    canRescoreCase(
      { run_mode: "full" },
      { answer: { status: "completed", answer: "valid answer" } },
    ),
    true,
  );
  assert.equal(
    canRescoreCase(
      { run_mode: "full" },
      { answer: { status: "failed", answer: "partial text" } },
    ),
    false,
  );
  assert.equal(
    canRescoreCase(
      { run_mode: "full" },
      { answer: { answer: "missing status field" } },
    ),
    false,
  );
  assert.equal(
    canRescoreCase(
      { run_mode: "full" },
      { answer: { status: "completed", answer: "   \n\t  " } },
    ),
    false,
  );
  assert.equal(canRescoreCase({ run_mode: "full" }, { answer: null }), false);
});

test("shouldSyncCalibratedDraft protects unsaved score or reason edits during background refresh", () => {
  assert.equal(shouldSyncCalibratedDraft(undefined, undefined, ""), true);
  assert.equal(shouldSyncCalibratedDraft(82.5, 82.5, ""), true);
  assert.equal(shouldSyncCalibratedDraft("", undefined, ""), true);
  assert.equal(shouldSyncCalibratedDraft(Number.NaN, undefined, ""), true);

  // User changed numeric score or typed calibration reason -> must NOT overwrite.
  assert.equal(shouldSyncCalibratedDraft(90, 82.5, ""), false);
  assert.equal(shouldSyncCalibratedDraft(undefined, 82.5, ""), false);
  assert.equal(shouldSyncCalibratedDraft("", 82.5, ""), false);
  assert.equal(shouldSyncCalibratedDraft(82.5, 82.5, "人工复核证据"), false);
  assert.equal(shouldSyncCalibratedDraft(75, undefined, ""), false);
});

test("syncDetailCapabilities updates stale can_rescore/can_retry after batch settlement without replacing unchanged detail", () => {
  const opened = {
    id: "L01",
    status: "scored",
    score: 88,
    can_retry: false,
    can_rescore: false,
    answer: { status: "completed", answer: "详细回答" },
  };
  // Unchanged capability flags return the exact same reference.
  assert.equal(
    syncDetailCapabilities(opened, { can_retry: false, can_rescore: false }),
    opened,
  );

  // Batch settles -> can_rescore flips to true even though status/score did not change.
  const settled = syncDetailCapabilities(opened, { can_retry: false, can_rescore: true });
  assert.notEqual(settled, opened);
  assert.equal(settled.can_rescore, true);
  assert.equal(settled.can_retry, false);
  assert.equal(settled.score, 88);
  assert.equal(settled.answer, opened.answer);
  assert.equal(canRescoreCase({ run_mode: "full", can_rescore: true }, opened), false);
  assert.equal(canRescoreCase({ run_mode: "full", can_rescore: true }, settled), true);

  // Also syncs can_retry changes.
  const retrySynced = syncDetailCapabilities(opened, { can_retry: true, can_rescore: false });
  assert.equal(retrySynced.can_retry, true);
  assert.equal(retrySynced.can_rescore, false);
});

test("safeHttpsUrl permits only valid https URLs", () => {
  assert.equal(
    safeHttpsUrl("https://trace.example.com/run/123?tab=io"),
    "https://trace.example.com/run/123?tab=io",
  );
  assert.equal(safeHttpsUrl("http://trace.example.com/run/123"), undefined);
  assert.equal(safeHttpsUrl("javascript:alert(1)"), undefined);
  assert.equal(safeHttpsUrl("not a url"), undefined);
  assert.equal(safeHttpsUrl(""), undefined);
  assert.equal(safeHttpsUrl(null), undefined);
});
