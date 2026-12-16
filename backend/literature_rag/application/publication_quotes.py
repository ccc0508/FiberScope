"""Check excerpts against one delivered reference before releasing a dependent task."""

from dataclasses import dataclass
from html import unescape
import re


_QUOTE_SPACE_RE = re.compile(r"\s+")
_QUOTE_INLINE_TAG_RE = re.compile(r"</?(?:sup|sub)\b[^>]*>", re.I)
_QUOTE_BLOCK_TAG_RE = re.compile(r"</?(?:table|thead|tbody|tfoot|tr|td|th|br|p)\b[^>]*>", re.I)
_QUOTE_SCRIPT_BRACE_RE = re.compile(r"\s*([\^_])\s*\{\s*([^{}]+?)\s*\}")
_QUOTE_SCRIPT_SPACE_RE = re.compile(r"\s*([\^_])\s*")
_QUOTE_TRANSLATE = str.maketrans({
    "“": '"', "”": '"', "‘": "'", "’": "'",
    "–": "-", "—": "-", "−": "-",
    "（": "(", "）": ")", "，": ",", "：": ":", "；": ";",
    "⁰": "^0", "¹": "^1", "²": "^2", "³": "^3",
})


def _normalize_quote_text(text, *, table=False):
    cleaned = text.translate(_QUOTE_TRANSLATE)
    cleaned = _QUOTE_INLINE_TAG_RE.sub("", cleaned)
    cleaned = _QUOTE_BLOCK_TAG_RE.sub(" ", cleaned).replace("|", " ")
    cleaned = cleaned.replace(r"\(", "(").replace(r"\)", ")").replace(r"\[", "(").replace(r"\]", ")")
    cleaned = re.sub(r"\$\$?", " ", cleaned)
    cleaned = _QUOTE_SCRIPT_BRACE_RE.sub(r"\1\2", cleaned)
    cleaned = _QUOTE_SCRIPT_SPACE_RE.sub(r"\1", cleaned)
    cleaned = _QUOTE_SPACE_RE.sub(" ", cleaned).strip()
    if not table:
        cleaned = re.sub(r"\s*([()])\s*", r"\1", cleaned)
    cleaned = re.sub(r"\s+([.,;:])", r"\1", cleaned)
    while "((" in cleaned and "))" in cleaned:
        cleaned = cleaned.replace("((", "(").replace("))", ")")
    return cleaned


_GAP = re.compile(r"\.{3,}|…+")
_TABLE = re.compile(r"<table\b[^>]*>", re.I)
_TABLE_END = re.compile(r"</table\s*>", re.I)
_SPAN = re.compile(r"\b(?:row|col)span\s*=", re.I)
_THEAD = re.compile(r"<thead\b[^>]*>.*?</thead\s*>", re.I | re.S)
_CAPTION = re.compile(r"<caption\b[^>]*>(.*?)</caption\s*>", re.I | re.S)
_ROW = re.compile(r"<tr\b[^>]*>(.*?)</tr\s*>", re.I | re.S)
_CELL = re.compile(r"<(td|th)\b([^>]*)>(.*?)</\1\s*>", re.I | re.S)
_NUMBER = re.compile(r"^[<>≤≥~≈]?\s*[-+−]?\d")
_NO_ROWS = "Copy the specific table data row(s) containing the target value, not just the table title."
_CROSS_ROW = (
    "The excerpt mixes data rows. Include each row's own label and value in source order, "
    "or copy one complete target row."
)


@dataclass(frozen=True)
class _Row:
    start: int
    end: int
    # Half-open offsets in the normalized source. Keep cell boundaries through HTML removal.
    cells: list[tuple[int, int]]
    header: bool


def _table_text(text):
    # Keep adjacent cells separate even when one ends in a unit like '(mL)'.
    return _normalize_quote_text(unescape(text), table=True)


def _find_table_segment(source, rows, part, cursor):
    # A sample label may also occur in the title, and "0" may first occur inside
    # "R1000". Prefer a complete cell match to avoid losing the row identity.
    for row in rows:
        if row.header or row.end <= cursor:
            continue
        for left, right in row.cells:
            if left >= cursor and source[left:right] == part:
                return left
    return source.find(part, cursor)


def _table_layout(source, table):
    """Index one MinerU table. Its column headings often use td rather than th."""
    pieces, rows = [], []
    offset = 0

    def append(text):
        nonlocal offset
        start = offset
        pieces.append(text)
        offset += len(text) + 1
        return start, offset - 1

    append(_table_text(source[:table.start()]))
    end = _TABLE_END.search(source, table.end())
    body = source[table.end():end.start() if end else None]
    caption = _CAPTION.search(body)
    if caption:
        append(_table_text(caption[1]))
    head = _THEAD.search(body)
    need_header = True
    for row in _ROW.finditer(body):
        cells = [(tag.lower(), attrs, _table_text(raw)) for tag, attrs, raw in _CELL.findall(row[1])]
        cells = [cell for cell in cells if cell[2]]
        if not cells:
            continue
        # A spanning section label may introduce another header, or a list of definitions.
        group = len(cells) == 1 and "colspan" in cells[0][1].lower()
        explicit = all(tag == "th" for tag, _, _ in cells) or (head is not None and row.start() < head.end())
        values = [value for _, _, value in cells]
        numeric = any(_NUMBER.match(value) for value in values[1:])
        symbol = re.fullmatch(r"[A-Za-z]_?\d+", values[0])
        header = group or explicit or (need_header and not numeric and not symbol)
        spans_columns = any(_SPAN.search(attrs) for _, attrs, _ in cells)
        need_header = group or (header and not head and spans_columns)
        spans = [append(value) for value in values]
        rows.append(_Row(spans[0][0], spans[-1][1], spans, header))
    return " ".join(pieces), rows


def _row_problem(rows, spans):
    """Prevent a label in one row being paired with a different row's value."""
    data = []
    header_seen = False
    for row in rows:
        if not any(start < row.end and end > row.start for start, end in spans):
            continue
        if row.header:
            header_seen = True
            continue
        selected = []
        for left, right in row.cells:
            hits = [(start, end) for start, end in spans if start < right and end > left]
            if hits and not any(start <= left and end >= right for start, end in hits):
                return "Copy each selected data cell in full. Do not split or shorten a number or row label."
            selected.append(bool(hits))
        data.append(selected)
    if not data:
        if header_seen:
            return "The excerpt contains column headings only. Copy the target data row after the header."
        return _NO_ROWS
    if len(data) > 1 and any(not cells[0] or not any(cells[1:]) for cells in data):
        return _CROSS_ROW
    if len(data[0]) > 1 and not any(data[0][1:]):
        return "Copy the target data row with a complete value, including the original number and unit."
    return None


def quote_problem(quote, source_text, *, read_table=False):
    """Return actionable feedback, or None when all spans match the same reference."""
    if not quote or not source_text:
        return "Copy a non-empty verbatim excerpt in quote from the specified paper reference."
    table = read_table and _TABLE.search(source_text)
    if table:
        if len(_TABLE.findall(source_text)) != 1:
            return "Select a single table with read_table before publishing a row."
        source, rows = _table_layout(source_text, table)
        if not rows:
            return "No readable table rows found. Retrieve the original table or use a verified prose excerpt."
        normalize = _table_text
    else:
        if quote in source_text:
            return None
        source = _normalize_quote_text(source_text)
        normalize = _normalize_quote_text

    parts = _GAP.split(quote)
    if len(parts) > 4:
        return "Use at most 4 verbatim segments separated by ... or …. Prefer complete rows."
    spans = []
    cursor = 0
    for index, raw in enumerate(parts, 1):
        part = normalize(raw)
        if not any(ch.isalnum() for ch in part):
            return f"Segment {index} is empty. Copy text on both sides of each ellipsis."
        start = _find_table_segment(source, rows, part, cursor) if table else source.find(part, cursor)
        if start < 0:
            if part in source:
                return (f"Segment {index} is out of order or overlaps another segment. "
                        "Copy excerpts in source order, with headings before data rows.")
            return (f"Segment {index} was not found in this reference. Copy the original words and numbers "
                    "verbatim, using ... for omissions. Do not paraphrase or rewrite formulas.")
        cursor = start + len(part)
        spans.append((start, cursor))
    return _row_problem(rows, spans) if table else None
