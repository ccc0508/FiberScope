import MarkdownIt, { type Token } from "markdown-it";

/** One inline run of an answer line: plain text, **bold**, *italic*, `code` or a [n] citation token. */
export interface AnswerPart {
  text: string;
  strong?: boolean;
  em?: boolean;
  code?: boolean;
  /** a "[n]" token; the page decides whether it matches a citation */
  cite?: boolean;
  /** closing punctuation right after a citation ("。", "；"), kept on the same line as it */
  after?: string;
}

const CITE_TOKEN = /(\[\d+\])/;
const citeParts = (text: string, flags: { strong?: boolean; em?: boolean } = {}): AnswerPart[] =>
  text
    .split(CITE_TOKEN)
    .filter(Boolean)
    .map((t) => ({
      text: t,
      ...(flags.strong ? { strong: true } : {}),
      ...(flags.em ? { em: true } : {}),
      ...(/^\[\d+\]$/.test(t) ? { cite: true } : {}),
    }));

/* A citation chip is an atomic inline, so a browser may break right after it and start the
   next line with "。". Move such closing punctuation into the citation part. */
const CLOSERS = /^[。，、；：！？）】」』”’》,.;:!?)\]]+/;
function glueClosers(parts: AnswerPart[]): AnswerPart[] {
  const out: AnswerPart[] = [];
  for (let i = 0; i < parts.length; i++) {
    const part = parts[i]!;
    const next = parts[i + 1];
    if (part.cite && next && !next.cite && !next.code) {
      const match = CLOSERS.exec(next.text);
      if (match) {
        out.push({ ...part, after: match[0] });
        const rest = next.text.slice(match[0].length);
        if (rest) out.push({ ...next, text: rest });
        i++;
        continue;
      }
    }
    out.push(part);
  }
  return out;
}

type Alignment = "left" | "center" | "right";
export type AnswerBlock =
  | { type: "heading"; level: number; parts: AnswerPart[] }
  | { type: "paragraph"; lines: AnswerPart[][] }
  | { type: "list"; ordered: boolean; start: number; items: AnswerBlock[][] }
  | { type: "table"; headers: AnswerPart[][]; alignments: Alignment[]; rows: AnswerPart[][][] }
  | { type: "quote"; blocks: AnswerBlock[] }
  | { type: "code"; lang: string; text: string }
  | { type: "hr" };

// Parse only. Vue renders the allowed blocks and text, never HTML or model-supplied URLs.
// Reference links must not consume the platform's [n] tokens or reference definitions.
const md = new MarkdownIt({ html: false, linkify: false, typographer: false })
  .disable(["link", "image", "autolink", "reference", "strikethrough"]);

// A star between operands is multiplication, including chains such as 1.2*10*5.
// Running before emphasis keeps the Markdown rules for code spans and escapes intact.
md.inline.ruler.before("emphasis", "multiplication", (state, silent) => {
  const { src, pos } = state;
  if (src[pos] !== "*" || !/[\w.)\]]/.test(src[pos - 1] ?? "") || !/[\w.(+-]/.test(src[pos + 1] ?? "")) return false;
  if (!silent) state.pending += "*";
  state.pos++;
  return true;
});

// A numeric threshold at the start of a line would otherwise lose its > marker.
// This block rule never touches fenced/indented code or the contents of table cells.
md.block.ruler.before("blockquote", "numeric_threshold", (state, line, _end, silent) => {
  if (state.sCount[line] - state.blkIndent >= 4) return false;
  const start = state.bMarks[line] + state.tShift[line];
  if (state.src[start] !== ">") return false;
  const text = state.src.slice(start, state.eMarks[line]);
  if (!/^>\s*(?:=|[+-]?(?:\d|\.\d))/.test(text)) return false;
  if (silent) return true;
  state.push("paragraph_open", "p", 1).map = [line, line + 1];
  const inline = state.push("inline", "", 0);
  inline.content = text;
  inline.map = [line, line + 1];
  inline.children = [];
  state.push("paragraph_close", "p", -1);
  state.line = line + 1;
  return true;
}, { alt: ["paragraph", "list"] });

function inlineLines(tokens: Token[]): AnswerPart[][] {
  const lines: AnswerPart[][] = [[]];
  let strong = 0;
  let em = 0;
  for (const t of tokens) {
    switch (t.type) {
      case "strong_open": strong++; break;
      case "strong_close": strong--; break;
      case "em_open": em++; break;
      case "em_close": em--; break;
      case "softbreak":
      case "hardbreak": lines.push([]); break;
      case "code_inline": lines.at(-1)!.push({ text: t.content, code: true }); break;
      case "text": lines.at(-1)!.push(...citeParts(t.content, { strong: strong > 0, em: em > 0 })); break;
    }
  }
  return lines.map(glueClosers);
}

export function parseInline(text: string): AnswerPart[] {
  return inlineLines(md.parseInline(text, {})[0]?.children ?? []).flat();
}

// Group matching open/close tokens. List items and block quotes contain their own
// block sequences, so a child list never advances the parent list's counter.
function blockTree(tokens: Token[]): Token[] {
  const root: Token[] = [];
  const stack = [root];
  for (const token of tokens) {
    if (token.nesting === -1) {
      stack.pop();
    } else {
      stack.at(-1)!.push(token);
      if (token.nesting === 1) {
        token.children = [];
        stack.push(token.children);
      }
    }
  }
  return root;
}

function cellParts(cell: Token): AnswerPart[] {
  return inlineLines(cell.children?.[0]?.children ?? []).flat();
}

function tableRow(row: Token, width: number, lines: string[]): AnswerPart[][] {
  // GFM silently discards overflow cells. Check the original row before using it.
  const raw = row.map ? lines[row.map[0]].trim().replace(/^(?:>\s*)+/, "") : "";
  const body = raw.replace(/^\|/, "").replace(/(?<!\\)\|$/, "");
  const fields = body.split(/(?<!\\)\|/);
  if (fields.length <= width) return (row.children ?? []).map(cellParts);

  // Protect an entire absolute-value cell (|x-y|) or a pipe in inline code.
  // Only accept the repair if the resulting column count is exact.
  const protectedBody = body.replace(/\x60[^\x60]+\x60|(?<!\S)\|[^\s|][^|]*?\|(?=\s|$)/g,
    (value) => value.replace(/(?<!\\)\|/g, "\\|"));
  const cells = protectedBody.split(/(?<!\\)\|/);
  if (cells.length === width) return cells.map((cell) => parseInline(cell.trim().replace(/\\\|/g, "|")));
  // Ambiguous row: show all source text and keep citation buttons available.
  return [glueClosers(citeParts(raw))];
}

function tableBlock(token: Token, lines: string[]): AnswerBlock {
  const [head, body] = token.children ?? [];
  const columns = head?.children?.[0]?.children ?? [];
  const alignments = columns.map((cell): Alignment => {
    const style = cell.attrGet("style");
    return style === "text-align:right" ? "right" : style === "text-align:center" ? "center" : "left";
  });
  return {
    type: "table", headers: columns.map(cellParts), alignments,
    rows: (body?.children ?? []).map((row) => tableRow(row, columns.length, lines)),
  };
}

export function answerBlocks(answer: string): AnswerBlock[] {
  const lines = answer.split(/\r\n?|\n/);
  function blocks(tokens: Token[]): AnswerBlock[] {
    const result: AnswerBlock[] = [];
    for (const token of tokens) {
      const children = token.children ?? [];
      switch (token.type) {
        case "paragraph_open": {
          const text = children[0]?.content ?? "";
          const parts = inlineLines(children[0]?.children ?? []);
          if (/^\*\*[^*\n]+\*\*$/.test(text)) {
            result.push({ type: "heading", level: 3, parts: parts[0] });
          } else {
            result.push({ type: "paragraph", lines: parts });
          }
          break;
        }
        case "heading_open":
          result.push({ type: "heading", level: Math.min(4, Number(token.tag.slice(1))), parts: cellParts(token) });
          break;
        case "ordered_list_open":
        case "bullet_list_open":
          result.push({ type: "list", ordered: token.tag === "ol", start: Number(token.attrGet("start") ?? 1),
            items: children.map((item) => blocks(item.children ?? [])) });
          break;
        case "table_open": result.push(tableBlock(token, lines)); break;
        case "blockquote_open": result.push({ type: "quote", blocks: blocks(children) }); break;
        case "code_block":
        case "fence":
          result.push({ type: "code", lang: token.info, text: token.content.replace(/\n$/, "") });
          break;
        case "hr": result.push({ type: "hr" }); break;
      }
    }
    return result;
  }
  return blocks(blockTree(md.parse(answer, {})));
}
