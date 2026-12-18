import { saveBlob } from "./http";
import {
  citationKind, citationKinds, pageRange, parseQueryExcerpt, queryHeadings, stateNames, unitLabel,
  type Citation, type HistoryRecord, type QueryExcerpt,
} from "./literature";

function filename(title: string) {
  return title.replace(/[\\/:*?"<>|\u0000-\u001f]/g, "_").trim().slice(0, 70) || "科研问答";
}

function csv(rows: unknown[][]): string {
  const quote = (value: unknown) => {
    let text = value == null ? "" : typeof value === "object" ? JSON.stringify(value) : String(value);
    // Preserve numeric negatives, neutralize spreadsheet formulas in untrusted text.
    if (typeof value === "string" && /^[\s\uFEFF]*[=+\-@＝＋－＠]/.test(text)) text = "'" + text;
    return '"' + text.replace(/"/g, '""') + '"';
  };
  return "\uFEFF" + rows.map(row => row.map(quote).join(",")).join("\r\n") + "\r\n";
}

function queryHeaders(query: QueryExcerpt) {
  return queryHeadings(query).map(({ displayName, field }) => {
    const unit = field && unitLabel(field);
    return unit ? displayName + " (" + unit + ")" : displayName;
  });
}

export function queryCsv(query: QueryExcerpt): string {
  const header = queryHeaders(query);
  // Keep a rectangular CSV while making a partial snapshot explicit even after renaming.
  if (query.truncated) header.push("结果范围");
  return csv([header, ...query.rows.map(row => query.truncated ? [...row, "已截断"] : row)]);
}

export function downloadQuery(query: QueryExcerpt, label?: string) {
  const name = filename([query.views.join("-") || "实验查询", label].filter(Boolean).join("-"));
  saveBlob(new Blob([queryCsv(query)], { type: "text/csv;charset=utf-8" }), name + (query.truncated ? "-已截断" : "") + ".csv");
}

function evidenceTitle(c: Citation) {
  const kind = citationKind(c);
  const page = c.page_start ? "PDF 第 " + pageRange(c.page_start, c.page_end || c.page_start) + " 页" : "";
  const figures = (c.visual_assets ?? []).map(a => [
    a.label, a.page && "第 " + a.page + " 页", a.id && "图片 ID " + a.id,
  ].filter(Boolean).join(" "));
  const document = (figures.length || c.kind === "source_image") && c.filename && c.document_id
    ? "文献 ID " + c.document_id : "";
  return [citationKinds[kind], c.filename || c.document_id, page, document, ...figures].filter(Boolean).join(" · ");
}

function code(text: string, language = "") {
  const ticks = "`".repeat((text.match(/`+/g) ?? []).reduce((n, s) => Math.max(n, s.length + 1), 3));
  return ticks + language + "\n" + text + "\n" + ticks;
}

function evidenceBody(c: Citation) {
  const query = citationKind(c) === "db" && parseQueryExcerpt(c.excerpt);
  if (!query) return c.excerpt ? code(c.excerpt) : "";
  const cell = (value: unknown) => String(value ?? "—").replace(/\|/g, "\\|").replace(/[\r\n]+/g, " ");
  const row = (data: unknown[]) => "| " + data.map(cell).join(" | ") + " |";
  return [
    query.views.join(", "), query.queriedAt, query.truncated && "**查询结果已截断，仅含已保存的行。**",
    query.sql && code(query.sql, "sql"),
    [row(queryHeaders(query)), row(query.columns.map(() => "---")), ...query.rows.map(row)].join("\n"),
    ...query.fields.map(f => f.unitNote).filter(Boolean),
  ].filter(Boolean).join("\n\n");
}

export function copyText(turn: HistoryRecord, plainText?: string) {
  const answer = turn.result;
  if (!answer) return "";
  const refs = answer.citations.map(c => c.ref + " " + evidenceTitle(c));
  const heading = plainText === undefined ? "### 参考来源" : "参考来源";
  return (plainText ?? answer.answer) + (refs.length ? "\n\n" + heading + "\n\n" + refs.join("\n\n") : "");
}

export function researchNote(turns: HistoryRecord[], title: string): string {
  const sections = turns.map((turn, index) => {
    const n = turn.turn_index ?? index + 1;
    const result = turn.result;
    const citations = result?.citations ?? [];
    const keys = new Map(citations.map(c => [c.ref, c.ref.replace("[", "[" + n + "-")]));
    // Only re-number known references. Preserve examples in code and Markdown link labels.
    const content = result?.answer.replace(/`{3,}[\s\S]*?`{3,}|~~~[\s\S]*?~~~|`[^`\n]*`|\[\d+\](?!\()/g,
      match => keys.get(match) ?? match);
    const unresolved = result?.review_summary?.unresolved ?? [];
    return [
      "## 第 " + n + " 轮 · " + stateNames[turn.status],
      turn.created_at,
      "### 问题", turn.question,
      content && "### 回答", content,
      result?.review_summary?.notice,
      ...unresolved.map(item => "- " + item.requirement + " — " + item.reason),
      citations.length && "### 参考来源",
      ...citations.map(c => "#### " + keys.get(c.ref) + " " + evidenceTitle(c) + "\n\n" + evidenceBody(c)),
    ].filter(Boolean).join("\n\n");
  });
  return "# " + title.replace(/[\r\n]+/g, " ") + "\n\nFiberScope · " + turns.length + " 轮问答\n\n" +
    sections.join("\n\n---\n\n") + "\n";
}

export function conversationCsv(turns: HistoryRecord[]): string {
  return csv([
    ["对话编号", "轮次", "提问时间", "问题", "回答", "引用数量", "引用来源", "耗时 (ms)", "状态"],
    ...turns.map((t, i) => [
      t.conversation_id ?? t.id, t.turn_index ?? i + 1, t.created_at, t.question, t.result?.answer,
      t.result?.citations.length ?? 0, t.result?.citations.map(c => c.ref + " " + evidenceTitle(c)).join("\n"),
      t.latency_ms, stateNames[t.status],
    ]),
  ]);
}

export function downloadTurns(turns: HistoryRecord[], title: string, format: "md" | "csv") {
  const markdown = format === "md";
  const data = markdown ? researchNote(turns, title) : conversationCsv(turns);
  const mime = markdown ? "text/markdown" : "text/csv";
  saveBlob(new Blob([data], { type: mime + ";charset=utf-8" }), filename(title) + "." + format);
}
