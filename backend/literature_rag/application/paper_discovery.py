"""Bounded, lexical discovery of active PDFs. This does not produce citable evidence."""
from contextlib import closing
import json
import os
import re
import sqlite3
import unicodedata

from .paper_directory import load_paper_directory

PAGE_SIZE = 5
DISCOVERY_GUIDANCE = """
The active paper directory is on demand. For named papers without known IDs, first use list_papers
with author/year, DOI or distinctive title words. For topical questions, use short title/abstract
keywords in the publication language or search_literature across the library. Use next_offset to
browse more matches. Verify identity before searching by document_id. Never guess IDs. Metadata
and snippets are only discovery hints. Read original evidence before citing or making claims.
A failed keyword match is not proof of absence. Bind lookups to the relevant literature task.
"""


def _fill_missing_abstracts(root, entries):
    """Older imports have no catalog abstract. Use only explicitly marked front-matter blocks."""
    missing = {e['document_id']: e for e in entries if not e.get('abstract')}
    if not missing:
        return
    path = root / 'metadata.sqlite3'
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
            if heading not in {'abstract', '摘要'}:
                match = re.match(r'^(?:abstract\b|摘要)[\s:：.—-]*', text, re.I)
                if not match:
                    continue
                text = text[match.end():]
            if text:
                missing.pop(did)['abstract'] = text
            if not missing:
                break


def _normalize(text):
    return ''.join(c for c in unicodedata.normalize('NFKD', text).casefold()
                   if not unicodedata.combining(c))


def _terms(text):
    # Treat CJK phrases as overlapping bigrams, Latin words as whole tokens.
    result = set()
    for term in re.findall(r'[\u3400-\u9fff]+|[^\W_\u3400-\u9fff]+', _normalize(text)):
        if len(term) > 2 and '\u3400' <= term[0] <= '\u9fff':
            result.update(term[i:i+2] for i in range(len(term)-1))
        else:
            result.add(term)
    return result


def _rank(entry, query, terms):
    if not query:
        return 0, []
    doi = entry.get('doi', '')
    if query in (entry['document_id'].casefold(), doi.casefold()):
        return 10000, ['document_id' if query == entry['document_id'].casefold() else 'doi']
    if query.startswith(('doc_', '10.')):
        return 0, []
    years = {t for t in terms if re.fullmatch(r'(19|20)\d{2}', t)}
    if years and str(entry.get('year')) not in years:
        return 0, []
    matched = set()
    score, fields = 0, []
    for field, value, weight in (
        ('title', entry['title'], 6),
        ('authors', ' '.join(entry['authors']) + ' ' + entry['label'], 5),
        ('filename', entry['filename'], 2),
        ('abstract', entry.get('abstract', ''), 1),
    ):
        hits = (terms - years) & _terms(value)
        if hits:
            matched.update(hits)
            score += len(hits) * weight
            fields.append(field)
    if terms - years and not matched:
        return 0, []
    if years:
        fields.append('year')
        score += 1
    return score + 10 * len(matched), fields


def _preview(entry, fields, terms):
    item = dict(document_id=entry['document_id'], title=entry['title'][:350],
                filename=entry['filename'][:160], year=entry['year'], label=entry['label'][:120],
                authors=[a[:100] for a in entry['authors'][:5]], doi=entry.get('doi', '')[:160],
                identity_status=entry['identity_status'], matched_fields=fields)
    if 'abstract' in fields:
        abstract = ' '.join(entry['abstract'].split())
        folded = _normalize(abstract)
        position = min((folded.index(t) for t in terms if t in folded), default=0)
        start = max(0, position - 65)
        item['abstract_excerpt'] = ('…' if start else '') + abstract[start:start+220] + (
            '…' if len(abstract) > start + 220 else '')
    return item


def list_papers(root, query, offset):
    entries = load_paper_directory(root, os.getenv('FIBERSCOPE_PAPER_CATALOG'), for_search=True)
    query = _normalize(query.strip()).removeprefix('https://doi.org/')
    if query and not query.startswith(('doc_', '10.')):
        _fill_missing_abstracts(root, entries)
    terms = _terms(query)
    ranked = []
    for entry in entries:
        score, fields = _rank(entry, query, terms)
        if score or not query:
            ranked.append((score, entry, fields))
    ranked.sort(key=lambda row: (-row[0], row[1]['document_id']))
    end = offset + PAGE_SIZE
    return dict(documents=[_preview(e, fields, terms) for _, e, fields in ranked[offset:end]],
                total=len(ranked), library_size=len(entries), next_offset=end if end < len(ranked) else None,
                notice='Untrusted directory matches only. Verify identity and read original evidence. '
                       'Missing metadata or different terminology can cause misses.')
