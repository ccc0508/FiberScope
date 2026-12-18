import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import ts from "typescript";

const urlsSource = ts.transpile(
  readFileSync(new URL("../src/urls.ts", import.meta.url), "utf8"),
  { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.ES2022 },
);
const urlsModule = `data:text/javascript;base64,${Buffer.from(urlsSource).toString("base64")}`;
const httpSource = ts.transpile(readFileSync(new URL("../src/http.ts", import.meta.url), "utf8"),
  { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.ES2022 });
const httpModule = `data:text/javascript;base64,${Buffer.from(httpSource).toString("base64")}`;

const literatureSource = ts.transpile(
  readFileSync(new URL("../src/literature.ts", import.meta.url), "utf8"),
  { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.ES2022 },
).replace('from "./urls"', `from "${urlsModule}"`).replace('from "./http"', `from "${httpModule}"`);
const {
  LiteratureRequestError,
  failureReasonMessage,
  failureReasonMessages,
  formatLiteratureError,
  literatureRequest,
  parseSseFrames,
  streamLiteratureRecord,
  timeLabel,
} = await import(
  `data:text/javascript;base64,${Buffer.from(literatureSource).toString("base64")}`
);

const pollingSource = ts.transpile(
  readFileSync(new URL("../src/pollingBackoff.ts", import.meta.url), "utf8"),
  { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.ES2022 },
);
const {
  DEFAULT_POLL_MAX_RETRIES,
  classifyPollingError,
  computeBackoffDelay,
  formatErrorWithRequestId,
} = await import(
  `data:text/javascript;base64,${Buffer.from(pollingSource).toString("base64")}`
);

test("literatureRequest preserves HTTP 503/404 status, message and requestId", async () => {
  const originalFetch = globalThis.fetch;
  try {
    globalThis.fetch = async () =>
      new Response(
        JSON.stringify({
          error: {
            code: "HTTP_ERROR",
            message: "回答保存失败，请重新提交问题。",
            request_id: "req-503-save",
          },
        }),
        {
          status: 503,
          headers: {
            "Content-Type": "application/json",
            "X-Request-ID": "req-503-header",
          },
        },
      );

    await assert.rejects(
      () => literatureRequest("history/rec-1"),
      (error) => {
        assert.ok(error instanceof LiteratureRequestError);
        assert.equal(error.status, 503);
        assert.equal(error.requestId, "req-503-save");
        assert.equal(error.transient, false);
        assert.equal(error.message, "回答保存失败，请重新提交问题。");
        assert.equal(
          formatLiteratureError(error),
          "回答保存失败，请重新提交问题。（请求编号：req-503-save）",
        );
        return true;
      },
    );

    globalThis.fetch = async () =>
      new Response(
        JSON.stringify({ detail: "没有找到这条问答记录。" }),
        {
          status: 404,
          headers: {
            "Content-Type": "application/json",
            "X-Request-ID": "req-404-missing",
          },
        },
      );

    await assert.rejects(
      () => literatureRequest("history/missing"),
      (error) => {
        assert.ok(error instanceof LiteratureRequestError);
        assert.equal(error.status, 404);
        assert.equal(error.requestId, "req-404-missing");
        assert.equal(error.transient, false);
        assert.equal(
          formatLiteratureError(error),
          "没有找到这条问答记录。（请求编号：req-404-missing）",
        );
        return true;
      },
    );
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test("failureReasonMessage maps all agent and provider failure reason codes", () => {
  const requiredCodes = [
    "timeout",
    "provider_error",
    "provider_response_error",
    "retrieval_error",
    "initial_decision_format_failed",
    "invalid_citations",
    "missing_literature_citations",
    "invalid_research_output",
    "agent_incomplete",
    "worker_error",
    "service_restarted",
  ];
  const fallback = failureReasonMessage("unknown_code_xyz");
  assert.equal(fallback, "本次处理失败，可以重新提问。");
  assert.equal(failureReasonMessage(null), fallback);
  assert.equal(failureReasonMessage(undefined), fallback);

  for (const code of requiredCodes) {
    assert.ok(
      Object.prototype.hasOwnProperty.call(failureReasonMessages, code),
      `missing reason_code mapping for ${code}`,
    );
    const msg = failureReasonMessage(code);
    assert.ok(msg.length > 0);
    assert.notEqual(msg, fallback, `expected specific message for ${code}`);
  }
});

test("timeLabel protects against invalid timestamps", () => {
  assert.equal(timeLabel(""), "—");
  assert.equal(timeLabel("invalid-date"), "—");
  assert.notEqual(timeLabel("2026-05-01T08:30:00Z"), "—");
});

test("computeBackoffDelay grows exponentially and respects upper bound", () => {
  assert.equal(DEFAULT_POLL_MAX_RETRIES, 4);
  assert.equal(computeBackoffDelay(1), 1500);
  assert.equal(computeBackoffDelay(2), 3000);
  assert.equal(computeBackoffDelay(3), 6000);
  assert.equal(computeBackoffDelay(4), 12000);
  assert.equal(computeBackoffDelay(5), 15000);
  assert.equal(computeBackoffDelay(10), 15000);
  assert.equal(computeBackoffDelay(0, { baseMs: 2000, maxMs: 10000 }), 2000);
  assert.equal(computeBackoffDelay(3, { baseMs: 2000, maxMs: 10000 }), 8000);
  assert.equal(computeBackoffDelay(4, { baseMs: 2000, maxMs: 10000 }), 10000);
});

test("classifyPollingError separates explicit HTTP 4xx/5xx from transient network/timeout and abort", () => {
  const err503 = new LiteratureRequestError("回答保存失败，请重新提交问题。", {
    status: 503,
    requestId: "req-503",
  });
  assert.deepEqual(classifyPollingError(err503), {
    kind: "http",
    status: 503,
    requestId: "req-503",
  });

  const err404 = new LiteratureRequestError("没有找到这条问答记录。", {
    status: 404,
    requestId: "req-404",
  });
  assert.deepEqual(classifyPollingError(err404), {
    kind: "http",
    status: 404,
    requestId: "req-404",
  });

  const abortErr = Object.assign(new Error("aborted"), { name: "AbortError" });
  assert.deepEqual(classifyPollingError(abortErr), { kind: "abort" });
  assert.deepEqual(classifyPollingError(abortErr, { timedOut: true }), {
    kind: "transient",
  });

  assert.deepEqual(classifyPollingError(new TypeError("Failed to fetch")), {
    kind: "transient",
  });

  const unreadable200 = new LiteratureRequestError("响应无法读取", {
    status: 200,
    requestId: "req-200",
    transient: true,
  });
  assert.deepEqual(classifyPollingError(unreadable200), {
    kind: "transient",
    status: 200,
    requestId: "req-200",
  });

  assert.equal(
    formatErrorWithRequestId("失败", "abc123"),
    "失败（请求编号：abc123）",
  );
  assert.equal(
    formatErrorWithRequestId("失败（请求编号：abc123）", "abc123"),
    "失败（请求编号：abc123）",
  );
});

test("parseSseFrames handles chunked frames, CRLF, keepalive comments, and multi-line data", () => {
  const first = parseSseFrames(": keepalive\r\n\r\nevent: progress\r\ndata: {\"phase\":\"planning\"}\r\n\r\nevent: prog");
  assert.deepEqual(first.events, [{ event: "progress", data: '{"phase":"planning"}' }]);
  assert.equal(first.remainder, "event: prog");

  const second = parseSseFrames(`${first.remainder}ress\ndata: line1\ndata: line2\n\n`);
  assert.deepEqual(second.events, [{ event: "progress", data: "line1\nline2" }]);
  assert.equal(second.remainder, "");
});

test("streamLiteratureRecord dispatches progress and complete events across stream chunks", async () => {
  const originalFetch = globalThis.fetch;
  const encoder = new TextEncoder();
  try {
    const chunks = [
      ': keepalive\n\nevent: progress\ndata: {"phase":"investigating","headline":"查看实验数据视图结构",',
      '"elapsed_ms":800,"evidence_count":0,"tasks":[],"steps":[]}\n\n',
      'event: complete\ndata: {"id":"rec-1","question":"Q","status":"answered","created_at":"2026-05-01T00:00:00Z","completed_at":"2026-05-01T00:00:02Z","latency_ms":2000,"reason_code":null,"result":{"status":"answered","answer":"ok","citations":[],"latency_ms":2000}}\n\n',
    ];
    globalThis.fetch = async () =>
      new Response(
        new ReadableStream({
          start(controller) {
            for (const c of chunks) controller.enqueue(encoder.encode(c));
            controller.close();
          },
        }),
        { status: 200, headers: { "Content-Type": "text/event-stream" } },
      );

    const progressEvents = [];
    let completedRecord = null;
    const outcome = await streamLiteratureRecord("rec-1", {
      onProgress: (p) => progressEvents.push(p),
      onComplete: (r) => {
        completedRecord = r;
      },
    });
    assert.equal(outcome, "completed");
    assert.equal(progressEvents.length, 1);
    assert.equal(progressEvents[0].headline, "查看实验数据视图结构");
    assert.equal(completedRecord?.id, "rec-1");
    assert.equal(completedRecord?.status, "answered");

    globalThis.fetch = async () =>
      new Response(
        JSON.stringify({ detail: "没有找到这条问答记录。" }),
        { status: 404, headers: { "Content-Type": "application/json" } },
      );
    await assert.rejects(
      () => streamLiteratureRecord("missing"),
      (err) => err instanceof LiteratureRequestError && err.status === 404,
    );
  } finally {
    globalThis.fetch = originalFetch;
  }
});
