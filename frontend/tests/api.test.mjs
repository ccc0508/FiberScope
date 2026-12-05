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

const apiSource = ts.transpile(
  readFileSync(new URL("../src/api.ts", import.meta.url), "utf8"),
  { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.ES2022 },
).replace('from "./urls"', `from "${urlsModule}"`).replace('from "./http"', `from "${httpModule}"`);

const { ApiError, getAllPages } = await import(
  `data:text/javascript;base64,${Buffer.from(apiSource).toString("base64")}`
);

function jsonResponse(payload, status = 200) {
  return new Response(JSON.stringify(payload), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

test("getAllPages fetches all pages sequentially and preserves query params", async () => {
  const originalFetch = globalThis.fetch;
  const seenUrls = [];
  try {
    globalThis.fetch = async (url) => {
      seenUrls.push(String(url));
      const parsed = new URL(String(url), "http://localhost");
      const page = Number(parsed.searchParams.get("page"));
      return jsonResponse({
        data: [{ id: (page - 1) * 2 + 1 }, { id: (page - 1) * 2 + 2 }],
        pagination: { page, page_size: 2, total: 6, total_pages: 3 },
        meta: { view: "samples", notes: [] },
      });
    };

    const rows = await getAllPages(
      "samples",
      { sample_type: "softwood" },
      { pageSize: 2 },
    );
    assert.deepEqual(
      rows.map((r) => r.id),
      [1, 2, 3, 4, 5, 6],
    );
    assert.equal(seenUrls.length, 3);
    assert.match(seenUrls[0], /sample_type=softwood/);
    assert.match(seenUrls[0], /page=1/);
    assert.match(seenUrls[0], /page_size=2/);
    assert.match(seenUrls[1], /page=2/);
    assert.match(seenUrls[2], /page=3/);
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test("getAllPages handles single-page and empty total_pages responses", async () => {
  const originalFetch = globalThis.fetch;
  let calls = 0;
  try {
    globalThis.fetch = async () => {
      calls++;
      return jsonResponse({
        data: [{ id: 1 }],
        pagination: { page: 1, page_size: 500, total: 1, total_pages: 0 },
        meta: { view: "samples", notes: [] },
      });
    };

    const rows = await getAllPages("samples");
    assert.deepEqual(rows, [{ id: 1 }]);
    assert.equal(calls, 1);
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test("getAllPages stops immediately when AbortSignal aborts between pages", async () => {
  const originalFetch = globalThis.fetch;
  const controller = new AbortController();
  let calls = 0;
  try {
    globalThis.fetch = async (_url, init) => {
      calls++;
      if (init?.signal?.aborted) {
        throw new DOMException("Aborted", "AbortError");
      }
      if (calls === 1) {
        controller.abort();
        return jsonResponse({
          data: [{ id: 1 }],
          pagination: { page: 1, page_size: 1, total: 3, total_pages: 3 },
          meta: { view: "samples", notes: [] },
        });
      }
      throw new Error("should not fetch page 2 after abort");
    };

    await assert.rejects(
      () => getAllPages("samples", {}, controller.signal),
      (err) => err && !(err instanceof ApiError),
    );
    assert.equal(calls, 1);
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test("getAllPages throws ApiError when overall timeout expires", async () => {
  const originalFetch = globalThis.fetch;
  let abortedInFetch = false;
  try {
    globalThis.fetch = async (_url, init) =>
      await new Promise((_resolve, reject) => {
        init?.signal?.addEventListener("abort", () => {
          abortedInFetch = true;
          reject(new DOMException("Timed out", "AbortError"));
        });
      });

    await assert.rejects(
      () => getAllPages("samples", {}, { timeoutMs: 25, perPageTimeoutMs: 5000 }),
      (err) => {
        assert.ok(err instanceof ApiError);
        assert.match(err.message, /超时/);
        return true;
      },
    );
    assert.equal(abortedInFetch, true);
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test("getAllPages propagates server ApiError with requestId on later pages", async () => {
  const originalFetch = globalThis.fetch;
  try {
    globalThis.fetch = async (url) => {
      const page = Number(new URL(String(url), "http://localhost").searchParams.get("page"));
      if (page === 1) {
        return jsonResponse({
          data: [{ id: 1 }],
          pagination: { page: 1, page_size: 1, total: 2, total_pages: 2 },
          meta: { view: "beating", notes: [] },
        });
      }
      return jsonResponse(
        { error: { message: "数据库查询失败", request_id: "req-p2-err" } },
        500,
      );
    };

    await assert.rejects(
      () => getAllPages("beating"),
      (err) => {
        assert.ok(err instanceof ApiError);
        assert.equal(err.message, "数据库查询失败");
        assert.equal(err.requestId, "req-p2-err");
        return true;
      },
    );
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test("getAllPages respects maxPages upper bound", async () => {
  const originalFetch = globalThis.fetch;
  let calls = 0;
  try {
    globalThis.fetch = async (url) => {
      calls++;
      const page = Number(new URL(String(url), "http://localhost").searchParams.get("page"));
      return jsonResponse({
        data: [{ page }],
        pagination: { page, page_size: 1, total: 999999, total_pages: 999999 },
        meta: { view: "samples", notes: [] },
      });
    };

    const rows = await getAllPages("samples", {}, { maxPages: 4 });
    assert.equal(calls, 4);
    assert.deepEqual(
      rows.map((r) => r.page),
      [1, 2, 3, 4],
    );
  } finally {
    globalThis.fetch = originalFetch;
  }
});
