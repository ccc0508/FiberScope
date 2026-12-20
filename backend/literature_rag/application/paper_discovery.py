"""Bounded, lexical discovery of active PDFs. This does not produce citable evidence."""
from collections import OrderedDict
from contextlib import closing
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3
import threading
import unicodedata
from uuid import uuid4
from filelock import FileLock

from .paper_directory import load_paper_directory

PAGE_SIZE = 5
_CACHE_SIZE = 4
_directory_cache: OrderedDict = OrderedDict()
_directory_lock = threading.Lock()
_DOI_PREFIX_RE = re.compile(r'^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)', re.I)
_DOI_RE = re.compile(r'^10\.\d{4,9}/')
_ABSTRACT_PREFIX_RE = re.compile(r'^(?:abstract\b|摘要)[\s:：.—-]*', re.I)
_FTS_SCHEMA_VERSION = 'paper-discovery-fts5-v1'
_FTS_FILENAME = 'paper-discovery-fts5.sqlite3'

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


def _fts_path(root, catalog_path):
    """Keep the discovery index beside the active snapshot, outside the catalog itself."""
    if catalog_path:
        return Path(catalog_path).with_suffix('.fts5.sqlite3')
    return Path(root) / _FTS_FILENAME


def _entry_signature(entries):
    payload = [
        (e.get('document_id', ''), e.get('filename', ''), e.get('title', ''),
         tuple(e.get('authors') or ()), e.get('year'), e.get('doi', ''), e.get('abstract', ''))
        for e in entries
    ]
    return sha256(json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()


def _fts_terms(text):
    """Prepare English tokens and Chinese overlapping bigrams for SQLite's unicode tokenizer."""
    return ' '.join(sorted(_terms(text)))


def _open_fts(root, catalog_path, entries):
    """Open or rebuild the persistent FTS5 candidate index for the active metadata snapshot."""
    path = _fts_path(root, catalog_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    signature = _entry_signature(entries)
    lock = FileLock(str(path) + '.lock', timeout=10)

    def current_database():
        db = sqlite3.connect(path, timeout=10)
        db.execute('PRAGMA busy_timeout=10000')
        try:
            existing = db.execute('SELECT value FROM discovery_meta WHERE key=?', ('signature',)).fetchone()
            version = db.execute('SELECT value FROM discovery_meta WHERE key=?', ('version',)).fetchone()
            if existing and existing[0] == signature and version and version[0] == _FTS_SCHEMA_VERSION:
                return db
        except sqlite3.DatabaseError:
            pass
        db.close()
        return None

    current = current_database() if path.is_file() else None
    if current is not None:
        return current
    with lock:
        current = current_database() if path.is_file() else None
        if current is not None:
            return current
        temporary = path.with_name(f'{path.name}.{uuid4().hex}.tmp')
        db = sqlite3.connect(temporary, timeout=10)
        try:
            db.execute('PRAGMA busy_timeout=10000')
            db.execute('CREATE TABLE discovery_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)')
            db.execute("""CREATE VIRTUAL TABLE paper_search_fts USING fts5(
                document_id UNINDEXED, title, authors, abstract, filename, year, doi,
                tokenize='unicode61')""")
            db.executemany(
                'INSERT INTO paper_search_fts(document_id,title,authors,abstract,filename,year,doi) VALUES (?,?,?,?,?,?,?)',
                ((e['document_id'], _fts_terms(e.get('title', '')), _fts_terms(' '.join(e.get('authors') or ()) + ' ' + e.get('label', '')),
                  _fts_terms(e.get('abstract', '')), _fts_terms(e.get('filename', '')), str(e.get('year') or ''),
                  _fts_terms(e.get('doi', ''))) for e in entries),
            )
            db.execute('INSERT INTO discovery_meta(key,value) VALUES(?,?)', ('signature', signature))
            db.execute('INSERT INTO discovery_meta(key,value) VALUES(?,?)', ('version', _FTS_SCHEMA_VERSION))
            db.commit()
        except Exception:
            try:
                db.close()
            finally:
                temporary.unlink(missing_ok=True)
            raise
        finally:
            db.close()
        os.replace(temporary, path)
    return sqlite3.connect(path, timeout=10)


def _fts_candidate_ids(db, query):
    terms = sorted(_terms(query))
    if not terms:
        return None
    expression = ' OR '.join('"' + term.replace('"', '""') + '"' for term in terms)
    try:
        return {row[0] for row in db.execute(
            'SELECT document_id FROM paper_search_fts WHERE paper_search_fts MATCH ?', (expression,)
        )}
    except sqlite3.DatabaseError:
        return None


def discovery_index_health(root, catalog_path=None):
    """Report whether the persistent directory index matches the active metadata."""
    catalog_path = catalog_path or os.getenv('FIBERSCOPE_PAPER_CATALOG')
    path = _fts_path(root, catalog_path)
    result = dict(index_path=str(path), active_papers=0, indexed_papers=0,
                  missing_document_ids=[], stale=False, fts5_available=False)
    try:
        entries = _load_entries(root, catalog_path, with_abstracts=True)
    except (sqlite3.DatabaseError, OSError) as error:
        result.update(error_code='metadata_unavailable', stale=True)
        return result
    result['active_papers'] = len(entries)
    try:
        db = _open_fts(root, catalog_path or os.getenv('FIBERSCOPE_PAPER_CATALOG'), entries)
        result['fts5_available'] = True
        result['indexed_papers'] = db.execute('SELECT count(*) FROM paper_search_fts').fetchone()[0]
        expected = {e['document_id'] for e in entries}
        indexed = {r[0] for r in db.execute('SELECT document_id FROM paper_search_fts')}
        result['missing_document_ids'] = sorted(expected - indexed)
        result['stale'] = bool(result['missing_document_ids'] or indexed - expected)
        db.close()
    except (sqlite3.DatabaseError, OSError) as error:
        result.update(stale=True, error_code='fts5_unavailable', error=str(error))
    return result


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
    catalog_path = os.getenv('FIBERSCOPE_PAPER_CATALOG')
    fts_db = None
    candidate_ids = None
    retrieval_method = 'lexical_fallback'
    try:
        fts_db = _open_fts(root, catalog_path, entries)
        candidate_ids = _fts_candidate_ids(fts_db, query)
        if candidate_ids is not None:
            retrieval_method = 'fts5+field_rank'
    except (sqlite3.DatabaseError, OSError):
        candidate_ids = None
    finally:
        if fts_db is not None:
            fts_db.close()
    ranked = []
    for entry in entries:
        if candidate_ids is not None and entry['document_id'] not in candidate_ids:
            continue
        score, fields, abstract_hits = _rank(entry, query, terms)
        if score or not query:
            ranked.append((score, entry, fields, abstract_hits))
    ranked.sort(key=lambda row: (-row[0], row[1]['document_id']))
    end = offset + PAGE_SIZE
    return dict(documents=[_preview(e, fields, abstract_hits) for _, e, fields, abstract_hits in ranked[offset:end]],
                total=len(ranked), library_size=len(entries), next_offset=end if end < len(ranked) else None,
                retrieval_method=retrieval_method,
                notice='Untrusted directory matches only. Verify identity and read original evidence. '
                       'Missing metadata or different terminology can cause misses.')
