import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { chromium } from "playwright";
import { apiPrefix, normalizeBasePath, normalizeBaseUrl, routeUrl } from "./smoke-helpers.mjs";

const BASE_URL = normalizeBaseUrl();
const BASE_PATH = normalizeBasePath();
const API_PREFIX = apiPrefix(BASE_PATH);
const urlFor = (route) => routeUrl(route, BASE_URL, BASE_PATH);

// Minimal 1x1 white PNG for ExtractionOriginal page preview mock.
const TINY_PNG = Buffer.from(
  "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+X2dIAAAAASUVORK5CYII=",
  "base64",
);

/** Build a spec-valid 2-page PDF with exact xref byte offsets for pdf.js. */
function buildMinimalTwoPagePdf() {
  const streamBody = "BT /F1 18 Tf 72 700 Td (FiberScope E2E PDF) Tj ET";
  const objects = [
    "1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
    "2 0 obj\n<< /Type /Pages /Kids [3 0 R 4 0 R] /Count 2 >>\nendobj\n",
    "3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 5 0 R /Resources << /Font << /F1 6 0 R >> >> >>\nendobj\n",
    "4 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 5 0 R /Resources << /Font << /F1 6 0 R >> >> >>\nendobj\n",
    `5 0 obj\n<< /Length ${Buffer.byteLength(streamBody, "ascii")} >>\nstream\n${streamBody}\nendstream\nendobj\n`,
    "6 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n",
  ];
  const header = "%PDF-1.4\n";
  const chunks = [Buffer.from(header, "ascii")];
  let offset = chunks[0].length;
  const offsets = [0];
  for (const obj of objects) {
    offsets.push(offset);
    const buf = Buffer.from(obj, "ascii");
    chunks.push(buf);
    offset += buf.length;
  }
  const xrefOffset = offset;
  let xref = `xref\n0 ${offsets.length}\n0000000000 65535 f \n`;
  for (let i = 1; i < offsets.length; i++) {
    xref += `${String(offsets[i]).padStart(10, "0")} 00000 n \n`;
  }
  const trailer =
    `${xref}trailer\n<< /Size ${offsets.length} /Root 1 0 R >>\n` +
    `startxref\n${xrefOffset}\n%%EOF\n`;
  chunks.push(Buffer.from(trailer, "ascii"));
  return Buffer.concat(chunks);
}

const MINIMAL_PDF = buildMinimalTwoPagePdf();

function fulfillJson(route, payload, status = 200, headers = {}) {
  return route.fulfill({
    status,
    contentType: "application/json; charset=utf-8",
    headers,
    body: JSON.stringify(payload),
  });
}

function apiPathAfterPrefix(requestUrl) {
  const { pathname } = new URL(requestUrl);
  if (!pathname.startsWith(API_PREFIX)) return null;
  return pathname.slice(API_PREFIX.length);
}

async function testIntroRoute(context) {
  const page = await context.newPage();
  const pageErrors = [];
  const consoleErrors = [];
  page.on("pageerror", (err) => pageErrors.push(err.message));
  page.on("console", (msg) => {
    if (msg.type() === "error") consoleErrors.push(msg.text());
  });

  await page.route("**/*", async (route) => {
    const rel = apiPathAfterPrefix(route.request().url());
    if (rel === null) return route.continue();

    if (rel === "metadata") {
      return fulfillJson(route, {
        indicators: [
          { key: "fiber_length_weighted_mm", name: "纤维长度", unit: "mm", group: "fiber", scope: ["all"], unit_status: "confirmed" },
          { key: "tensile_index", name: "抗张指数", unit: "N·m/g", group: "paper", scope: ["all"], unit_status: "confirmed" },
        ],
        counts: { samples: 3, beating: 4, blends: 1, "recycled/details": 2, "recycled/cycles": 1, sources: 1 },
        blocks: [{ block_code: "B1", block_name: "回用块 1", block_order: 1, raw_material_grade: "针叶", condition_label: "标准打浆" }],
        notes: ["模拟测试数据"],
        sample_types: { softwood: "针叶木浆", hardwood: "阔叶木浆", blend: "针阔复配" },
      });
    }
    if (rel === "samples") {
      return fulfillJson(route, {
        data: [
          { sample_id: 1, canonical_code: "SW-0", sample_type: "softwood", display_name: "针叶 0r", notes: null, component_count: 1, sw_proportion_pct: 100, hw_proportion_pct: 0, sw_beating_revolutions: 0, hw_beating_revolutions: null, sw_beating_degree_sr: 16, hw_beating_degree_sr: null },
          { sample_id: 2, canonical_code: "HW-0", sample_type: "hardwood", display_name: "阔叶 0r", notes: null, component_count: 1, sw_proportion_pct: 0, hw_proportion_pct: 100, sw_beating_revolutions: null, hw_beating_revolutions: 0, sw_beating_degree_sr: null, hw_beating_degree_sr: 18 },
          { sample_id: 3, canonical_code: "BL-50", sample_type: "blend", display_name: "复配 50/50", notes: null, component_count: 2, sw_proportion_pct: 50, hw_proportion_pct: 50, sw_beating_revolutions: 6000, hw_beating_revolutions: 6000, sw_beating_degree_sr: 42, hw_beating_degree_sr: 40 },
        ],
        pagination: { page: 1, page_size: 500, total: 3, total_pages: 1 },
        meta: { view: "samples", notes: [] },
      });
    }
    if (rel === "lineage") {
      return fulfillJson(route, {
        data: [{ source_id: 1, file_name: "mock.xlsx", sheet_name: "Sheet1", source_row: 2, usage_type: "core", canonical_code: "SW-0" }],
        pagination: { page: 1, page_size: 500, total: 1, total_pages: 1 },
        meta: { view: "lineage", notes: [] },
      });
    }
    if (rel === "recycled/details") {
      return fulfillJson(route, {
        data: [],
        pagination: { page: 1, page_size: 500, total: 0, total_pages: 1 },
        meta: { view: "recycled/details", notes: [] },
      });
    }
    if (rel === "beating") {
      return fulfillJson(route, {
        data: [
          { material_code: "SW", beating_revolutions: 0, beating_degree_sr: 16, fiber_length_weighted_mm: 2.35 },
          { material_code: "SW", beating_revolutions: 12000, beating_degree_sr: 52, fiber_length_weighted_mm: 2.1 },
          { material_code: "HW", beating_revolutions: 0, beating_degree_sr: 18, fiber_length_weighted_mm: 0.92 },
          { material_code: "HW", beating_revolutions: 9000, beating_degree_sr: 50, fiber_length_weighted_mm: 0.85 },
        ],
        pagination: { page: 1, page_size: 500, total: 4, total_pages: 1 },
        meta: { view: "beating", notes: [] },
      });
    }
    if (rel === "fiber-paper") {
      return fulfillJson(route, {
        data: [
          { sample_type: "softwood", fiber_length_weighted_mm: 2.35, tensile_index: 62 },
          { sample_type: "softwood", fiber_length_weighted_mm: 2.1, tensile_index: 78 },
          { sample_type: "hardwood", fiber_length_weighted_mm: 0.92, tensile_index: 44 },
        ],
        pagination: { page: 1, page_size: 500, total: 3, total_pages: 1 },
        meta: { view: "fiber-paper", notes: [] },
      });
    }
    return route.continue();
  });

  try {
    await page.goto(urlFor("/intro?mode=polarized"), { waitUntil: "networkidle" });
    await page.locator('html[data-mode="polarized"]').waitFor({ state: "attached" });
    await page.locator(".mode-switch").first().waitFor({ state: "visible" });
    assert.equal(await page.locator(".intro-failed").count(), 0, "/intro failed to load prologue");

    // Switch polarized -> garden -> polarized
    await page.locator(".mode-switch").first().getByRole("radio", { name: "花园" }).click();
    await page.locator('html[data-mode="garden"]').waitFor({ state: "attached" });
    await page.locator('.mode-switch [role="radio"][aria-checked="true"]').filter({ hasText: "花园" }).first().waitFor();

    await page.locator(".mode-switch").first().getByRole("radio", { name: "偏光" }).click();
    await page.locator('html[data-mode="polarized"]').waitFor({ state: "attached" });
    await page.locator('.mode-switch [role="radio"][aria-checked="true"]').filter({ hasText: "偏光" }).first().waitFor();

    assert.deepEqual(pageErrors, [], `Uncaught page errors on /intro: ${pageErrors.join("; ")}`);
    assert.deepEqual(consoleErrors, [], `Console errors on /intro: ${consoleErrors.join("; ")}`);
  } finally {
    await page.close();
  }
}

async function testDiscoveryHealth(page) {
  const paper = { id: "doc-1", filename: "PFI_Beating_Cellulose.pdf", title: "PFI 打浆研究" };
  const health = {
    version: "v1", status: "pending", active_papers: 1, indexed_papers: 0,
    missing_count: 1, missing_document_ids: [paper.id], fts5_available: true, stale: true,
    index_exists: false, unverified_count: 1, missing_abstract_count: 1,
    paper_vector_status: "missing", paper_vector_count: 0, paper_vector_manifest_count: 0, paper_vector_stale: false,
  };
  let fail = false;
  let checks = 0;
  let items = [{ id: "paper", filename: "failed.pdf", status: "failed", pages: 1 }];
  await page.route("**/literature/intake", route => fulfillJson(route, {
    version: health.version, parser_ready: true, indexed: [paper], items,
  }));
  await page.route("**/literature/intake/paper/retry", route => {
    items = [];
    return fulfillJson(route, {});
  });
  await page.route("**/literature/discovery/health", route => {
    checks++;
    return fail ? fulfillJson(route, {}, 503) : fulfillJson(route, health);
  });
  const open = page.getByRole("button", { name: "管理文献", exact: true });
  const dialog = page.getByRole("dialog", { name: "管理文献" });
  const panel = dialog.getByRole("group", { name: "文献目录索引" });
  const refresh = dialog.getByRole("button", { name: "刷新", exact: true });
  await open.click();
  await panel.getByText(/首次按关键词检索/).waitFor();
  assert.doesNotMatch(await panel.innerText(), /未收录|不同步|需检查/);
  assert.match(await panel.innerText(), /1 篇无摘要/);
  await panel.getByText("论文向量 未生成").waitFor();

  Object.assign(health, { version: "v2", status: "degraded", index_exists: true,
    paper_vector_status: "stale", paper_vector_manifest_count: 1, paper_vector_stale: true });
  // A changed catalog version refreshes health without a manual refresh.
  await dialog.getByRole("button", { name: "重试解析" }).click();
  await panel.getByText("未收录 1 篇").click();
  await panel.getByText("论文向量 需检查").waitFor();
  await panel.getByText(paper.title).waitFor();
  health.fts5_available = false;
  await refresh.click();
  await panel.getByText(/FTS5 不可用/).waitFor();
  assert.doesNotMatch(await panel.innerText(), /未收录/);
  fail = true;
  await refresh.click();
  await panel.getByText("暂时无法读取索引状态。").waitFor();
  assert.ok(await dialog.getByRole("button", { name: "上传 PDF" }).isEnabled());
  fail = false;
  Object.assign(health, { status: "ok", indexed_papers: 1, fts5_available: true, stale: false, missing_count: 0,
    missing_document_ids: [], paper_vector_status: "ok", paper_vector_count: 1, paper_vector_stale: false });
  await panel.getByRole("button", { name: "重试检查" }).click();
  await panel.getByText("已索引 1 / 1 篇").waitFor();
  await panel.getByText("论文向量 1 篇").waitFor();
  const close = dialog.getByRole("button", { name: "关闭文献管理" });
  await close.click();
  Object.assign(health, { status: "disabled", active_papers: 0, unverified_count: 0, missing_abstract_count: 0 });
  await open.click();
  await panel.getByText("未启用").waitFor();
  health.status = "empty";
  await refresh.click();
  await panel.getByText("暂无文献").waitFor();
  await close.click();
  assert.equal(checks, 7);
}

async function testLiteratureRoute(context) {
  const page = await context.newPage();
  const pageErrors = [];
  page.on("pageerror", (err) => pageErrors.push(err.message));

  let renamed = null;
  let deleted = false;
  let pauseRequested = false;
  const pendingTurn = {
    can_pause: true,
    id: "rec-3", conversation_id: "rec-1", turn_index: 3, status: "processing",
    question: "停止后编辑这轮问题", created_at: "2026-05-01T09:10:00Z", result: null,
  };
  let askCount = 0;
  let releasePost;
  const waitingForRelease = new Promise((resolve) => { releasePost = resolve; });
  const baseRecord = {
    id: "rec-1",
    conversation_id: "rec-1",
    turn_index: 1,
    parent_id: null,
    question: "PFI 打浆如何影响纤维素结晶度？",
    status: "answered",
    created_at: "2026-05-01T08:00:00Z",
    completed_at: "2026-05-01T08:00:04Z",
    latency_ms: 4200,
    reason_code: null,
    result: {
      status: "answered",
      answer: "PFI 打浆促进外部分丝帚化并提升纤维结合面积[1]。",
      citations: [
        {
          kind: "source_text",
          ref: "[1]",
          document_id: "doc-1",
          filename: "PFI_Beating_Cellulose.pdf",
          page_start: 2,
          page_end: 2,
          chunk_id: "chunk-1",
          excerpt: "PFI refining enhances external fibrillation.",
        },
      ],
      latency_ms: 4200,
    },
  };

  await page.route("**/*", async (route) => {
    const rel = apiPathAfterPrefix(route.request().url());
    if (rel === null) return route.continue();

    if (rel === "literature/documents") {
      return fulfillJson(route, {
        enabled: true,
        intake_enabled: true,
        supports_general_questions: false,
        documents: [
          {
            id: "doc-1",
            filename: "PFI_Beating_Cellulose.pdf",
            page_count: 8,
            chunk_count: 24,
          },
        ],
      });
    }
    if (rel === "literature/conversations/rec-1/manage") {
      const change = route.request().postDataJSON();
      if (change.action === "rename") renamed = change.title;
      if (change.action === "delete") deleted = true;
      if (change.action === "restore") deleted = false;
      return fulfillJson(route, { title: renamed });
    }
    if (rel === "literature/history/rec-3/pause") {
      pauseRequested = true;
      return fulfillJson(route, { ...pendingTurn, pausing: true });
    }
    if (rel === "literature/history/rec-3/resume") {
      pauseRequested = false;
      return fulfillJson(route, pendingTurn);
    }
    if (rel === "literature/history/rec-3/cancel") {
      assert.equal(route.request().method(), "POST");
      return fulfillJson(route, { ...pendingTurn, status: "cancelled", reason_code: "user_cancelled" });
    }
    if (rel === "literature/history/rec-3/stream") {
      if (pauseRequested) {
        const body = "event: complete\ndata: " + JSON.stringify({ ...pendingTurn, status: "paused" }) + "\n\n";
        return route.fulfill({ status: 200, contentType: "text/event-stream", body });
      }
      return route.fulfill({ status: 200, contentType: "text/event-stream", body: ": keepalive\n\n" });
    }
    if (rel === "literature/history/rec-3") return fulfillJson(route, pendingTurn);
    if (rel === "literature/history") {
      if (deleted !== (new URL(route.request().url()).searchParams.get("deleted") === "true")) {
        return fulfillJson(route, { data: [], pagination: { page: 1, total: 0, total_pages: 0 } });
      }
      return fulfillJson(route, {
        data: [
          {
            id: baseRecord.id, title: renamed,
            question: baseRecord.question,
            status: baseRecord.status,
            created_at: baseRecord.created_at,
            completed_at: baseRecord.completed_at,
            latency_ms: baseRecord.latency_ms,
            reason_code: null,
          },
        ],
        pagination: { page: 1, page_size: 5, total: 1, total_pages: 1 },
      });
    }
    if (rel === "literature/conversations/rec-1") {
      return fulfillJson(route, { conversation_id: baseRecord.id, turns: [baseRecord] });
    }
    if (rel === "literature/ask" && route.request().method() === "POST") {
      askCount += 1;
      if (askCount === 2) return fulfillJson(route, pendingTurn);
      if (askCount === 1) {
        await waitingForRelease;
        return fulfillJson(route, {
          id: "rec-2",
          conversation_id: baseRecord.id,
          turn_index: 2,
          parent_id: baseRecord.id,
          question: "针叶木与阔叶木纤维长度有何差异？",
          status: "answered",
          created_at: "2026-05-01T09:00:00Z",
          completed_at: "2026-05-01T09:00:03Z",
          latency_ms: 3100,
          reason_code: null,
          result: {
            status: "answered",
            answer: [
              "针叶木纤维平均长度明显高于阔叶木[1]。",
              "计算 2*3*4 = 24 和 1.2*10*5 = 60。",
              ">=40 N·m/g 的样品", ">50% 为高组", "",
              "| 样品 | 绝对差 | 来源 |", "|---|---|---|", "| A | |x-y| | [1] |", "",
              "1. 组一", "   1. 子项 [2]", "2. 组二",
            ].join("\n"),
            citations: [...baseRecord.result.citations, {
              kind: "experiment_query", ref: "[2]", filename: "实验数据库查询",
              excerpt: JSON.stringify({
                columns: ["sw_tensile", "hw_tensile"], rows: [[72.5, 42]],
                column_metadata: ["sw_tensile", "hw_tensile"].map((name, position) => ({
                  name, position, description: "抗张指数", unit: "N·m/g",
                })),
              }),
            }],
            latency_ms: 3100,
          },
        });
      }
      return fulfillJson(
        route,
        {
          error: {
            code: "HISTORY_SAVE_FAILED",
            message: "回答保存失败，请重新提交问题。",
            request_id: "req-lit-503",
          },
        },
        503,
        { "X-Request-ID": "req-lit-503" },
      );
    }
    if (rel === "literature/history/export") {
      return fulfillJson(
        route,
        {
          error: {
            code: "EXPORT_UNAVAILABLE",
            message: "历史记录导出服务暂不可用。",
            request_id: "req-export-503",
          },
        },
        503,
        { "X-Request-ID": "req-export-503" },
      );
    }
    return route.continue();
  });

  try {
    // Changing lists before the initial response must not strand the composer.
    let releaseHistory;
    const waitingForHistory = new Promise(resolve => { releaseHistory = resolve; });
    const historyPattern = "**/literature/history?**";
    const firstRequest = page.waitForRequest(req => apiPathAfterPrefix(req.url()) === "literature/history");
    await page.route(historyPattern, async route => {
      await waitingForHistory;
      await route.abort();
    }, { times: 1 });
    await page.goto(urlFor("/literature"), { waitUntil: "domcontentloaded" });
    await firstRequest;
    await page.getByRole("button", { name: "回收站", exact: true }).click();
    await page.getByText("回收站为空。").waitFor();
    releaseHistory();
    await page.locator("#literature-question").fill("可以提问吗？");
    await page.locator(".lit-submit:enabled").waitFor();

    // The server can resume a running thread even when only a pinned one is visible.
    await page.route(historyPattern, route => fulfillJson(route, {
      data: [{ ...baseRecord, id: "pin", conversation_id: "pin", question: "旧置顶", pinned_at: baseRecord.created_at }],
      resume_conversation_id: baseRecord.id, pagination: { total: 2, total_pages: 2 },
    }), { times: 1 });
    await page.route("**/literature/conversations/rec-1", route => fulfillJson(route, {
      conversation_id: baseRecord.id, turns: [baseRecord, pendingTurn],
    }), { times: 1 });
    await page.reload({ waitUntil: "domcontentloaded" });
    await page.locator(".history-row").filter({ hasText: "旧置顶" }).waitFor();
    await page.locator(".lit-stop").waitFor();
    await page.reload({ waitUntil: "networkidle" });
    await page.locator(".lit-history .history-row").first().waitFor();
    await page.locator(".chat-asst-content").waitFor();
    assert.match(await page.locator(".connection").textContent(), /文献库已连接/);

    // 1. A history click cannot cancel a pending POST and strand the composer.
    await page.locator("#literature-question").fill("针叶木与阔叶木纤维长度有何差异？");
    const posted = page.waitForRequest((req) => apiPathAfterPrefix(req.url()) === "literature/ask" && req.method() === "POST");
    await page.getByRole("button", { name: "发送追问" }).click();
    assert.equal((await posted).postDataJSON().conversation_id, baseRecord.id);
    const historyRow = page.locator(".lit-history .history-row").first();
    assert.equal(await historyRow.isDisabled(), true);
    await historyRow.dispatchEvent("click");
    releasePost();
    await page.locator(".chat-asst-content .lit-body").filter({ hasText: "针叶木纤维平均长度明显高于阔叶木" }).waitFor();
    assert.equal(await page.locator(".chat-asst-content").count(), 2);
    const answer = page.locator("#lit-turn-rec-2 .chat-asst-content > .lit-body");
    const content = await answer.innerText();
    for (const literal of ["2*3*4", "1.2*10*5", ">=40", ">50%"]) assert.ok(content.includes(literal));
    assert.equal(await answer.locator(":scope > ol > li").count(), 2);
    assert.equal(await answer.locator("ol ol > li").count(), 1);
    assert.deepEqual(await answer.locator("td").allTextContents(), ["A", "|x-y|", "[1]"]);
    await answer.locator("td .lit-ref").click();
    await page.locator("#lit-cite-rec-2-1:focus").waitFor();
    await answer.locator("ol ol .lit-ref").click();
    await page.locator("#lit-cite-rec-2-2:focus").waitFor();
    const headers = await page.locator("#lit-cite-rec-2-2 .eq-table th").allTextContents();
    assert.match(headers[0], /抗张指数 · sw_tensile/);
    assert.match(headers[1], /抗张指数 · hw_tensile/);
    async function downloadText(name) {
      const download = page.waitForEvent("download");
      await page.getByRole("button", { name, exact: true }).click();
      return readFile(await (await download).path(), "utf8");
    }
    assert.match(await downloadText("下载 CSV"), /72\.5/);
    const note = await downloadText("整段笔记");
    assert.ok(note.includes("[1-1]") && note.includes("[2-2]") && note.includes("PFI_Beating_Cellulose.pdf"));
    assert.equal(await page.locator(".thread-exports button").filter({ hasText: /CSV/ }).count(), 0);
    await page.evaluate(() => Object.defineProperty(navigator, "clipboard", { value: undefined }));
    await page.locator("#lit-turn-rec-2").getByRole("button", { name: "复制 Markdown" }).click();
    assert.match(await page.getByLabel("手动复制回答").inputValue(), /参考来源/);
    await page.locator(".lh-more").click();
    await page.getByRole("button", { name: "导出科研笔记" }).waitFor();
    assert.equal(await page.locator(".lh-actions button").filter({ hasText: /CSV/ }).count(), 0);
    await page.getByRole("button", { name: "重命名" }).click();
    await page.getByLabel("对话名称").fill("打浆机理");
    await page.getByRole("button", { name: "保存名称" }).click();
    await page.locator(".lit-chat-head h2").filter({ hasText: "打浆机理" }).waitFor();
    await page.locator("#literature-question").fill(pendingTurn.question);
    await page.getByRole("button", { name: "发送追问" }).click();
    await page.getByRole("button", { name: "暂停生成" }).click();
    await page.locator("#lit-turn-rec-3").getByText("已暂停").waitFor();
    await page.route("**/literature/conversations/rec-1", route => fulfillJson(route, {
      conversation_id: baseRecord.id, turns: [baseRecord, { ...pendingTurn, status: "paused" }],
    }), { times: 1 });
    await page.reload({ waitUntil: "domcontentloaded" });
    await page.locator("#lit-turn-rec-3").getByText("已暂停").waitFor();
    assert.ok(await page.locator("#literature-question").isDisabled());
    // A second visitor resumes while this tab is away. Refocus must reconnect SSE.
    pauseRequested = false;
    await page.evaluate(() => window.dispatchEvent(new Event("focus")));
    await page.getByRole("button", { name: "停止生成" }).waitFor();
    await page.getByRole("button", { name: "暂停生成" }).click();
    await page.locator("#lit-turn-rec-3").getByText("已暂停").waitFor();
    await page.getByRole("button", { name: "继续生成" }).click();
    await page.getByRole("button", { name: "停止生成" }).click();
    await page.locator("#lit-turn-rec-3").getByText("已停止生成").waitFor();
    await page.getByRole("button", { name: "编辑问题" }).click();
    assert.equal(await page.locator("#literature-question").inputValue(), pendingTurn.question);
    assert.equal(await historyRow.isEnabled(), true);
    assert.equal(await page.locator("#literature-question").isEnabled(), true);
    await page.getByRole("button", { name: "新建对话" }).click();

    // 2. 503 save failure renders inline alert with request_id
    await page.locator("#literature-question").fill("触发保存失败的测试问题");
    await page.getByRole("button", { name: "发送", exact: true }).click();
    const askAlert = page.locator(".lit-chat-error[role=alert]");
    await askAlert.waitFor();
    const askAlertText = await askAlert.textContent();
    assert.match(askAlertText, /回答保存失败/);
    assert.match(askAlertText, /req-lit-503/);

    // 3. Blob export 503 stays on the SPA and displays request_id inline
    const beforeExportUrl = page.url();
    await page.getByRole("button", { name: "导出全部记录" }).click();
    const exportAlert = page.locator(".history-export-error[role=alert]");
    await exportAlert.waitFor();
    const exportAlertText = await exportAlert.textContent();
    assert.match(exportAlertText, /历史记录导出服务暂不可用/);
    assert.match(exportAlertText, /req-export-503/);
    assert.equal(page.url(), beforeExportUrl, "Failed export must not navigate the SPA away");

    await page.locator(".lh-more").click();
    await page.getByRole("button", { name: "删除", exact: true }).click();
    await page.getByRole("button", { name: "移入回收站" }).click();
    await page.locator(".history-row").waitFor({ state: "detached" });
    await page.getByRole("button", { name: "回收站", exact: true }).click();
    await page.getByRole("button", { name: "恢复", exact: true }).click();
    await page.getByText("回收站为空。").waitFor();
    await page.getByRole("button", { name: "返回历史" }).click();
    await page.locator(".history-row").filter({ hasText: "打浆机理" }).waitFor();
    await testDiscoveryHealth(page);
    assert.deepEqual(pageErrors, [], `Uncaught page errors on /literature: ${pageErrors.join("; ")}`);
  } finally {
    releasePost();
    await page.close();
  }
}

async function testLiteratureReaderRoute(context) {
  const page = await context.newPage();
  const pageErrors = [];
  page.on("pageerror", (err) => pageErrors.push(err.message));

  await page.route("**/*", async (route) => {
    const rel = apiPathAfterPrefix(route.request().url());
    if (rel === null) return route.continue();

    if (rel === "literature/history/rec-1/citations/1/location") {
      return fulfillJson(route, {
        document_id: "doc-1",
        filename: "PFI_Beating_Cellulose.pdf",
        page_start: 2,
        page_end: 2,
        regions: [{ page: 2, bbox: [120, 200, 500, 260] }],
      });
    }
    if (rel === "literature/documents/doc-1/pdf") {
      return route.fulfill({
        status: 200,
        contentType: "application/pdf",
        headers: { "X-Request-ID": "req-pdf-ok" },
        body: MINIMAL_PDF,
      });
    }
    return route.continue();
  });

  try {
    await page.goto(urlFor("/literature/read/rec-1/1"), { waitUntil: "networkidle" });
    await page.locator(".reader-heading h1").filter({ hasText: "PFI_Beating_Cellulose.pdf" }).waitFor();
    await page.locator(".page-count").filter({ hasText: "2 / 2 页" }).waitFor();
    await page.locator(".reader-sheet canvas").waitFor({ state: "visible" });
    await page.locator(".reader-mark").first().waitFor({ state: "attached" });
    assert.equal(await page.locator(".reader-status[role=alert]").count(), 0, "Unexpected error in LiteratureReader");

    await page.getByRole("button", { name: "上一页" }).click();
    await page.locator(".page-count").filter({ hasText: "1 / 2 页" }).waitFor();

    assert.deepEqual(pageErrors, [], `Uncaught page errors on /literature/read: ${pageErrors.join("; ")}`);
  } finally {
    await page.close();
  }
}

async function testLiteratureDataRoute(context) {
  const page = await context.newPage();
  const pageErrors = [];
  page.on("pageerror", (err) => pageErrors.push(err.message));

  let taskRevision = 1;
  let exportCalls = 0;

  const makeTask = (rev) => ({
    id: "task-1",
    status: "completed",
    created_at: "2026-05-01T10:00:00Z",
    completed_at: "2026-05-01T10:00:08Z",
    latency_ms: 8000,
    message: null,
    has_reviewable_result: true,
    can_review: true,
    source: { filename: "Pulp_Data.pdf", page: 1, table: "Table 1", mode: "table" },
    review_summary: { total: 1, confirmed: 1, rejected: 0, pending: 0, suitable: 0 },
    reviews: {
      "m-1": {
        revision: rev,
        status: "confirmed",
        suitability: "unassessed",
        note: rev === 1 ? "初始核对" : "他人已更新",
        updated_at: "2026-05-01T10:01:00Z",
        approved_for_training: false,
        current: {
          raw_material: "针叶木浆",
          metric: "fiber_length",
          measurement_state: "unrefined",
          raw_value: rev === 1 ? "1.82" : "1.88",
          raw_unit: "mm",
          experiment_condition: "",
          condition_source: "",
        },
      },
    },
    snapshot: {
      evidence: {
        page_count: 1,
        width_pt: 612,
        height_pt: 792,
        words: [{ id: "w1", text: "1.82", bbox: [120, 180, 170, 200] }],
      },
      result: {
        measurements: [
          {
            record_id: "m-1",
            raw_material: "针叶木浆",
            metric: "fiber_length",
            measurement_state: "unrefined",
            raw_value: "1.82",
            value: 1.82,
            raw_unit: "mm",
            source_bbox_pt: [120, 180, 170, 200],
            source_pdf_page: 1,
            source_table: "Table 1",
            label_word_ids: ["w1"],
            header_word_ids: [],
            unit_word_ids: [],
            state_word_ids: [],
          },
        ],
        warnings: [],
        coverage_complete: true,
      },
    },
  });

  await page.route("**/*", async (route) => {
    const rel = apiPathAfterPrefix(route.request().url());
    if (rel === null) return route.continue();

    if (rel === "literature/extractions") {
      return fulfillJson(route, {
        data: [makeTask(taskRevision)],
        pagination: { total: 1, total_pages: 1 },
      });
    }
    if (rel === "literature/extractions/task-1") {
      return fulfillJson(route, makeTask(taskRevision));
    }
    if (rel === "literature/extractions/task-1/page") {
      return route.fulfill({ status: 200, contentType: "image/png", body: TINY_PNG });
    }
    if (rel === "literature/extractions/task-1/reviews/m-1" && route.request().method() === "POST") {
      taskRevision = 2;
      return fulfillJson(
        route,
        {
          error: {
            code: "REVISION_CONFLICT",
            message: "该条审核已被他人更新，请重新加载最新版本。",
            request_id: "req-409-rev",
          },
        },
        409,
        { "X-Request-ID": "req-409-rev" },
      );
    }
    if (rel === "literature/extractions/task-1/confirmed") {
      exportCalls += 1;
      if (exportCalls === 1) {
        return fulfillJson(
          route,
          {
            error: {
              code: "NOT_FOUND",
              message: "尚未找到可导出的确认数据。",
              request_id: "req-exp-404",
            },
          },
          404,
          { "X-Request-ID": "req-exp-404" },
        );
      }
      return route.fulfill({
        status: 200,
        contentType: "text/csv; charset=utf-8",
        headers: {
          "Content-Disposition": 'attachment; filename="confirmed-literature-data.csv"',
          "X-Request-ID": "req-exp-200",
        },
        body: "raw_material,raw_value,raw_unit\n针叶木浆,1.88,mm\n",
      });
    }
    return route.continue();
  });

  try {
    await page.goto(urlFor("/literature-data"), { waitUntil: "networkidle" });
    await page.locator(".measurement-row").first().waitFor();
    await page.locator(".review-editor").waitFor();

    // Trigger 409 revision conflict
    await page.getByLabel("审核说明").fill("核对表 1 原始数值");
    await page.getByRole("button", { name: "保存审核" }).click();

    const alert = page.locator(".ld-alert[role=alert]");
    await alert.waitFor();
    const alertText = await alert.textContent();
    assert.match(alertText, /已被他人更新/);
    assert.match(alertText, /req-409-rev/);

    const reloadBtn = alert.getByRole("button", { name: "重新加载最新版本" });
    await reloadBtn.waitFor({ state: "visible" });
    await reloadBtn.click();

    await page.locator(".ld-notice[role=status]").filter({ hasText: "已重新加载最新版本" }).waitFor();
    assert.equal(await page.getByLabel("审核数值").inputValue(), "1.88");

    // 1st export -> 404 JSON stays in page with request_id
    const currentUrl = page.url();
    await page.getByRole("button", { name: "导出已确认 CSV" }).click();
    await alert.waitFor();
    const exportErrText = await alert.textContent();
    assert.match(exportErrText, /尚未找到可导出的确认数据/);
    assert.match(exportErrText, /req-exp-404/);
    assert.equal(page.url(), currentUrl, "404 export must not navigate away from /literature-data");

    // 2nd export -> 200 Blob triggers download with filename from Content-Disposition
    const [download] = await Promise.all([
      page.waitForEvent("download"),
      page.getByRole("button", { name: "导出已确认 CSV" }).click(),
    ]);
    assert.equal(download.suggestedFilename(), "confirmed-literature-data.csv");
    await page.locator(".ld-notice[role=status]").filter({ hasText: "已导出 confirmed-literature-data.csv" }).waitFor();

    assert.deepEqual(pageErrors, [], `Uncaught page errors on /literature-data: ${pageErrors.join("; ")}`);
  } finally {
    await page.close();
  }
}

async function testEvaluationRoute(context) {
  const page = await context.newPage();
  const pageErrors = [];
  page.on("pageerror", (err) => pageErrors.push(err.message));

  const VALID_TOKEN = "eval-e2e-token";
  const manifest = {
    commit: "abcdef1234567",
    architecture: "single",
    runtime_hash: "rt-hash-1",
    configuration: { RAG_LLM_MODEL: "mock-llm" },
    rubrics: { literature: "v1", sql: "v1", mixed: "v1", non_paper: "v1", intent: "v1" },
    budget: { models: 6, tools: 8, seconds: 120 },
    library: { "doc-1": "sha256-mock" },
    judge: "jev-mock",
  };
  const mockRun = {
    id: "run-1",
    created_at: "2026-05-01T11:00:00Z",
    parent: null,
    manifest,
    suite: "regression",
    run_mode: "full",
    can_retry: true,
    can_rescore: true,
    database_fingerprint: "db-fp-1",
    deepseek_usage: { total_tokens: 420, incomplete: false },
    cases: [
      {
        id: "L-01",
        group: "literature",
        status: "scored",
        score: 88.5,
        calibrated_score: null,
        duration_ms: 3200,
        grading_duration_ms: 900,
        error: null,
        metrics: { point_score: 88.5, strict_pass: true },
        can_retry: false,
        can_rescore: true,
      },
      {
        id: "S-01",
        group: "sql",
        status: "answer_failed",
        score: null,
        calibrated_score: null,
        duration_ms: 1500,
        grading_duration_ms: null,
        error: "SQL 执行超时",
        metrics: {},
        can_retry: true,
        can_rescore: false,
      },
    ],
  };

  await page.route("**/*", async (route) => {
    const rel = apiPathAfterPrefix(route.request().url());
    if (rel === null) return route.continue();
    if (!rel.startsWith("evaluation/")) return route.continue();

    const auth = route.request().headers()["authorization"];
    if (auth !== `Bearer ${VALID_TOKEN}`) {
      return fulfillJson(
        route,
        { error: { code: "UNAUTHORIZED", message: "访问令牌无效。", request_id: "req-eval-401" } },
        401,
      );
    }

    if (rel === "evaluation/system-runs") {
      if (route.request().method() === "POST") {
        assert.deepEqual(route.request().postDataJSON(), { category: "streaming" });
        return fulfillJson(route, { id: "system-a" }, 202);
      }
      const example = { id: "SC-STREAM-001", category: "streaming", title: "检查进度顺序" };
      return fulfillJson(route, { ignored: 0, scenarios: [example], runs: ["system-a", "system-b"].map((id, i) => ({
        id, category: "streaming", status: i ? "failed" : "passed", source: i ? "ci" : "workbench",
        created_at: "2026-10-10T09:00:00Z", metadata: {}, results: [{
          ...example, scenario_id: example.id, test_count: 1, status: i ? "failed" : "passed", duration_ms: 720,
          metrics: { stream: { first_progress_ms: 46 } }, failures: i ? ["stream call failed"] : [],
        }],
      })) });
    }
    if (rel === "evaluation/cases") {
      return fulfillJson(route, {
        cases: [
          { id: "L-01", group: "literature", category: "机理", question: "打浆如何影响纸张抗张强度？" },
          { id: "S-01", group: "sql", category: "统计", question: "统计针叶木浆样本总数" },
        ],
        manifest,
        max_concurrent_cases: 2,
        available_suites: ["regression"],
      });
    }
    if (rel === "evaluation/runs") {
      return fulfillJson(route, { runs: [mockRun] });
    }
    if (rel === "evaluation/runs/run-1") {
      return fulfillJson(route, mockRun);
    }
    if (rel === "evaluation/runs/run-1/cases/L-01") {
      return fulfillJson(route, {
        ...mockRun.cases[0],
        question: "打浆如何影响纸张抗张强度？",
        reference: { points: ["分丝帚化增强氢键结合"] },
        reference_results: [],
        answer: {
          status: "completed",
          answer: "打浆通过分丝帚化增大结合面积，从而提升抗张强度。",
          tool_calls: [],
          model_calls: [{ stage: "answer", usage: { total_tokens: 300 } }],
        },
        grade: {
          score: 88.5,
          model: "jev-mock",
          metrics: { point_score: 88.5, strict_pass: true },
          review: { verdict: "pass" },
          decisions: {},
          usage: { total_tokens: 120 },
          duration_ms: 900,
        },
        calibrations: [],
      });
    }
    if (rel === "evaluation/runs/run-1/cases/S-01") {
      return fulfillJson(route, {
        ...mockRun.cases[1],
        question: "统计针叶木浆样本总数",
        reference: { sql: "SELECT count(*) FROM samples" },
        reference_results: [],
        answer: null,
        grade: null,
        calibrations: [],
      });
    }
    return route.continue();
  });

  try {
    await page.goto(urlFor("/evaluation"), { waitUntil: "networkidle" });
    await page.locator("#eval-token").waitFor({ state: "visible" });

    // Unlock with access token
    await page.locator("#eval-token").fill(VALID_TOKEN);
    await page.getByRole("button", { name: "进入" }).click();
    await page.getByRole("button", { name: /评测历史/ }).waitFor({ state: "visible" });

    const storedAfterUnlock = await page.evaluate(() =>
      sessionStorage.getItem("fiberscope:evaluation:access"),
    );
    assert.equal(storedAfterUnlock, VALID_TOKEN, "Expected access token persisted in sessionStorage");

    // Open history and select mocked run
    await page.getByRole("button", { name: /评测历史/ }).click();
    await page.locator(".archive button").first().click();
    await page.locator(".report .results tbody tr").first().waitFor();

    // Case with can_rescore = true -> "只重跑评分" button is rendered & enabled
    await page.locator(".report .results").getByRole("button", { name: "L-01" }).click();
    await page.locator(".case-detail h2").filter({ hasText: "L-01 逐题详情" }).waitFor();
    const rescoreBtn = page.locator(".case-detail").getByRole("button", { name: "只重跑评分" });
    await rescoreBtn.waitFor({ state: "visible" });
    assert.equal(await rescoreBtn.isDisabled(), false, "Expected 只重跑评分 enabled when can_rescore=true");

    // Case with can_rescore = false -> "只重跑评分" button is hidden
    await page.locator(".report .results").getByRole("button", { name: "S-01" }).click();
    await page.locator(".case-detail h2").filter({ hasText: "S-01 逐题详情" }).waitFor();
    assert.equal(
      await page.locator(".case-detail").getByRole("button", { name: "只重跑评分" }).count(),
      0,
      "Expected 只重跑评分 absent when can_rescore=false",
    );

    await page.getByRole("button", { name: "系统闭环评测" }).click();
    await page.locator(".system .summary").getByText("首个进度").waitFor();
    await page.locator(".system label select").selectOption("system-b");
    await page.getByText(/共同场景 1 项，修复 1 项/).waitFor();
    await page.locator(".system .history button").nth(1).click();
    await page.getByText("stream call failed").waitFor();
    await page.getByLabel("场景范围").selectOption("streaming");
    const [posted] = await Promise.all([
      page.waitForResponse(r => r.url().endsWith("/evaluation/system-runs") && r.request().method() === "POST"),
      page.getByRole("button", { name: "开始运行" }).click(),
    ]);
    assert.equal(posted.status(), 202);
    await page.locator(".system .summary").getByText("首个进度").waitFor();
    await page.getByRole("button", { name: "问答质量评测" }).click();
    await page.locator(".case-detail h2").filter({ hasText: "S-01 逐题详情" }).waitFor();

    // Click logout -> clears sessionStorage and returns to lock screen
    await page.getByRole("button", { name: /退出.*清除令牌/ }).click();
    await page.locator("#eval-token").waitFor({ state: "visible" });
    const storedAfterLogout = await page.evaluate(() =>
      sessionStorage.getItem("fiberscope:evaluation:access"),
    );
    assert.equal(storedAfterLogout, null, "Expected sessionStorage token cleared on logout");

    assert.deepEqual(pageErrors, [], `Uncaught page errors on /evaluation: ${pageErrors.join("; ")}`);
  } finally {
    await page.close();
  }
}

async function run() {
  const browser = await chromium.launch({ headless: true });
  const context = await browser.newContext({
    viewport: { width: 1440, height: 900 },
    acceptDownloads: true,
  });

  try {
    await testIntroRoute(context);
    await testLiteratureRoute(context);
    await testLiteratureReaderRoute(context);
    await testLiteratureDataRoute(context);
    await testEvaluationRoute(context);
    console.log(
      `Playwright extended smoke suite passed across all 5 routes (BASE_PATH=${BASE_PATH}).`,
    );
  } finally {
    await browser.close();
  }
}

run().catch((error) => {
  console.error(error);
  process.exit(1);
});
