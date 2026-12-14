"""Read the active library's compact paper directory without a model/tool call."""
from contextlib import closing
import json
import re
import sqlite3
import unicodedata
from pathlib import Path


def routing_catalog(directory):
    """Topic hints only for active documents; new documents retain their real identity."""
    hints = json.loads(Path(__file__).with_name('routing_catalog.json').read_text('utf8'))
    result = []
    for item in directory or []:
        did = item.get('document_id', '')
        hint = hints.get(did, {})
        result.append(dict(document_id=did, filename=str(item.get('filename', ''))[:200],
                           title=str(hint.get('title') or item.get('title', ''))[:350],
                           label=hint.get('label', ''), topics=hint.get('topics', ''),
                           metadata_status='curated_topic_hint' if hint else 'identity_only'))
    return result


def routing_catalog_prompt(catalog):
    """Planner needs scope anchors; full identities remain in the trace and specialist directory."""
    anchors = [[item['label'] or item['title'] or item['filename'] or item['document_id'],
                item['topics']] for item in catalog]
    return '\nCatalog [paper, scope]; routing hints only, not evidence:\n' + json.dumps(
        anchors, ensure_ascii=False, separators=(',', ':'))


_YEAR_RE = re.compile(r'^((?:19|20)\d{2})[a-z]?$')
_CJK_RE = re.compile(r'[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]+')
_CN_WRAPPER_RE = re.compile(
    r'\s*(?:的\s*(?:论文|文献|文章|研究|报告)|(?:这篇|该)\s*(?:论文|文献|文章|研究)|一文|'
    r'(?<=[\)\]等\da-z])\s*(?:论文|文献|文章|研究|报告))$'
)
_EN_WRAPPER_RE = re.compile(r'\s+(?:paper|study|article|report|document)$')
_WESTERN_PERSON = (
    r'(?:[a-z](?:\.\s*|\s+)){0,3}'
    r'[a-z][a-z\'\-]+'
    r'(?:\s+(?:[a-z]\.(?:\s*[a-z]\.)*|[a-z][a-z\'\-]+\.?)){0,3}'
    r'(?:,\s*(?:[a-z]\.(?:\s*[a-z]\.){0,2}|[a-z][a-z\'\-]+(?:\s+[a-z]\.)?))?'
)
_WESTERN_CITATION_RE = re.compile(
    rf'^{_WESTERN_PERSON}'
    rf'(?:\s*(?:,|&|and|with|与|和|、)\s*{_WESTERN_PERSON}){{0,5}}'
    r'(?:\s*(?:,?\s*et\s+al\.?|等(?:人)?))?'
    r'\s*[\(\[,，]?\s*((?:19|20)\d{2})[a-z]?\s*[\)\]]?$'
)
_CJK_CITATION_RE = re.compile(
    r'^[\u3400-\u4dbf\u4e00-\u9fff]{2,4}'
    r'(?:等(?:人)?|(?:[、与和][\u3400-\u4dbf\u4e00-\u9fff]{2,4}){1,3}(?:等(?:人)?)?)?'
    r'\s*[\(\[,，]?\s*((?:19|20)\d{2})[a-z]?\s*[\)\]]?$'
)
_STOPWORDS = frozenset({
    'a', 'an', 'and', 'as', 'at', 'by', 'for', 'from', 'in', 'into', 'of', 'on', 'or', 'the', 'to', 'using', 'via',
    'with',
})
_NON_CITATION_STOPWORDS = _STOPWORDS - {'and', 'with', 'a'}
_GENERIC_WORDS = _STOPWORDS | frozenset({
    'al', 'et', 'paper', 'papers', 'study', 'studies', 'article', 'report', 'literature', 'document', 'doc', 'pdf',
    'file', 'notes', 'review', 'work', 'research', 'table', 'figure', 'fig', 'section',
})
_AUTHOR_CONNECTORS = frozenset({
    'and', 'with', 'et', 'al', 'paper', 'papers', 'study', 'article', 'report', 'document',
})
_CJK_AUTHOR_CONNECTORS_RE = re.compile(r'等(?:人)?|[与和及]')
_CJK_GENERIC_MENTIONS = frozenset({
    '论文', '文献', '文章', '研究', '报告', '这篇论文', '这篇文献', '该论文', '该文献', '相关论文', '相关文献',
})
_SPELLING_EQUIV = {
    'fibre': 'fiber',
    'fibres': 'fibers',
    'nanofibre': 'nanofiber',
    'nanofibres': 'nanofibers',
    'microfibre': 'microfiber',
    'microfibres': 'microfibers',
    'modelling': 'modeling',
}


def _normalize_text(value):
    if not value:
        return ''
    folded = unicodedata.normalize('NFKD', str(value).casefold())
    return ''.join(c for c in folded if not unicodedata.combining(c))


def _strip_quotes(value):
    return value.strip().strip('《》「」『』“”"\'').strip()


def _strip_cn_wrapper(value):
    stripped = _strip_quotes(value)
    cleaned = _CN_WRAPPER_RE.sub('', stripped)
    return _strip_quotes(cleaned) or stripped


def _strip_full_wrapper(value):
    cn_cleaned = _strip_cn_wrapper(value)
    cleaned = _EN_WRAPPER_RE.sub('', cn_cleaned)
    return _strip_quotes(cleaned) or cn_cleaned


def _identity_words(value):
    return [
        _SPELLING_EQUIV.get(token, token)
        for token in re.findall(r'[a-z0-9]+|[^\W\d_a-z]+', _normalize_text(value))
    ]


def _is_sublist(sub, seq):
    n = len(sub)
    return bool(n) and any(seq[i:i + n] == sub for i in range(len(seq) - n + 1))


def _contains_compact(needle, haystack):
    if not needle or not haystack:
        return False
    start = 0
    while True:
        idx = haystack.find(needle, start)
        if idx < 0:
            return False
        before_ok = (idx == 0 or not (needle[0].isascii() and needle[0].isalnum()
                                      and haystack[idx - 1].isascii() and haystack[idx - 1].isalnum()))
        end = idx + len(needle)
        after_ok = (end == len(haystack) or not (needle[-1].isascii() and needle[-1].isalnum()
                                                 and haystack[end].isascii() and haystack[end].isalnum()))
        if before_ok and after_ok:
            return True
        start = idx + 1


def _author_spec(author):
    norm = _normalize_text(author)
    cjk = ''.join(_CJK_RE.findall(norm))
    if cjk:
        return dict(cjk=cjk, surname=[], words=[])
    words = [w for w in _identity_words(norm) if w.isascii()]
    if ',' in norm:
        surname = [w for w in _identity_words(norm.split(',', 1)[0]) if w.isascii()]
    else:
        surname = words[-1:]
    if len(surname) == 1 and len(surname[0]) < 2:
        surname = []
    return dict(cjk='', surname=surname, words=words)


def _author_matches(spec, mention_words, mention_cjk):
    if spec['cjk']:
        return len(spec['cjk']) >= 2 and spec['cjk'] in mention_cjk
    return bool(spec['surname']) and _is_sublist(spec['surname'], mention_words)


def _extract_year(token):
    match = _YEAR_RE.fullmatch(token)
    return match.group(1) if match else ''


def _is_explicit_citation(cleaned):
    if not cleaned:
        return False
    if _CJK_CITATION_RE.fullmatch(cleaned):
        return True
    if not _WESTERN_CITATION_RE.fullmatch(cleaned):
        return False
    words = _identity_words(cleaned)
    return not any(w in _NON_CITATION_STOPWORDS for w in words)


def _authors_cover_mention(matched_specs, full_latin, full_cjk):
    allowed_latin = set(_AUTHOR_CONNECTORS)
    for spec in matched_specs:
        surname_set = set(spec['surname'])
        for w in spec['words']:
            allowed_latin.add(w)
            if w not in surname_set and w:
                allowed_latin.add(w[0])
    if any(w not in allowed_latin for w in full_latin):
        return False
    cjk_residual = full_cjk
    for cjk_name in sorted({spec['cjk'] for spec in matched_specs if len(spec['cjk']) >= 2},
                           key=len, reverse=True):
        cjk_residual = cjk_residual.replace(cjk_name, '')
    cjk_residual = _CJK_AUTHOR_CONNECTORS_RE.sub('', cjk_residual)
    return not cjk_residual


def matching_paper_ids(directory, mention):
    """Dynamically match paper mentions against directory titles, filenames, labels, authors, and years."""
    if not directory or not isinstance(mention, str):
        return set()
    norm_mention = _normalize_text(mention)
    raw_words = _identity_words(norm_mention)
    if not raw_words:
        return set()
    cn_cleaned = _strip_cn_wrapper(norm_mention)
    full_cleaned = _strip_full_wrapper(norm_mention)
    cn_words = _identity_words(cn_cleaned)
    full_words = _identity_words(full_cleaned)
    mention_years = {y for w in raw_words if (y := _extract_year(w))}
    is_explicit_citation = _is_explicit_citation(full_cleaned)
    cn_compact = ''.join(cn_words)
    cn_cjk = ''.join(_CJK_RE.findall(cn_cleaned))
    full_cjk = ''.join(_CJK_RE.findall(full_cleaned))
    full_latin = [w for w in full_words if w.isascii() and not _extract_year(w)]

    cn_non_stop = [w for w in cn_words if w not in _STOPWORDS]
    cn_content = [w for w in cn_words if w not in _GENERIC_WORDS]
    cn_ascii_content = [w for w in cn_content if w.isascii() and len(w) >= 2]
    can_partial_cjk = (
        bool(cn_cjk) and cn_cjk not in _CJK_GENERIC_MENTIONS
        and (len(cn_cjk) >= 4 or (len(cn_cjk) >= 2 and bool(cn_ascii_content)))
    )
    can_partial_latin_slice = (
        not cn_cjk and len(cn_words) >= 2 and len(cn_non_stop) >= 2
        and len(cn_content) >= 1 and sum(len(w) for w in cn_non_stop) >= 8
    )
    can_partial_latin_subset = (
        not cn_cjk and len(cn_content) >= 3 and sum(len(w) for w in cn_content) >= 12
    )

    fallback_latin_names = [
        w for w in full_latin if w not in _AUTHOR_CONNECTORS and w not in _STOPWORDS and len(w) >= 2
    ]
    fallback_cjk_names = [
        part for chunk in _CJK_RE.findall(full_cleaned)
        for part in _CJK_AUTHOR_CONNECTORS_RE.split(chunk)
        if len(part) >= 2 and part not in _CJK_GENERIC_MENTIONS
    ]

    exact = set()
    author_year_scores = {}
    partial_title = set()
    author_only = set()

    for item in directory:
        document_id = item.get('document_id')
        if not isinstance(document_id, str) or not document_id:
            continue
        title = str(item.get('title') or '')
        label = str(item.get('label') or '')
        filename = str(item.get('filename') or '')
        stem = Path(filename).stem if filename else ''
        aliases = item.get('aliases') or ()
        if isinstance(aliases, str):
            aliases = (aliases,)
        title_parts = [title]
        if ' / ' in title:
            title_parts.extend(part.strip() for part in title.split(' / ') if part.strip())
        exact_names = [document_id, label, stem, *title_parts, *(str(a) for a in aliases if a)]

        if any(
            (name_words := _identity_words(name))
            and (raw_words == name_words or cn_words == name_words or full_words == name_words)
            for name in exact_names
        ):
            exact.add(document_id)
            continue

        year_value = item.get('year')
        year = str(year_value).strip() if year_value is not None and str(year_value).strip() else ''
        year_conflict = bool(mention_years and year and year not in mention_years)
        authors = [str(a) for a in (item.get('authors') or ()) if str(a).strip()]
        author_specs = [_author_spec(a) for a in authors]

        if mention_years:
            if author_specs and year and year in mention_years:
                matched_specs = [spec for spec in author_specs if _author_matches(spec, full_words, full_cjk)]
                matched_count = len(matched_specs)
                first_matched = _author_matches(author_specs[0], full_words, full_cjk)
                if first_matched or matched_count >= 2:
                    if is_explicit_citation and not _authors_cover_mention(matched_specs, full_latin, full_cjk):
                        continue
                    token_hits = sum(
                        len(spec['cjk']) if spec['cjk'] and spec['cjk'] in full_cjk else
                        sum(1 for w in spec['words'] if len(w) >= 2 and w in full_words)
                        for spec in matched_specs
                    )
                    author_year_scores[document_id] = (matched_count, token_hits)
                    continue
            elif not author_specs and not year_conflict and (fallback_latin_names or fallback_cjk_names):
                meta_text = ' '.join(part for part in (label, stem, title) if part)
                meta_words = set(_identity_words(meta_text))
                meta_cjk = ''.join(_CJK_RE.findall(_normalize_text(meta_text)))
                if (mention_years <= meta_words
                        and all(tok in meta_words for tok in fallback_latin_names)
                        and all(part in meta_cjk for part in fallback_cjk_names)):
                    author_year_scores[document_id] = (1, len(fallback_latin_names) + len(fallback_cjk_names))
                    continue

        if not year_conflict and (can_partial_cjk or can_partial_latin_slice or can_partial_latin_subset):
            match_words = [w for w in cn_words if not (year and _extract_year(w) == year)]
            match_compact = ''.join(match_words)
            match_content = [w for w in cn_content if not (year and _extract_year(w) == year)]
            match_non_stop = [w for w in cn_non_stop if not (year and _extract_year(w) == year)]
            allow_latin_slice = (
                not cn_cjk and len(match_words) >= 2 and len(match_non_stop) >= 2
                and len(match_content) >= 1 and sum(len(w) for w in match_non_stop) >= 8
            )
            allow_latin_subset = (
                not cn_cjk and len(match_content) >= 3 and sum(len(w) for w in match_content) >= 12
            )
            partial_targets = [t for t in (*title_parts, stem, label) if t]
            matched_partial = False
            for target in partial_targets:
                t_words = _identity_words(target)
                if not t_words:
                    continue
                if can_partial_cjk:
                    if _contains_compact(match_compact, ''.join(t_words)):
                        matched_partial = True
                        break
                else:
                    if allow_latin_slice and _is_sublist(match_words, t_words):
                        matched_partial = True
                        break
                    if allow_latin_subset and all(w in t_words for w in match_content):
                        matched_partial = True
                        break
            if matched_partial:
                partial_title.add(document_id)
                continue

        if not mention_years and author_specs and _author_matches(author_specs[0], full_words, full_cjk):
            matched_specs = [spec for spec in author_specs if _author_matches(spec, full_words, full_cjk)]
            if _authors_cover_mention(matched_specs, full_latin, full_cjk):
                author_only.add(document_id)

    if exact:
        return exact
    if author_year_scores:
        best = max(author_year_scores.values())
        return {doc_id for doc_id, score in author_year_scores.items() if score == best}
    if partial_title:
        return partial_title
    return author_only


def paper_scope_conflict(directory, mention, document_id):
    """Return True when document_id has structured author+year identity contradicting an explicit citation."""
    if not directory or not isinstance(mention, str) or not isinstance(document_id, str) or not document_id:
        return False
    item = next((entry for entry in directory if entry.get('document_id') == document_id), None)
    if not item:
        return False
    authors = [str(a) for a in (item.get('authors') or ()) if str(a).strip()]
    year = item.get('year')
    if not authors or year is None or not str(year).strip():
        return False
    cleaned = _strip_full_wrapper(_normalize_text(mention))
    if not _is_explicit_citation(cleaned):
        return False
    return document_id not in matching_paper_ids([item], mention)


_EVAL_QUESTION_BODY_RE = re.compile(r'(?:^|\n)##\s*本题\s*\n(.*)', re.S)
_BOOK_TITLE_RE = re.compile(r'《([^《》]{4,120})》')


def extract_user_question(text):
    """Return the actual question body, stripping benchmark prompt wrappers when present."""
    if not isinstance(text, str):
        return ''
    match = _EVAL_QUESTION_BODY_RE.search(text)
    return match.group(1).strip() if match else text


_PROXIMITY_BARRIER_RE = re.compile(r'(?<![0-9])(?:19|20)\d{2}(?![0-9])|[《》\n。！？；;]')


def _author_year_proximate(norm_q, author_spec, year):
    """True when the first author and 4-digit publication year appear close together in one citation span."""
    year_spans = [m.span() for m in re.finditer(rf'(?<![0-9]){re.escape(year)}(?![0-9])', norm_q)]
    if not year_spans:
        return False
    if author_spec['cjk'] and len(author_spec['cjk']) >= 2:
        pat = re.escape(author_spec['cjk'])
    elif author_spec['surname']:
        pat = r'(?<![a-z0-9])' + r'[\s\-]+'.join(re.escape(w) for w in author_spec['surname']) + r'(?![a-z0-9])'
    else:
        return False
    author_spans = [m.span() for m in re.finditer(pat, norm_q)]
    for a_start, a_end in author_spans:
        for y_start, y_end in year_spans:
            if 0 <= y_start - a_end <= 32:
                if not _PROXIMITY_BARRIER_RE.search(norm_q[a_end:y_start]):
                    return True
            elif 0 <= a_start - y_end <= 16:
                if not _PROXIMITY_BARRIER_RE.search(norm_q[y_end:a_start]):
                    return True
    return False


def find_referenced_papers(directory, question):
    """Return [(document_id, display_label), ...] for active library papers explicitly named in question."""
    if not directory or not isinstance(question, str):
        return []
    body = extract_user_question(question)
    norm_q = _normalize_text(body)
    q_words = _identity_words(norm_q)
    if not q_words:
        return []
    book_titles = [''.join(_identity_words(bt)) for bt in _BOOK_TITLE_RE.findall(body)]
    book_titles = [bt for bt in book_titles if bt]
    q_compact = ''.join(q_words)
    hits = []
    seen = set()
    for item in directory:
        did = item.get('document_id')
        if not isinstance(did, str) or not did or did in seen:
            continue
        title = str(item.get('title') or '')
        label = str(item.get('label') or '')
        filename = str(item.get('filename') or '')
        year_val = item.get('year')
        year = str(year_val).strip() if year_val is not None and str(year_val).strip() else ''
        authors = [str(a) for a in (item.get('authors') or ()) if str(a).strip()]
        title_compact = ''.join(_identity_words(title))

        matched = False
        if title_compact and any(bt in title_compact for bt in book_titles):
            matched = True
        if not matched and year and authors:
            if _author_year_proximate(norm_q, _author_spec(authors[0]), year):
                matched = True
        if not matched and label:
            label_words = _identity_words(label)
            if len(label_words) >= 2 and _is_sublist(label_words, q_words):
                matched = True
        if not matched and title:
            for part in (p.strip() for p in title.split(' / ') if p.strip()):
                part_words = _identity_words(part)
                part_compact = ''.join(part_words)
                if ((len(part_words) >= 4 and len(part_compact) >= 16)
                        or (bool(_CJK_RE.search(part)) and len(part_compact) >= 8)):
                    if _contains_compact(part_compact, q_compact):
                        matched = True
                        break
        if matched:
            seen.add(did)
            hits.append((did, label or title[:60] or filename or did))
    return hits


def load_paper_directory(root):
    root = Path(root)
    identities = json.loads(Path(__file__).with_name('paper_identities.json').read_text('utf8'))
    with closing(sqlite3.connect((root/'metadata.sqlite3').resolve().as_uri()+'?mode=ro', uri=True)) as db:
        rows = db.execute('SELECT id, filename, file_hash FROM documents WHERE EXISTS '
            '(SELECT 1 FROM chunks WHERE chunks.document_id=documents.id) ORDER BY id').fetchall()
    documents = []
    for did, filename, file_hash in rows:
        title = ''
        if re.fullmatch(r'doc_[a-f0-9]+', did):
            path = root/'imports'/f'{did}.json'
            if path.is_file():
                info = json.loads(path.read_text('utf-8'))
                title = ' / '.join(t['title'] for t in info.get('organization', {}).get('document_titles', []))[:1500]
        item = dict(document_id=did, filename=filename, title=title,
                    authors=[], year=None, label='', identity_status='unverified')
        identity = identities.get(did)
        if identity and identity['pdf_sha256'] == file_hash:
            item.update({key: identity[key] for key in ('title', 'authors', 'year', 'label')})
            item.update(identity_status='verified_pdf_metadata', identity_source=identity['provenance'])
        documents.append(item)
    return documents
