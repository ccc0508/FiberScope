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
  citationTitle,
  failureReasonMessage,
  failureReasonMessages,
  formatLiteratureError,
  literatureRequest,
  parseCalculationExcerpt,
  queryHeadings,
  parseQueryExcerpt,
  parseSseFrames,
  streamLiteratureRecord,
  timeLabel,
  viewLabel,
} = await import(
  `data:text/javascript;base64,${Buffer.from(literatureSource).toString("base64")}`
);

const markdownSource = ts.transpile(
  readFileSync(new URL("../src/answerMarkdown.ts", import.meta.url), "utf8"),
  { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.ES2022 },
).replace('from "markdown-it"', 'from "' + import.meta.resolve("markdown-it") + '"');
const { answerBlocks, parseInline } = await import(
  "data:text/javascript;base64," + Buffer.from(markdownSource).toString("base64")
);

const pollingSource = ts.transpile(
  readFileSync(new URL("../src/pollingBackoff.ts", import.meta.url), "utf8"),
  { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.ES2022 },
);
const {
  DEFAULT_POLL_MAX_RETRIES,
  intakeRetryDelay,
  classifyPollingError,
  computeBackoffDelay,
  formatErrorWithRequestId,
} = await import(
  `data:text/javascript;base64,${Buffer.from(pollingSource).toString("base64")}`
);

test("intake status retries transient failures with bounded backoff", () => {
  for (const error of [new TypeError("network"), { transient: true }, { status: 408 }, { status: 429 }, { status: 503 }]) {
    assert.deepEqual([1, 2, 3, 4, 5].map(n => intakeRetryDelay(error, n)),
      [3000, 6000, 12000, 15000, undefined]);
  }
});

test("intake polling stops on abort, auth or invalid requests", () => {
  for (const error of [{ name: "AbortError" }, { status: 401 }, { status: 403 }, { status: 422 }]) {
    assert.equal(intakeRetryDelay(error, 1), undefined);
  }
});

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

test("answerBlocks parses headings, loose lists, GFM tables, quotes, code fences and inline citations safely", () => {
  const md = [
    "# 本地打浆转数与打浆度趋势",
    "",
    "数据来源：本地视图 `fiber.v_beating_analysis`，**每个转数只有 1 条观测** [1]。",
    "",
    "## 1. 阔叶木浆",
    "",
    "- 0 转 11.5 °SR [1]",
    "",
    "- 中段上升：*5000 转* 27.0 °SR [1]",
    "",
    "| 浆种 | 转数 | 打浆度 |",
    "| :--- | ---: | :---: |",
    "| 阔叶木 | 10000 | **46.5** [1] |",
    "",
    "> 注意：`2 * 3` 保持原样 <script>alert(1)</script>",
    "",
    "```sql",
    "SELECT 1;",
    "```",
    "",
    "---",
  ].join("\n");

  const blocks = answerBlocks(md);
  assert.deepEqual(
    blocks.map((b) => b.type),
    ["heading", "paragraph", "heading", "list", "table", "quote", "code", "hr"],
  );
  assert.equal(blocks[0].level, 1);
  assert.equal(blocks[0].parts[0].text, "本地打浆转数与打浆度趋势");
  assert.equal(blocks[2].level, 2);
  // Loose list items separated by blank line merge into one list block
  assert.equal(blocks[3].ordered, false);
  assert.equal(blocks[3].items.length, 2);
  assert.ok(blocks[3].items[1][0].lines[0].some((p) => p.em && p.text === "5000 转"));
  assert.ok(blocks[3].items[1][0].lines[0].some((p) => p.cite && p.text === "[1]"));
  // Table preserves alignments and inline bold + citation
  assert.deepEqual(blocks[4].alignments, ["left", "right", "center"]);
  assert.equal(blocks[4].rows.length, 1);
  assert.ok(blocks[4].rows[0][2].some((p) => p.strong && p.text === "46.5"));
  assert.ok(blocks[4].rows[0][2].some((p) => p.cite && p.text === "[1]"));
  // Inline math multiplication with spaces is not mistaken for italic, and raw HTML stays text
  const quoteParts = blocks[5].blocks[0].lines[0];
  assert.ok(quoteParts.some((p) => p.code && p.text === "2 * 3"));
  assert.ok(quoteParts.some((p) => !p.code && p.text.includes("<script>")));
  assert.equal(blocks[6].lang, "sql");
  assert.equal(blocks[6].text, "SELECT 1;");

  // Plain multiplication outside backticks stays literal
  const mulParts = parseInline("计算 2 * 3 = 6");
  assert.equal(mulParts.some((p) => p.em), false);
});

test("citationTitle and parseCalculationExcerpt streamline all citation kinds", () => {
  assert.equal(viewLabel("fiber.v_beating_analysis"), "打浆实验数据");
  assert.equal(
    citationTitle({
      kind: "experiment_query",
      document_id: "",
      filename: "实验数据库查询 · fiber.v_beating_analysis",
    }),
    "打浆实验数据",
  );
  assert.equal(
    citationTitle({
      kind: "source_text",
      document_id: "doc1",
      filename: "Li-2020-PFI-refining.pdf",
    }),
    "Li-2020-PFI-refining",
  );
  assert.equal(
    citationTitle({
      kind: "calculation",
      document_id: "",
      filename: "计算结果（非论文原文）",
    }),
    "派生计算（非论文原文）",
  );
  assert.deepEqual(
    parseCalculationExcerpt(
      "初值：40；终值：50；单位：N·m/g；差值：10；相对变化：25%。公式：(final-initial)/initial*100",
    ),
    {
      items: [
        { label: "初值", value: "40" },
        { label: "终值", value: "50" },
        { label: "单位", value: "N·m/g" },
        { label: "差值", value: "10" },
        { label: "相对变化", value: "25%" },
      ],
      formula: "(final-initial)/initial*100",
    },
  );
});

const visible = (parts) => parts.map(p => p.text + (p.after ?? "")).join("");

test("numeric comparisons and chained multiplication remain literal alongside Markdown", () => {
  const expression = "2*3*4 = 24，1.2*10*5 = 60，2 * 3，(2+1)*3*4，x*y*z";
  assert.equal(visible(parseInline(expression)), expression);
  assert.equal(visible(parseInline("**2*3*4** [1]。")), "2*3*4 [1]。");
  assert.ok(parseInline("*斜体*").some(p => p.em));
  const md = [">=40 N·m/g [1]", ">50% 为高组", "> 0.5", ">-1.2", "> 注意：不要外推"];
  const blocks = answerBlocks(md.join("\n"));
  assert.deepEqual(blocks.slice(0, 4).map(b => visible(b.lines[0])), md.slice(0, 4));
  assert.equal(blocks[4].type, "quote");
  assert.ok(blocks[0].lines[0].at(-1).cite);
  assert.equal(answerBlocks("~~~txt\n>50%\n2*3*4 [1]\n~~~")[0].text, ">50%\n2*3*4 [1]");
});

test("table overflow preserves absolute values, code pipes and trailing citations", () => {
  const rows = answerBlocks([
    "| 样品 | 绝对差 | 来源 |", "|---|---|---|", "| A | |x-y| | [1] |",
    "| B | \\|x-y\\| | [2] |", "| C | 多出 | 一列 | [3] |",
    "| D | `x|y` | [4] |", "| E | | [5] |",
  ].join("\n"))[0].rows;
  assert.deepEqual(rows[0].map(visible), ["A", "|x-y|", "[1]"]);
  assert.deepEqual(rows[1].map(visible), ["B", "|x-y|", "[2]"]);
  assert.deepEqual(rows[2].map(visible), ["| C | 多出 | 一列 | [3] |"]);
  assert.deepEqual(rows[3].map(visible), ["D", "x|y", "[4]"]);
  assert.deepEqual(rows[4].map(visible), ["E", "", "[5]"]);
  rows.forEach((row, i) => assert.ok(row.flat().some(p => p.cite && p.text === "[" + (i + 1) + "]")));
});

test("ordered and mixed sublists have independent counters and retain citations", () => {
  const [list] = answerBlocks("1. 组一\n   1. 子项 [1]\n      - 详情\n2. 组二");
  assert.equal(list.items.length, 2);
  const inner = list.items[0][1];
  assert.equal(inner.ordered, true);
  assert.equal(inner.start, 1);
  assert.equal(inner.items[0][1].ordered, false);
  assert.ok(inner.items[0][0].lines[0].some(p => p.cite));
  assert.equal(answerBlocks("3. 起始")[0].start, 3);
});

test("translated SQL headers disambiguate aliases, including duplicate aliases", () => {
  const columns = ["sw_tensile", "hw_tensile", "width", "x", "x"];
  const parsed = parseQueryExcerpt(JSON.stringify({
    columns, rows: [], column_metadata: columns.map((name, position) => ({
      name, position, description: position === 2 ? "宽度" : "抗张指数",
    })),
  }));
  assert.deepEqual(queryHeadings(parsed).map(h => h.displayName), [
    "抗张指数 · sw_tensile", "抗张指数 · hw_tensile", "宽度", "抗张指数 · x · 第 4 列", "抗张指数 · x · 第 5 列",
  ]);
});

const exportSource = ts.transpile(
  readFileSync(new URL("../src/qaExport.ts", import.meta.url), "utf8"),
  { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.ES2022 },
).replace('from "./literature"', 'from "data:text/javascript;base64,' + Buffer.from(literatureSource).toString("base64") + '"')
 .replace('from "./http"', 'from "' + httpModule + '"');
const { researchNote, queryCsv, copyText } = await import(
  "data:text/javascript;base64," + Buffer.from(exportSource).toString("base64")
);

test("notes distinguish per-turn citations and preserve original Markdown and code", () => {
  const paper = { ref: "[1]", kind: "source_image", filename: "PFI.pdf", page_start: 3,
    visual_assets: [{ label: "Figure 2", page: 3 }], excerpt: "图中数据" };
  const sql = { ref: "[1]", kind: "experiment_query", filename: "实验数据库查询",
    excerpt: JSON.stringify({ columns: ["x"], rows: [[0]], truncated: true, sql: "SELECT 0" }) };
  const turns = [paper, sql].map((source, i) => ({
    turn_index: i + 1, status: "answered", question: "哪些数据？", created_at: "2026-04-01",
    result: { answer: "**数据** [1]，代码 `[1]`", citations: [source] },
  }));
  const text = researchNote(turns, "数据笔记");
  assert.ok(text.includes("**数据** [1-1]，代码 `[1]`"));
  assert.ok(text.includes("**数据** [2-1]，代码 `[1]`"));
  assert.ok(text.includes("#### [1-1] 原文图像 · PFI.pdf · PDF 第 3 页 · Figure 2"));
  assert.ok(text.includes("#### [2-1] 实验数据库查询"));
  assert.ok(text.includes("SELECT 0") && text.includes("已截断") && text.includes("| 0 |"));
  assert.ok(copyText(turns[0]).startsWith(turns[0].result.answer));
  assert.ok(copyText(turns[0], "数据 [1]").includes("PFI.pdf"));
  assert.ok(!copyText(turns[0], "数据 [1]").includes("**"));
});

test("image sources with identical labels and pages retain document and asset IDs", () => {
  const citations = ["a", "b"].map((key, i) => ({
    ref: "[" + (i + 1) + "]", kind: "source_image", filename: "Figure 3", document_id: "doc-" + key,
    page_start: 4, visual_assets: [{ label: "Figure 3", page: 4, id: "asset-" + key }],
  }));
  const turn = { status: "answered", result: { answer: "对比 [1] [2]", citations } };
  for (const text of [researchNote([turn], "对比"), copyText(turn)]) {
    for (const key of ["a", "b"]) {
      assert.ok(text.includes("文献 ID doc-" + key + " · Figure 3 第 4 页 图片 ID asset-" + key));
    }
  }
});

test("CSV exports quote cells, protect formulas and disclose truncated query results", () => {
  const query = parseQueryExcerpt(JSON.stringify({
    columns: ["x", "y"], rows: [[-1.5, "=SUM(1,2)"], [0, null], [1, '+a,"b"\nline']], truncated: true,
    column_metadata: [{ name: "x", position: 0, unit: "mm", unit_status: "tentative" }],
  }));
  const csv = queryCsv(query);
  assert.ok(csv.startsWith('\uFEFF"x (mm，单位暂定)"'));
  assert.ok(csv.includes('"-1.5","\'=SUM(1,2)","已截断"'));
  assert.ok(csv.includes('"0","","已截断"'));
  assert.ok(csv.includes('"\'+a,""b""\nline"'));
});
