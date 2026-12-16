"""Check excerpts against one delivered reference before releasing a dependent task."""

from dataclasses import dataclass
from html import unescape
import re


_QUOTE_SPACE_RE = re.compile(r"\s+")
_QUOTE_INLINE_TAG_RE = re.compile(r"</?(?:sup|sub|b|i|em|strong|span)\b[^>]*>", re.I)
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
    cleaned = unescape(text).translate(_QUOTE_TRANSLATE)
    cleaned = _QUOTE_INLINE_TAG_RE.sub("", cleaned)
    cleaned = _QUOTE_BLOCK_TAG_RE.sub(" ", cleaned).replace("|", " ")
    cleaned = cleaned.replace(r"\(", "(").replace(r"\)", ")").replace(r"\[", "(").replace(r"\]", ")")
    cleaned = re.sub(r"\$\$?", " ", cleaned)
    cleaned = _QUOTE_SCRIPT_BRACE_RE.sub(r"\1\2", cleaned)
    cleaned = _QUOTE_SCRIPT_SPACE_RE.sub(r"\1", cleaned)
    cleaned = _QUOTE_SPACE_RE.sub(" ", cleaned).strip()
    if table:
        # Keep outer spaces between adjacent cells like 'SR (mL)' and 'CSF (mL)',
        # while normalizing inner spaces introduced when stripping LaTeX '$...$'.
        cleaned = re.sub(r"\(\s+", "(", cleaned)
        cleaned = re.sub(r"\s+\)", ")", cleaned)
    else:
        cleaned = re.sub(r"\s*([()])\s*", r"\1", cleaned)
    cleaned = re.sub(r"\s+([.,;:])", r"\1", cleaned)
    while "((" in cleaned and "))" in cleaned:
        cleaned = cleaned.replace("((", "(").replace("))", ")")
    return cleaned


_GAP = re.compile(r"\.{3,}|…+")
_TABLE = re.compile(r"<table\b[^>]*>", re.I)
_TABLE_END = re.compile(r"</table\s*>", re.I)
_TABLE_BLOCK = re.compile(r"<table\b[^>]*>.*?(?:</table\s*>|$)", re.I | re.S)
_THEAD = re.compile(r"<thead\b[^>]*>.*?</thead\s*>", re.I | re.S)
_CAPTION = re.compile(r"<caption\b[^>]*>(.*?)</caption\s*>", re.I | re.S)
_ROW = re.compile(r"<tr\b[^>]*>(.*?)</tr\s*>", re.I | re.S)
_CELL = re.compile(r"<(td|th)\b([^>]*)>(.*?)</\1\s*>", re.I | re.S)
_COLSPAN_RE = re.compile(r"""\bcolspan\s*=\s*["']?(\d+)""", re.I)
_ROWSPAN_RE = re.compile(r"""\browspan\s*=\s*["']?(\d+)""", re.I)
_NUMBER = re.compile(r"^[<>≤≥~≈]?\s*[-+−]?\d")
_SYMBOL_KEY = re.compile(r"[A-Za-z]_?\d+")
_NO_ROWS = "Copy the specific table data row(s) containing the target value, not just the table title."
_HEADINGS_ONLY = "The excerpt contains column headings only. Copy the target data row after the header."
_MISSING_ROW_LABEL = "Copy the target data row with both its row label and target value."
_MISSING_ROW_VALUE = "Copy the target data row with a complete value, including the original number and unit."
_PARTIAL_CELL = "Copy each selected data cell in full. Do not split or shorten a number or row label."
_CROSS_ROW = (
    "The excerpt mixes data rows. Include each row's own label and value in source order, "
    "or copy one complete target row."
)
_ERROR_PRIORITY = {
    _CROSS_ROW: 5,
    _PARTIAL_CELL: 4,
    _MISSING_ROW_LABEL: 3,
    _MISSING_ROW_VALUE: 3,
    _HEADINGS_ONLY: 2,
    _NO_ROWS: 1,
}
_MAX_OCCURRENCES_PER_SEGMENT = 64
_MAX_BACKTRACK_LEAVES = 512


@dataclass(frozen=True)
class _Row:
    start: int
    end: int
    # Half-open offsets in the normalized source. Keep cell boundaries through HTML removal.
    cells: list[tuple[int, int]]
    header: bool
    has_rowspan_label: bool = False
    rowspan_parent: int | None = None


@dataclass(frozen=True)
class _ParsedRow:
    raw_start: int
    non_empty: list[tuple[str, int, int, str]]
    total_slots: int
    first_empty: bool
    in_thead: bool


def _span_value(attrs, pattern):
    match = pattern.search(attrs)
    if not match:
        return 1
    return max(1, int(match[1]))


def _table_text(text):
    return _normalize_quote_text(text, table=True)


_PLAIN_INT_RE = re.compile(r"^\d+(?:,\d{3})*$")


def _is_numeric_axis_header(values, following_rows):
    """Detect row-0 numeric column headings like 'Sample | 0 | 1000' or 'Recycling times | 0 | 1 | 3 | 5'."""
    if len(values) < 3 or _NUMBER.match(values[0]) or _SYMBOL_KEY.fullmatch(values[0]):
        return False
    if not all(_PLAIN_INT_RE.fullmatch(v) for v in values[1:]):
        return False
    nums = [int(v.replace(",", "")) for v in values[1:]]
    if not all(a < b for a, b in zip(nums, nums[1:])):
        return False
    return any(
        any(not _PLAIN_INT_RE.fullmatch(v) for _, _, _, v in r.non_empty[1:])
        for r in following_rows
    )


def _is_group_banner(parsed_row):
    if len(parsed_row.non_empty) != 1:
        return False
    _, cspan, _, value = parsed_row.non_empty[0]
    if _NUMBER.match(value):
        return False
    return cspan >= 2 or parsed_row.total_slots >= 2


def _parse_table_rows(body):
    head = _THEAD.search(body)
    parsed = []
    for row_match in _ROW.finditer(body):
        raw_cells = [
            (
                tag.lower(),
                _span_value(attrs, _COLSPAN_RE),
                _span_value(attrs, _ROWSPAN_RE),
                _table_text(raw),
            )
            for tag, attrs, raw in _CELL.findall(row_match[1])
        ]
        non_empty = [cell for cell in raw_cells if cell[3]]
        if not non_empty:
            continue
        total_slots = sum(cspan for _, cspan, _, _ in raw_cells)
        first_empty = bool(raw_cells and not raw_cells[0][3])
        in_thead = head is not None and head.start() <= row_match.start() < head.end()
        parsed.append(_ParsedRow(row_match.start(), non_empty, total_slots, first_empty, in_thead))
    return parsed, head is not None


def _table_layout(source):
    """Index all HTML tables in ``source``, keeping pre-table titles and post-table footnotes."""
    pieces, rows = [], []
    offset = 0

    def append(text):
        nonlocal offset
        if not text:
            return offset, offset
        start = offset
        pieces.append(text)
        offset += len(text) + 1
        return start, offset - 1

    pos = 0
    for table in _TABLE.finditer(source):
        if table.start() < pos:
            continue
        append(_table_text(source[pos:table.start()]))
        end = _TABLE_END.search(source, table.end())
        body = source[table.end():end.start() if end else None]
        pos = end.end() if end else len(source)
        caption = _CAPTION.search(body)
        if caption:
            append(_table_text(caption[1]))

        parsed_rows, has_thead = _parse_table_rows(body)
        need_header = True
        header_span_remaining = 0
        seen_header_values = set()
        active_rowspan_owner = None
        active_rowspan_remaining = 0

        for idx, parsed in enumerate(parsed_rows):
            cells = parsed.non_empty
            values = [value for _, _, _, value in cells]
            all_th = all(tag == "th" for tag, _, _, _ in cells)
            has_colspan_ge2 = any(cspan >= 2 for _, cspan, _, _ in cells)
            max_rowspan = max(rspan for _, _, rspan, _ in cells)
            first_rspan = cells[0][2]
            group_banner = _is_group_banner(parsed)
            numeric_tail = any(_NUMBER.match(value) for value in values[1:])
            symbol_key = bool(_SYMBOL_KEY.fullmatch(values[0]))
            grouped_kv_start = (
                first_rspan >= 2 and not has_colspan_ge2 and len(cells) >= 3
                and not all_th and not parsed.in_thead
            )

            if group_banner:
                header = True
            elif all_th or parsed.in_thead:
                header = True
            elif header_span_remaining > 0:
                header = True
            elif need_header:
                if grouped_kv_start:
                    header = False
                elif (has_colspan_ge2 or parsed.first_empty or tuple(values) in seen_header_values
                      or (idx == 0 and _is_numeric_axis_header(values, parsed_rows[idx + 1:]))):
                    header = True
                elif numeric_tail or symbol_key:
                    header = False
                else:
                    header = True
            else:
                header = False

            spans = [append(value) for value in values]
            row_index = len(rows)
            if header:
                rows.append(_Row(spans[0][0], spans[-1][1], spans, header=True))
                active_rowspan_owner = None
                active_rowspan_remaining = 0
                if not group_banner:
                    seen_header_values.add(tuple(values))
                if header_span_remaining > 0:
                    header_span_remaining -= 1
                if not group_banner and max_rowspan >= 2:
                    header_span_remaining = max(header_span_remaining, max_rowspan - 1)
                if group_banner:
                    # Peek within this group to decide whether the next row is a repeated column header
                    # (e.g. multi-part numeric tables) or a direct text-definition data row.
                    group_rows = []
                    for nxt in parsed_rows[idx + 1:]:
                        if _is_group_banner(nxt):
                            break
                        group_rows.append(nxt)
                    if not group_rows:
                        need_header = False
                    else:
                        first_next = group_rows[0]
                        first_next_vals = tuple(v for _, _, _, v in first_next.non_empty)
                        has_numeric_later = any(
                            any(_NUMBER.match(v) for _, _, _, v in r.non_empty[1:])
                            for r in group_rows[1:]
                        )
                        first_next_spans = any(c >= 2 or r >= 2 for _, c, r, _ in first_next.non_empty)
                        need_header = (
                            first_next_vals in seen_header_values
                            or first_next_spans
                            or first_next.first_empty
                            or has_numeric_later
                        )
                else:
                    need_header = not has_thead and (has_colspan_ge2 or header_span_remaining > 0)
            else:
                need_header = False
                header_span_remaining = 0
                if first_rspan >= 2:
                    rows.append(_Row(spans[0][0], spans[-1][1], spans, header=False, has_rowspan_label=True))
                    active_rowspan_owner = row_index
                    active_rowspan_remaining = first_rspan - 1
                elif active_rowspan_remaining > 0:
                    rows.append(_Row(spans[0][0], spans[-1][1], spans, header=False, rowspan_parent=active_rowspan_owner))
                    active_rowspan_remaining -= 1
                    if active_rowspan_remaining == 0:
                        active_rowspan_owner = None
                else:
                    rows.append(_Row(spans[0][0], spans[-1][1], spans, header=False))

    if pos < len(source):
        append(_table_text(source[pos:]))
    return " ".join(pieces), rows


def _is_complete_data_selection(selected):
    if len(selected) == 1:
        return selected[0]
    return selected[0] and any(selected[1:])


def _row_problem(rows, spans):
    """Prevent a label in one row being paired with a different row's value."""
    data_hits = {}
    header_seen = False
    for row_idx, row in enumerate(rows):
        if not any(start < row.end and end > row.start for start, end in spans):
            continue
        if row.header:
            header_seen = True
            continue
        selected = []
        for left, right in row.cells:
            hits = [(start, end) for start, end in spans if start < right and end > left]
            if hits and not any(start <= left and end >= right for start, end in hits):
                return _PARTIAL_CELL
            selected.append(bool(hits))
        data_hits[row_idx] = (row, selected)

    if not data_hits:
        return _HEADINGS_ONLY if header_seen else _NO_ROWS

    # A rowspan group label (e.g. 'Rice Straw' with rowspan=2) may precede one of its own
    # covered continuation rows without being treated as a cross-row mix.
    effective = []
    for row_idx, (row, selected) in data_hits.items():
        if row.has_rowspan_label and selected[0] and not any(selected[1:]):
            has_covered_child = any(
                child_row.rowspan_parent == row_idx and _is_complete_data_selection(child_sel)
                for child_row, child_sel in data_hits.values()
            )
            if has_covered_child:
                continue
        effective.append((row, selected))

    if not effective:
        return _MISSING_ROW_LABEL
    if len(effective) > 1:
        if any(not _is_complete_data_selection(cells) for _, cells in effective):
            return _CROSS_ROW
        return None
    _, cells = effective[0]
    if len(cells) > 1:
        if not cells[0]:
            return _MISSING_ROW_LABEL
        if not any(cells[1:]):
            return _MISSING_ROW_VALUE
    return None


def _candidate_spans(source, rows, part):
    data_exact, header_exact, other = [], [], []
    cell_bounds_data = {
        left: right
        for row in rows if not row.header
        for left, right in row.cells
    }
    row_ends_data = {row.start: row.end for row in rows if not row.header}
    cell_bounds_header = {
        left: right
        for row in rows if row.header
        for left, right in row.cells
    }
    pos = 0
    found = 0
    while found < _MAX_OCCURRENCES_PER_SEGMENT:
        idx = source.find(part, pos)
        if idx < 0:
            break
        end = idx + len(part)
        if cell_bounds_data.get(idx) == end or row_ends_data.get(idx) == end:
            data_exact.append((idx, end))
        elif cell_bounds_header.get(idx) == end:
            header_exact.append((idx, end))
        else:
            other.append((idx, end))
        pos = idx + 1
        found += 1
    return data_exact + header_exact + other


def _match_table_parts(source, rows, parts):
    candidates = []
    for index, part in enumerate(parts, 1):
        spans = _candidate_spans(source, rows, part)
        if not spans:
            return (f"Segment {index} was not found in this reference. Copy the original words and numbers "
                    "verbatim, using ... for omissions. Do not paraphrase or rewrite formulas.")
        candidates.append(spans)

    best_error = None
    best_priority = -1
    leaves = 0
    furthest_ordered = 0

    def search(idx, cursor, chosen):
        nonlocal best_error, best_priority, leaves, furthest_ordered
        if idx > furthest_ordered:
            furthest_ordered = idx
        if idx == len(candidates):
            leaves += 1
            err = _row_problem(rows, chosen)
            if err is None:
                return True
            prio = _ERROR_PRIORITY.get(err, 0)
            if prio > best_priority:
                best_priority = prio
                best_error = err
            return False
        for start, end in candidates[idx]:
            if start < cursor:
                continue
            chosen.append((start, end))
            if search(idx + 1, end, chosen):
                return True
            chosen.pop()
            if leaves >= _MAX_BACKTRACK_LEAVES:
                break
        return False

    if search(0, 0, []):
        return None
    if best_error is not None:
        return best_error
    bad_idx = min(furthest_ordered + 1, len(parts))
    return (f"Segment {bad_idx} is out of order or overlaps another segment. "
            "Copy excerpts in source order, with headings before data rows.")


def _has_min_prose_content(text, *, multi_segment=False):
    alnum = [ch for ch in text if ch.isalnum()]
    if not alnum:
        return False
    if not multi_segment:
        return True
    return len(alnum) >= 2 or any(not ch.isascii() for ch in alnum)


def quote_problem(quote, source_text, *, read_table=False):
    """Return actionable feedback, or None when all spans match the same reference."""
    if not quote or not source_text:
        return "Copy a non-empty verbatim excerpt in quote from the specified paper reference."
    table = bool(read_table and _TABLE.search(source_text))
    if table:
        source, rows = _table_layout(source_text)
        if not rows:
            return "No readable table rows found. Retrieve the original table or use a verified prose excerpt."
        # First allow literal '...'/'…' inside a table cell without splitting.
        if _GAP.search(quote):
            whole = _table_text(quote)
            if any(ch.isalnum() for ch in whole) and _match_table_parts(source, rows, [whole]) is None:
                return None
        parts_raw = _GAP.split(quote)
        if len(parts_raw) > 4:
            return "Use at most 4 verbatim segments separated by ... or …. Prefer complete rows."
        parts = []
        for index, raw in enumerate(parts_raw, 1):
            part = _table_text(raw)
            if not any(ch.isalnum() for ch in part):
                return f"Segment {index} is empty. Copy text on both sides of each ellipsis."
            parts.append(part)
        return _match_table_parts(source, rows, parts)

    whole_norm = _normalize_quote_text(quote)
    if not any(ch.isalnum() for ch in whole_norm):
        return "Copy a non-empty verbatim excerpt in quote from the specified paper reference."
    if quote in source_text:
        return None
    source = _normalize_quote_text(source_text)
    if whole_norm in source:
        return None

    parts_raw = _GAP.split(quote)
    if len(parts_raw) > 4:
        return "Use at most 4 verbatim segments separated by ... or …. Prefer complete rows."
    multi = len(parts_raw) > 1
    cursor = 0
    for index, raw in enumerate(parts_raw, 1):
        part = _normalize_quote_text(raw)
        if not any(ch.isalnum() for ch in part):
            return f"Segment {index} is empty. Copy text on both sides of each ellipsis."
        if not _has_min_prose_content(part, multi_segment=multi):
            return f"Segment {index} is too short. Copy meaningful verbatim phrases on both sides of each ellipsis."
        start = source.find(part, cursor)
        if start < 0:
            if part in source:
                return (f"Segment {index} is out of order or overlaps another segment. "
                        "Copy excerpts in source order, with headings before data rows.")
            return (f"Segment {index} was not found in this reference. Copy the original words and numbers "
                    "verbatim, using ... for omissions. Do not paraphrase or rewrite formulas.")
        cursor = start + len(part)
    return None


def _is_table_metadata(entry):
    if not isinstance(entry, dict):
        return False
    return (
        entry.get("kind") == "table"
        or entry.get("content_role") == "table"
        or (entry.get("locator") or {}).get("content_role") == "table"
    )


def entry_quote_problem(quote, entry, *, tool):
    """Validate ``quote`` against one delivered literature entry, gating HTML tables across all tools."""
    text = entry.get("text", "") if isinstance(entry, dict) else ""
    if tool == "read_table":
        return quote_problem(quote, text, read_table=True)

    if tool == "search_literature" and isinstance(entry, dict):
        source_chunks = entry.get("source_chunks") or []
        table_chunks = [
            chunk for chunk in source_chunks
            if isinstance(chunk, dict) and (chunk.get("kind") == "table" or _TABLE.search(chunk.get("text") or ""))
        ]
        if table_chunks:
            prose_chunks = [
                chunk for chunk in source_chunks
                if isinstance(chunk, dict) and chunk not in table_chunks
            ]
            if prose_chunks:
                prose_text = "\n\n".join(chunk.get("text") or "" for chunk in prose_chunks)
                if quote_problem(quote, prose_text, read_table=False) is None:
                    return None
            last_table_msg = None
            for chunk in table_chunks:
                msg = quote_problem(quote, chunk.get("text") or "", read_table=True)
                if msg is None:
                    return None
                last_table_msg = msg
            if _TABLE.search(text):
                combined_msg = quote_problem(quote, text, read_table=True)
                if combined_msg is None:
                    return None
                return combined_msg
            return last_table_msg

    if _is_table_metadata(entry):
        return quote_problem(quote, text, read_table=True)
    if _TABLE.search(text):
        prose_only = _TABLE_BLOCK.sub(" ", text)
        if quote_problem(quote, prose_only, read_table=False) is None:
            return None
        return quote_problem(quote, text, read_table=True)
    return quote_problem(quote, text, read_table=False)
