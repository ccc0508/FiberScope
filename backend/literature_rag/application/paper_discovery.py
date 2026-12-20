"""Bounded, lexical discovery of active PDFs. This does not produce citable evidence."""
from collections import OrderedDict
from contextlib import closing
import json
import os
from pathlib import Path
import re
import sqlite3
import threading
import unicodedata

from .paper_directory import load_paper_directory

PAGE_SIZE = 5
_CACHE_SIZE = 4
_directory_cache: OrderedDict = OrderedDict()
_directory_lock = threading.Lock()
_DOI_PREFIX_RE = re.compile(r'^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)', re.I)
_DOI_RE = re.compile(r'^10\.\d{4,9}/')
_ABSTRACT_PREFIX_RE = re.compile(r'^(?:abstract\b|摘要)[\s:：.—-]*', re.I)

DISCOVERY_GUIDANCE = """
The active paper directory is on demand. For named papers without known IDs, first use list_papers
with author/year, DOI or distinctive title words. For topical questions, use short title/abstract
keywords in the publication language or search_literature across the library. Use next_offset to
browse more matches. Verify identity before searching by document_id. Never guess IDs. Metadata
and snippets are only discovery hints. Read original evidence before citing or making claims.
A failed keyword match is not proof of absence. Bind lookups to the relevant literature task.
"""


def _file_sig(path):
    if not path:
        return None
    p = Path(path)
    try:
        st = p.stat()
    except OSError:
        return (str(p), None, None)
    return (str(p.resolve()), st.st_mtime_ns, st.st_size)


def clear_discovery_cache():
    with _directory_lock:
        _directory_cache.clear()


def _fill_missing_abstracts(root, entries):
    """Older imports have no catalog abstract. Use only explicitly marked front-matter blocks."""
    missing = {e['document_id']: e for e in entries if not e.get('abstract')}
    if not missing:
        return
    path = root / 'metadata.sqlite3'
    if not path.is_file():
        return
    with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)) as db:
        fields = {row[1] for row in db.execute('PRAGMA table_info(chunks)')}
        if not {'page_start', 'chunk_index', 'text'} <= fields:
            return
        # Read only missing papers; never scan their entire text into the agent.
        rows = db.execute("""
            SELECT document_id, substr(text,1,4000) FROM chunks
            WHERE page_start <= 2 AND document_id IN (SELECT value FROM json_each(?))
            ORDER BY document_id, chunk_index
        """, (json.dumps(list(missing)),))
        for did, block in rows:
            if did not in missing or not block:
                continue
            label, marker, text = block.partition('[原文]')
            heading = re.sub(r'\s+', '', label.split(']')[-1]).casefold() if marker else ''
            text = (text if marker else block).strip()
            prefix = _ABSTRACT_PREFIX_RE.match(text)
            if heading in {'abstract', '摘要'}:
                if prefix:
                    text = text[prefix.end():]
            else:
                if not prefix:
                    continue
                text = text[prefix.end():]
            if text:
                missing.pop(did)['abstract'] = text
            if not missing:
                break


def _load_entries(root, catalog_path, *, with_abstracts):
    root = Path(root)
    key = (_file_sig(root / 'metadata.sqlite3'), _file_sig(catalog_path), bool(with_abstracts))
    with _directory_lock:
        cached = _directory_cache.get(key)
        if cached is not None:
            _directory_cache.move_to_end(key)
            return cached
    entries = load_paper_directory(root, catalog_path, for_search=True)
    if with_abstracts:
        _fill_missing_abstracts(root, entries)
    with _directory_lock:
        _directory_cache[key] = entries
        _directory_cache.move_to_end(key)
        while len(_directory_cache) > _CACHE_SIZE:
            _directory_cache.popitem(last=False)
    return entries


def _normalize(text):
    return ''.join(c for c in unicodedata.normalize('NFKD', text).casefold()
                   if not unicodedata.combining(c))


def _normalize_with_map(text):
    """Normalize text while mapping each normalized index back to its original offset."""
    chars, offsets = [], []
    for index, ch in enumerate(text):
        for piece in unicodedata.normalize('NFKD', ch).casefold():
            if not unicodedata.combining(piece):
                chars.append(piece)
                offsets.append(index)
    return ''.join(chars), offsets


def _terms(text):
    # Treat CJK phrases as overlapping bigrams, Latin words as whole tokens.
    result = set()
    for term in re.findall(r'[\u3400-\u9fff]+|[^\W_\u3400-\u9fff]+', _normalize(text)):
        if len(term) > 2 and '\u3400' <= term[0] <= '\u9fff':
            result.update(term[i:i+2] for i in range(len(term)-1))
        else:
            result.add(term)
    return result


def _is_exact_identifier(query):
    return bool(_DOI_RE.match(query) or (query.startswith('doc_') and ' ' not in query))


def _rank(entry, query, terms):
    if not query:
        return 0, [], set()
    doi = _DOI_PREFIX_RE.sub('', _normalize(entry.get('doi', '').strip()))
    doc_id = entry['document_id'].casefold()
    if query == doc_id:
        return 10000, ['document_id'], set()
    if doi and query == doi:
        return 10000, ['doi'], set()
    if _is_exact_identifier(query):
        return 0, [], set()
    years = {t for t in terms if re.fullmatch(r'(19|20)\d{2}', t)}
    non_year_terms = terms - years
    year_match = bool(years and str(entry.get('year')) in years)
    matched_non_year = set()
    matched_years_in_text = set()
    abstract_hits = set()
    score, fields = 0, []
    for field, value, weight in (
        ('title', entry['title'], 6),
        ('authors', ' '.join(entry['authors']) + ' ' + entry['label'], 5),
        ('filename', entry['filename'], 2),
        ('abstract', entry.get('abstract', ''), 1),
    ):
        field_terms = _terms(value)
        hits = non_year_terms & field_terms
        year_hits = (years & field_terms) if field != 'authors' else set()
        if hits or year_hits:
            matched_non_year.update(hits)
            matched_years_in_text.update(year_hits)
            if field == 'abstract':
                abstract_hits.update(hits | year_hits)
            score += (len(hits) + len(year_hits)) * weight
            fields.append(field)
    if years and not year_match and not matched_years_in_text:
        return 0, [], set()
    if non_year_terms and not matched_non_year:
        return 0, [], set()
    if year_match:
        fields.append('year')
        score += 12
    matched = matched_non_year | matched_years_in_text
    return score + 10 * len(matched), fields, abstract_hits


def _first_hit_offset(folded, offsets, hits):
    positions = []
    for term in hits:
        if not term:
            continue
        if '\u3400' <= term[0] <= '\u9fff':
            pos = folded.find(term)
        else:
            match = re.search(r'(?<![^\W_\u3400-\u9fff])' + re.escape(term) + r'(?![^\W_\u3400-\u9fff])', folded)
            pos = match.start() if match else -1
        if pos >= 0 and pos < len(offsets):
            positions.append(offsets[pos])
    return min(positions, default=0)


def _preview(entry, fields, abstract_hits):
    item = dict(document_id=entry['document_id'], title=entry['title'][:350],
                filename=entry['filename'][:160], year=entry['year'], label=entry['label'][:120],
                authors=[a[:100] for a in entry['authors'][:5]], doi=entry.get('doi', '')[:160],
                identity_status=entry['identity_status'], matched_fields=fields)
    if 'abstract' in fields:
        abstract = ' '.join(entry['abstract'].split())
        folded, offsets = _normalize_with_map(abstract)
        position = _first_hit_offset(folded, offsets, abstract_hits)
        start = max(0, position - 65)
        item['abstract_excerpt'] = ('…' if start else '') + abstract[start:start+220] + (
            '…' if len(abstract) > start + 220 else '')
    return item


def list_papers(root, query, offset):
    query = _DOI_PREFIX_RE.sub('', _normalize(query.strip()))
    with_abstracts = bool(query and not _is_exact_identifier(query))
    entries = _load_entries(root, os.getenv('FIBERSCOPE_PAPER_CATALOG'), with_abstracts=with_abstracts)
    terms = _terms(query)
    ranked = []
    for entry in entries:
        score, fields, abstract_hits = _rank(entry, query, terms)
        if score or not query:
            ranked.append((score, entry, fields, abstract_hits))
    ranked.sort(key=lambda row: (-row[0], row[1]['document_id']))
    end = offset + PAGE_SIZE
    return dict(documents=[_preview(e, fields, abstract_hits) for _, e, fields, abstract_hits in ranked[offset:end]],
                total=len(ranked), library_size=len(entries), next_offset=end if end < len(ranked) else None,
                notice='Untrusted directory matches only. Verify identity and read original evidence. '
                       'Missing metadata or different terminology can cause misses.')
