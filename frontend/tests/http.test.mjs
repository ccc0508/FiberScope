import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import ts from "typescript";

const httpSource = ts.transpile(
  readFileSync(new URL("../src/http.ts", import.meta.url), "utf8"),
  { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.ES2022 },
);

const {
  HttpError,
  describeHttpError,
  downloadBlob,
  filenameFromContentDisposition,
  httpArrayBuffer,
  httpFetch,
  httpJson,
  isAbortError,
} = await import(
  `data:text/javascript;base64,${Buffer.from(httpSource).toString("base64")}`
);

test("httpJson sends JSON body and parses successful responses", async () => {
  const originalFetch = globalThis.fetch;
  let capturedInit;
  try {
    globalThis.fetch = async (_url, init) => {
      capturedInit = init;
      return new Response(JSON.stringify({ ok: true, count: 3 }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    };

    const data = await httpJson("/api/v1/demo", { json: { q: "fiber" } });
    assert.deepEqual(data, { ok: true, count: 3 });
    assert.equal(capturedInit.method, "POST");
    assert.equal(capturedInit.credentials, "same-origin");
    assert.equal(capturedInit.headers["Content-Type"], "application/json");
    assert.equal(capturedInit.body, JSON.stringify({ q: "fiber" }));
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test("httpJson extracts status, code, message and requestId from error envelopes and headers", async () => {
  const originalFetch = globalThis.fetch;
  try {
    globalThis.fetch = async () =>
      new Response(
        JSON.stringify({
          error: {
            code: "SERVICE_UNAVAILABLE",
            message: "存储服务繁忙，请稍后再试。",
            request_id: "req-503-body",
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
      () => httpJson("/api/v1/fail"),
      (err) => {
        assert.ok(err instanceof HttpError);
        assert.equal(err.status, 503);
        assert.equal(err.code, "SERVICE_UNAVAILABLE");
        assert.equal(err.requestId, "req-503-body");
        assert.equal(err.transient, false);
        assert.equal(err.timedOut, false);
        assert.equal(
          describeHttpError(err),
          "存储服务繁忙，请稍后再试。（请求编号：req-503-body）",
        );
        return true;
      },
    );

    globalThis.fetch = async () =>
      new Response(JSON.stringify({ detail: "资源不存在。" }), {
        status: 404,
        headers: {
          "Content-Type": "application/json",
          "X-Request-ID": "req-404-hdr",
        },
      });

    await assert.rejects(
      () => httpJson("/api/v1/missing"),
      (err) => {
        assert.ok(err instanceof HttpError);
        assert.equal(err.status, 404);
        assert.equal(err.requestId, "req-404-hdr");
        assert.equal(err.message, "资源不存在。");
        return true;
      },
    );

    globalThis.fetch = async () =>
      new Response("not-json", {
        status: 200,
        headers: { "X-Request-ID": "req-200-bad" },
      });

    await assert.rejects(
      () => httpJson("/api/v1/corrupt"),
      (err) => {
        assert.ok(err instanceof HttpError);
        assert.equal(err.status, 200);
        assert.equal(err.requestId, "req-200-bad");
        assert.equal(err.transient, true);
        return true;
      },
    );
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test("httpJson handles timeout, caller abort, and network errors distinctly", async () => {
  const originalFetch = globalThis.fetch;
  try {
    let fetchAborted = false;
    globalThis.fetch = async (_url, init) =>
      await new Promise((_resolve, reject) => {
        init?.signal?.addEventListener("abort", () => {
          fetchAborted = true;
          reject(new DOMException("Aborted", "AbortError"));
        });
      });

    await assert.rejects(
      () => httpJson("/api/v1/slow", { timeoutMs: 25 }),
      (err) => {
        assert.ok(err instanceof HttpError);
        assert.equal(err.timedOut, true);
        assert.equal(err.transient, true);
        assert.equal(err.code, "timeout");
        return true;
      },
    );
    assert.equal(fetchAborted, true);

    const caller = new AbortController();
    const pending = httpJson("/api/v1/cancel", {
      signal: caller.signal,
      timeoutMs: 5000,
    });
    caller.abort();
    await assert.rejects(pending, (err) => {
      assert.equal(err instanceof HttpError, false);
      assert.equal(isAbortError(err), true);
      return true;
    });

    globalThis.fetch = async () => {
      throw new TypeError("Failed to fetch");
    };
    await assert.rejects(
      () => httpFetch("/api/v1/down"),
      (err) => {
        assert.ok(err instanceof HttpError);
        assert.equal(err.transient, true);
        assert.equal(err.timedOut, false);
        assert.equal(err.code, "network_error");
        return true;
      },
    );
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test("filenameFromContentDisposition parses RFC 5987, quoted, bare and sanitizes paths", () => {
  assert.equal(
    filenameFromContentDisposition('attachment; filename="confirmed-literature-data.csv"'),
    "confirmed-literature-data.csv",
  );
  assert.equal(
    filenameFromContentDisposition(
      "attachment; filename=\"fallback.jsonl\"; filename*=UTF-8''%E6%96%87%E7%8C%AE%E9%97%AE%E7%AD%94.jsonl",
    ),
    "文献问答.jsonl",
  );
  assert.equal(
    filenameFromContentDisposition("attachment; filename=../../secret.csv"),
    "secret.csv",
  );
  assert.equal(filenameFromContentDisposition(null), undefined);
});

test("downloadBlob saves blob via anchor + URL.revokeObjectURL and surfaces 404/503 with requestId", async () => {
  const originalFetch = globalThis.fetch;
  const originalDocument = globalThis.document;
  const originalCreateObjectURL = URL.createObjectURL;
  const originalRevokeObjectURL = URL.revokeObjectURL;

  try {
    let clickedAnchor = null;
    let revokedUrl = null;
    let appended = false;
    let removed = false;

    URL.createObjectURL = () => "blob:fiberscope-test";
    URL.revokeObjectURL = (href) => {
      revokedUrl = href;
    };
    globalThis.document = {
      createElement(tag) {
        assert.equal(tag, "a");
        const el = {
          href: "",
          download: "",
          rel: "",
          style: {},
          click() {
            clickedAnchor = { href: el.href, download: el.download, rel: el.rel };
          },
          remove() {
            removed = true;
          },
        };
        return el;
      },
      body: {
        appendChild() {
          appended = true;
        },
      },
    };

    globalThis.fetch = async () =>
      new Response('{"q":"ok"}\n', {
        status: 200,
        headers: {
          "Content-Type": "application/x-ndjson",
          "Content-Disposition": 'attachment; filename="literature-qa.jsonl"',
          "X-Request-ID": "req-dl-200",
        },
      });

    const result = await downloadBlob("/api/v1/literature/history/export", {
      filename: "fallback.jsonl",
    });
    assert.equal(result.filename, "literature-qa.jsonl");
    assert.equal(result.requestId, "req-dl-200");
    assert.ok(result.size > 0);
    assert.equal(appended, true);
    assert.equal(removed, true);
    assert.deepEqual(clickedAnchor, {
      href: "blob:fiberscope-test",
      download: "literature-qa.jsonl",
      rel: "noopener",
    });
    await new Promise((resolve) => setTimeout(resolve, 10));
    assert.equal(revokedUrl, "blob:fiberscope-test");

    // Fallback filename when Content-Disposition is omitted
    let savedName = "";
    globalThis.fetch = async () =>
      new Response("a,b\n1,2\n", {
        status: 200,
        headers: { "Content-Type": "text/csv" },
      });
    const fallbackResult = await downloadBlob("/api/v1/export.csv", {
      filename: "confirmed-literature-data.csv",
      save: (_blob, name) => {
        savedName = name;
      },
    });
    assert.equal(fallbackResult.filename, "confirmed-literature-data.csv");
    assert.equal(savedName, "confirmed-literature-data.csv");

    // 404 JSON error does not invoke save and preserves requestId
    let saveCalled = false;
    globalThis.fetch = async () =>
      new Response(
        JSON.stringify({
          error: {
            code: "NOT_FOUND",
            message: "没有可导出的已确认记录。",
            request_id: "req-export-404",
          },
        }),
        {
          status: 404,
          headers: { "Content-Type": "application/json" },
        },
      );

    await assert.rejects(
      () =>
        downloadBlob("/api/v1/literature/extractions/t1/confirmed?format=csv", {
          save: () => {
            saveCalled = true;
          },
        }),
      (err) => {
        assert.ok(err instanceof HttpError);
        assert.equal(err.status, 404);
        assert.equal(err.code, "NOT_FOUND");
        assert.equal(err.requestId, "req-export-404");
        assert.equal(err.message, "没有可导出的已确认记录。");
        return true;
      },
    );
    assert.equal(saveCalled, false);

    // 503 JSON error preserves requestId
    globalThis.fetch = async () =>
      new Response(
        JSON.stringify({
          error: {
            code: "EXPORT_UNAVAILABLE",
            message: "导出服务暂不可用。",
            request_id: "req-export-503",
          },
        }),
        {
          status: 503,
          headers: { "Content-Type": "application/json" },
        },
      );

    await assert.rejects(
      () =>
        downloadBlob("/api/v1/literature/history/export", {
          save: () => {
            saveCalled = true;
          },
        }),
      (err) => {
        assert.ok(err instanceof HttpError);
        assert.equal(err.status, 503);
        assert.equal(err.requestId, "req-export-503");
        return true;
      },
    );
    assert.equal(saveCalled, false);

    // Timeout and caller abort during download
    globalThis.fetch = async (_url, init) =>
      await new Promise((_resolve, reject) => {
        init?.signal?.addEventListener("abort", () =>
          reject(new DOMException("Aborted", "AbortError")),
        );
      });

    await assert.rejects(
      () => downloadBlob("/api/v1/export-slow", { timeoutMs: 25, save: () => {} }),
      (err) => {
        assert.ok(err instanceof HttpError);
        assert.equal(err.timedOut, true);
        assert.equal(err.transient, true);
        return true;
      },
    );

    const abortController = new AbortController();
    const abortedDownload = downloadBlob("/api/v1/export-cancel", {
      signal: abortController.signal,
      timeoutMs: 5000,
      save: () => {},
    });
    abortController.abort();
    await assert.rejects(abortedDownload, (err) => {
      assert.equal(err instanceof HttpError, false);
      assert.equal(isAbortError(err), true);
      return true;
    });
  } finally {
    globalThis.fetch = originalFetch;
    globalThis.document = originalDocument;
    URL.createObjectURL = originalCreateObjectURL;
    URL.revokeObjectURL = originalRevokeObjectURL;
  }
});

test("response-body streaming respects timeout and caller abort after headers arrive", async () => {
  const originalFetch = globalThis.fetch;
  try {
    // 1. downloadBlob timeout during response.blob() aborts the fetch signal too
    let blobSignal;
    globalThis.fetch = async (_url, init) => {
      blobSignal = init?.signal;
      return {
        ok: true,
        status: 200,
        headers: new Headers({ "Content-Disposition": 'attachment; filename="slow.csv"' }),
        blob: () =>
          new Promise((_resolve, reject) => {
            init?.signal?.addEventListener("abort", () =>
              reject(new DOMException("Aborted", "AbortError")),
            );
          }),
      };
    };

    await assert.rejects(
      () => downloadBlob("/api/v1/slow-blob", { timeoutMs: 25, save: () => {} }),
      (err) => {
        assert.ok(err instanceof HttpError);
        assert.equal(err.timedOut, true);
        assert.equal(err.transient, true);
        assert.equal(err.code, "timeout");
        return true;
      },
    );
    assert.equal(blobSignal?.aborted, true, "fetch signal must abort when blob streaming times out");

    // 2. downloadBlob caller abort during response.blob()
    let cancelBlobSignal;
    const blobCaller = new AbortController();
    globalThis.fetch = async (_url, init) => {
      cancelBlobSignal = init?.signal;
      return {
        ok: true,
        status: 200,
        headers: new Headers(),
        blob: () => new Promise(() => {}),
      };
    };
    const pendingBlob = downloadBlob("/api/v1/cancel-blob", {
      signal: blobCaller.signal,
      timeoutMs: 5000,
      save: () => {},
    });
    await new Promise((resolve) => setTimeout(resolve, 10));
    blobCaller.abort();
    await assert.rejects(pendingBlob, (err) => {
      assert.equal(err instanceof HttpError, false);
      assert.equal(isAbortError(err), true);
      return true;
    });
    assert.equal(cancelBlobSignal?.aborted, true, "fetch signal must abort when caller cancels blob download");

    // 3. httpJson timeout during response.json()
    let jsonSignal;
    globalThis.fetch = async (_url, init) => {
      jsonSignal = init?.signal;
      return {
        ok: true,
        status: 200,
        headers: new Headers({ "Content-Type": "application/json" }),
        json: () => new Promise(() => {}),
      };
    };
    await assert.rejects(
      () => httpJson("/api/v1/slow-json", { timeoutMs: 25 }),
      (err) => {
        assert.ok(err instanceof HttpError);
        assert.equal(err.timedOut, true);
        assert.equal(err.transient, true);
        assert.equal(err.code, "timeout");
        return true;
      },
    );
    assert.equal(jsonSignal?.aborted, true, "fetch signal must abort when json reading times out");

    // 4. httpArrayBuffer timeout + caller abort during response.arrayBuffer()
    let bufSignal;
    globalThis.fetch = async (_url, init) => {
      bufSignal = init?.signal;
      return {
        ok: true,
        status: 200,
        headers: new Headers({ "Content-Type": "application/pdf" }),
        arrayBuffer: () => new Promise(() => {}),
      };
    };
    await assert.rejects(
      () => httpArrayBuffer("/api/v1/slow-pdf", { timeoutMs: 25 }),
      (err) => {
        assert.ok(err instanceof HttpError);
        assert.equal(err.timedOut, true);
        assert.equal(err.transient, true);
        return true;
      },
    );
    assert.equal(bufSignal?.aborted, true, "fetch signal must abort when arrayBuffer streaming times out");

    let cancelBufSignal;
    const pdfCaller = new AbortController();
    globalThis.fetch = async (_url, init) => {
      cancelBufSignal = init?.signal;
      return {
        ok: true,
        status: 200,
        headers: new Headers({ "Content-Type": "application/pdf" }),
        arrayBuffer: () => new Promise(() => {}),
      };
    };
    const pendingPdf = httpArrayBuffer("/api/v1/cancel-pdf", {
      signal: pdfCaller.signal,
      timeoutMs: 5000,
    });
    await new Promise((resolve) => setTimeout(resolve, 10));
    pdfCaller.abort();
    await assert.rejects(pendingPdf, (err) => {
      assert.equal(err instanceof HttpError, false);
      assert.equal(isAbortError(err), true);
      return true;
    });
    assert.equal(cancelBufSignal?.aborted, true, "fetch signal must abort when caller cancels arrayBuffer");
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test("export pages use downloadBlob instead of window.location.assign and share http.ts", () => {
  for (const rel of [
    "../src/pages/LiteratureData.vue",
    "../src/components/LiteratureHistory.vue",
  ]) {
    const content = readFileSync(new URL(rel, import.meta.url), "utf8");
    assert.equal(
      content.includes("window.location.assign"),
      false,
      `${rel} must not use window.location.assign for downloads`,
    );
    assert.equal(
      content.includes("downloadBlob("),
      true,
      `${rel} must use downloadBlob()`,
    );
  }

  for (const rel of [
    "../src/api.ts",
    "../src/literature.ts",
    "../src/extraction.ts",
    "../src/prediction.ts",
    "../src/pages/Evaluation.vue",
    "../src/pages/LiteratureReader.vue",
    "../src/pages/LiteratureData.vue",
  ]) {
    const content = readFileSync(new URL(rel, import.meta.url), "utf8");
    assert.equal(
      /\bfetch\s*\(/.test(content),
      false,
      `${rel} should route network requests through http.ts instead of raw fetch()`,
    );
  }
});
