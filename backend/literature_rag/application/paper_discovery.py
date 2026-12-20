"""Bounded metadata and optional vector discovery of active PDFs. This does not produce citable evidence."""
from collections import OrderedDict
from contextlib import closing
from functools import lru_cache
from hashlib import sha256
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import threading
import unicodedata
from uuid import uuid4

from filelock import FileLock, Timeout

from literature_rag.config import PAPER_DISCOVERY_MIN_SCORE, PAPER_DISCOVERY_RELAXED_SCORE
from .paper_directory import load_paper_directory

PAGE_SIZE = 5
_CACHE_SIZE = 4
_directory_cache: OrderedDict = OrderedDict()
_directory_lock = threading.Lock()
_DOI_PREFIX_RE = re.compile(r'^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)', re.I)
_DOI_RE = re.compile(r'^10\.\d{4,9}/')
_ABSTRACT_PREFIX_RE = re.compile(r'^(?:abstract\b|摘要)[\s:：.—-]*', re.I)
_FTS_SCHEMA_VERSION = 'paper-discovery-fts5-v2'
_FTS_CACHE_DIR = 'discovery-cache'

DISCOVERY_GUIDANCE = """
The active paper directory is on demand. For named papers without known IDs, first use list_papers
with separate authors (array of surnames or full names on ONE paper), year (publication only), and
doi filters when provided. Do not guess filters. Keep all filters unchanged when paging. For topic
discovery, use short title/abstract keywords in the publication language. Use next_offset to
browse more matches. Verify identity before searching by document_id. Never guess IDs. Metadata
and snippets are only discovery hints. Read original evidence before citing or making claims.
If a named paper is ambiguous, narrow by title, co-author, year or DOI. Ask the user to clarify
when ambiguity remains. Never silently choose the first result. For topical searches compare relevant
papers. A vector match is a lead, never an author or publication identity check.
Honor a requested directory-first order and exact query: call list_papers and wait for the result.
Otherwise, for an unnamed paper identified by a measurement, process setting, value or test standard,
prefer search_literature directly without document_id. For a low_confidence lead, verify the actual
condition in the original text before relying on it. A directory miss is not proof of absence.
When fallback recommends a full-library search and the user needs paper evidence, use the same
task and try search_literature without document_id if budget allows. Keep the critical values and
units in the query (PFI 2000 revolutions is a condition, not a year). Never drop an identity filter.
Skip body search for metadata-only requests. If a full-library search already checked this target,
do not repeat it or enumerate the library to prove absence. If only unrelated passages were found,
say the search did not find support. Do not claim the entire library lacks it or cite unrelated results.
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
        _field_terms.cache_clear()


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


def _load_entries_with_signature(root, catalog_path, *, with_abstracts):
    root = Path(root)
    key = (_file_sig(root / 'metadata.sqlite3'), _file_sig(catalog_path),
           _file_sig(str(catalog_path) + '-wal') if catalog_path else None, bool(with_abstracts))
    with _directory_lock:
        cached = _directory_cache.get(key)
        if cached is not None:
            _directory_cache.move_to_end(key)
            return cached
    entries = load_paper_directory(root, catalog_path, for_search=True)
    if with_abstracts:
        _fill_missing_abstracts(root, entries)
    signature = _entry_signature(entries) if with_abstracts else None
    value = (entries, signature)
    with _directory_lock:
        _directory_cache[key] = value
        _directory_cache.move_to_end(key)
        while len(_directory_cache) > _CACHE_SIZE:
            _directory_cache.popitem(last=False)
    return value


def _load_entries(root, catalog_path, *, with_abstracts):
    return _load_entries_with_signature(root, catalog_path, with_abstracts=with_abstracts)[0]


def _fts_path(root, catalog_path):
    """Isolate each snapshot's discovery index outside immutable library directories."""
    root_hash = sha256(str(Path(root).resolve()).encode('utf-8')).hexdigest()[:16]
    override = os.getenv('FIBERSCOPE_DISCOVERY_CACHE_DIR')
    if override:
        base = Path(override)
    elif catalog_path:
        base = Path(catalog_path).resolve().parent / _FTS_CACHE_DIR
    else:
        base = Path(tempfile.gettempdir()) / 'fiberscope-paper-discovery'
    return base / f'{root_hash}.fts5.sqlite3'


def remove_discovery_cache(root, catalog_path):
    """Retire only the derived cache for this snapshot while holding its build lock."""
    path = _fts_path(root, catalog_path)
    if path.is_file():
        with FileLock(str(path) + '.lock', thread_local=False, timeout=5):
            path.unlink(missing_ok=True)


def _entry_signature(entries):
    payload = [
        (e.get('document_id', ''), e.get('filename', ''), e.get('title', ''),
         tuple(e.get('authors') or ()), e.get('label', ''), e.get('year'),
         e.get('doi', ''), e.get('abstract', ''))
        for e in entries
    ]
    return sha256(json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()


def _fts_terms(text):
    """Prepare English tokens and Chinese overlapping bigrams for SQLite's unicode tokenizer."""
    return ' '.join(sorted(_terms(text)))


def _fts5_supported():
    try:
        with closing(sqlite3.connect(':memory:')) as db:
            db.execute("CREATE VIRTUAL TABLE _probe USING fts5(x, tokenize='unicode61')")
        return True
    except sqlite3.DatabaseError:
        return False


def _open_fts_readonly(path, expected_signature=None, *, expected_ids=None):
    if not path.is_file():
        return None
    db = sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True, timeout=5)
    try:
        existing = db.execute('SELECT value FROM discovery_meta WHERE key=?', ('signature',)).fetchone()
        version = db.execute('SELECT value FROM discovery_meta WHERE key=?', ('version',)).fetchone()
        if not existing or not version or version[0] != _FTS_SCHEMA_VERSION:
            db.close()
            return None
        if expected_signature is not None and existing[0] != expected_signature:
            db.close()
            return None
        if expected_ids is not None:
            ids = [r[0] for r in db.execute('SELECT document_id FROM paper_search_fts')]
            if len(ids) != len(expected_ids) or set(ids) != expected_ids:
                db.close()
                return None
        return db
    except sqlite3.DatabaseError:
        db.close()
        return None


def _open_fts(root, catalog_path, entries, *, signature=None):
    """Open a matching read-only FTS5 index, or atomically rebuild via a temp database."""
    path = _fts_path(root, catalog_path)
    signature = signature or _entry_signature(entries)
    expected_ids = {entry['document_id'] for entry in entries}
    existing = _open_fts_readonly(path, signature, expected_ids=expected_ids)
    if existing is not None:
        return existing
    path.parent.mkdir(parents=True, exist_ok=True)
    with FileLock(str(path) + '.lock', thread_local=False, timeout=10):
        existing = _open_fts_readonly(path, signature, expected_ids=expected_ids)
        if existing is not None:
            return existing
        tmp = path.with_name(f'{path.stem[:24]}.{uuid4().hex[:8]}.tmp')
        try:
            with closing(sqlite3.connect(tmp, timeout=10)) as db:
                db.execute('PRAGMA journal_mode=DELETE')
                db.execute('CREATE TABLE discovery_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)')
                db.execute("""CREATE VIRTUAL TABLE paper_search_fts USING fts5(
                    document_id UNINDEXED, title, authors, abstract, filename, year, doi,
                    tokenize='unicode61')""")
                db.executemany(
                    'INSERT INTO paper_search_fts(document_id,title,authors,abstract,filename,year,doi) VALUES (?,?,?,?,?,?,?)',
                    ((e['document_id'], _fts_terms(e.get('title', '')),
                      _fts_terms(' '.join(e.get('authors') or ()) + ' ' + e.get('label', '')),
                      _fts_terms(e.get('abstract', '')), _fts_terms(e.get('filename', '')),
                      str(e.get('year') or ''), _fts_terms(e.get('doi', ''))) for e in entries),
                )
                db.execute('INSERT INTO discovery_meta(key,value) VALUES(?,?)', ('signature', signature))
                db.execute('INSERT INTO discovery_meta(key,value) VALUES(?,?)', ('version', _FTS_SCHEMA_VERSION))
                db.commit()
            tmp.replace(path)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
    reopened = _open_fts_readonly(path, signature, expected_ids=expected_ids)
    if reopened is None:
        raise sqlite3.DatabaseError('Built FTS5 index could not be verified')
    return reopened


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


def discovery_index_health(root, catalog_path=None, *, rebuild=False):
    """Inspect whether the persistent directory index matches active metadata without mutating unless rebuild=True."""
    effective_catalog = catalog_path if catalog_path is not None else os.getenv('FIBERSCOPE_PAPER_CATALOG')
    entries, signature = _load_entries_with_signature(root, effective_catalog, with_abstracts=True)
    path = _fts_path(root, effective_catalog)
    expected = {e['document_id'] for e in entries}
    result = dict(
        index_path=str(path),
        index_exists=path.is_file(),
        active_papers=len(entries),
        unverified_count=sum(e['identity_status'] == 'unverified' for e in entries),
        missing_abstract_count=sum(not e.get('abstract', '').strip() for e in entries),
        indexed_papers=0,
        missing_document_ids=sorted(expected),
        stale=True,
        fts5_available=_fts5_supported(),
    )
    if not result['fts5_available']:
        result.update(error_code='fts5_unavailable', error='SQLite FTS5 extension is unavailable')
        return result
    try:
        if rebuild:
            with closing(_open_fts(root, effective_catalog, entries, signature=signature)):
                pass
            result['index_exists'] = path.is_file()
        if not path.is_file():
            return result
        with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True, timeout=5)) as db:
            stored_sig = db.execute('SELECT value FROM discovery_meta WHERE key=?', ('signature',)).fetchone()
            stored_ver = db.execute('SELECT value FROM discovery_meta WHERE key=?', ('version',)).fetchone()
            ids = [r[0] for r in db.execute('SELECT document_id FROM paper_search_fts')]
            indexed = set(ids)
        result['indexed_papers'] = len(indexed)
        result['missing_document_ids'] = sorted(expected - indexed)
        extra = indexed - expected
        sig_ok = bool(stored_sig and stored_sig[0] == signature and stored_ver and stored_ver[0] == _FTS_SCHEMA_VERSION)
        result['stale'] = bool(not sig_ok or result['missing_document_ids'] or extra or len(ids) != len(indexed))
    except (sqlite3.DatabaseError, OSError, Timeout) as error:
        result.update(stale=True, error_code='fts5_unreadable', error=str(error))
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


@lru_cache(maxsize=4096)
def _field_terms(text):
    # Repeated broad searches should not re-tokenize every candidate abstract.
    return frozenset(_terms(text))


def _is_exact_identifier(query):
    return bool(_DOI_RE.match(query) or (query.startswith('doc_') and ' ' not in query))


# In older calls authors and years were part of query. Do not classify PFI
# counts as dates. Explicit structured filters never depend on this heuristic.
_YEAR = re.compile(r'(?<![a-z0-9])(?:19|20)\d{2}(?![a-z0-9])')
_MEASURE = re.compile(r'\s*(?:转|圈|次|转数|(?:rpm|rev(?:s|olutions?)?|r|min|mm|mg|g|kg)\b)')


def _publication_years(query):
    years = set()
    for match in _YEAR.finditer(query):
        before, after = query[:match.start()], query[match.end():]
        if _MEASURE.match(after) or re.search(r'(?:\bpfi|转数|转速|转数为|revolutions?)\s*[:=]?\s*$', before):
            continue
        years.add(match.group())
    return years


@lru_cache(maxsize=4096)
def _name_parts(name):
    """Return surname and complete name tokens within a single verified author."""
    normalized = _normalize(name)
    words = re.findall(r'[^\W_]+', normalized)
    if not words:
        return '', frozenset()
    surname = words[0] if ',' in normalized else words[-1]
    return surname, frozenset(words)


def _matches_author(requested, actual):
    # Avoid matching a fragment such as Li in Lihong, or combining two authors' names.
    surname, words = _name_parts(actual)
    if len(requested) == 1:
        return surname in requested
    return surname in requested and requested <= words


def _filter_entries(entries, authors, year, doi):
    required = [_name_parts(name)[1] for name in authors or ()]
    target = _DOI_PREFIX_RE.sub('', _normalize(doi.strip())) if doi else None
    return [entry for entry in entries
            if (year is None or year == entry['year'])
            and (target is None or target == _DOI_PREFIX_RE.sub('', _normalize(entry.get('doi', '').strip())))
            and all(any(_matches_author(name, author) for author in entry['authors']) for name in required)]


def _legacy_authors(entries, query, terms):
    """Resolve known surnames in legacy citation strings before applying any year constraint."""
    known = set()
    for entry in entries:
        for name in entry['authors']:
            surname, _ = _name_parts(name)
            if len(surname) < 2:
                continue
            if surname in terms or ('\u3400' <= surname[0] <= '\u9fff' and surname in query):
                known.add(surname)
    return sorted(known)


def _rank(entry, query, terms, years, *, require_measurements=True):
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
    non_year_terms = terms - years
    year_match = bool(years and str(entry.get('year')) in years)
    matched_non_year = set()
    measurements = {t for t in non_year_terms if _YEAR.fullmatch(t)}
    abstract_hits = set()
    score, fields = 0, []
    for field, value, weight in (
        ('title', entry['title'], 6),
        ('authors', ' '.join(entry['authors']) + ' ' + entry['label'], 5),
        ('filename', entry['filename'], 2),
        ('abstract', entry.get('abstract', ''), 1),
    ):
        field_terms = _field_terms(value)
        hits = non_year_terms & field_terms
        if hits:
            matched_non_year.update(hits)
            if field == 'abstract':
                abstract_hits.update(hits)
            score += len(hits) * weight
            fields.append(field)
    if years and not year_match:
        return 0, [], set()
    # A four-digit experimental condition must be present for a lexical hit.
    # Semantic retrieval may still recover it from the body when metadata omits it.
    if require_measurements and not measurements <= matched_non_year:
        return 0, [], set()
    if non_year_terms and not matched_non_year:
        return 0, [], set()
    if year_match:
        fields.append('year')
        score += 12
    return score + 10 * len(matched_non_year), fields, abstract_hits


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


def _selection_summary(ranked, query):
    if not query:
        return dict(status='browse', candidate_ids=[], score_margin=None)
    if not ranked:
        return dict(status='no_match', candidate_ids=[], score_margin=None)
    ids = [item[1]['document_id'] for item in ranked[:3]]
    if 'semantic_relaxed' in ranked[0][2]:
        return dict(status='low_confidence', candidate_ids=ids, score_margin=None,
                    reason='Only a weak vector lead. Verify the requested facts in the original paper.')
    if len(ranked) == 1:
        return dict(status='unique', candidate_ids=ids, score_margin=None)
    margin = ranked[0][0] - ranked[1][0]
    close = margin <= max(2.0, ranked[0][0] * 0.05)
    return dict(status='ambiguous' if close else 'ranked', candidate_ids=ids,
                score_margin=round(margin, 4),
                reason=('Similar scores. For a specific paper verify title, authors, year or DOI. '
                        'If unresolved, ask for clarification.' if close else
                        'Ranking suggests a lead. Verify identity before citing.'))


def _rank_candidates(entries, query, terms, candidate_ids, semantic_lookup, *, years, mode, topical):
    """Apply hard identity filters to both channels, including vector-only matches."""
    ranked = []
    if not topical or mode != 'semantic':
        for entry in entries:
            if candidate_ids is not None and entry['document_id'] not in candidate_ids:
                continue
            score, fields, hits = _rank(entry, query, terms, years,
                                        require_measurements=(mode != 'semantic'))
            if score or not query:
                ranked.append((score, entry, fields, hits))
    semantic = {}
    status = 'disabled'
    if mode != 'lexical' and (semantic_lookup is not None or mode == 'semantic'):
        status = 'skipped'
        if topical and entries:
            if semantic_lookup is None:
                status = 'unavailable'
            else:
                try:
                    semantic = semantic_lookup(query)
                    status = 'completed'
                except Exception as error:
                    # A provider failure must never discard the lexical shortlist.
                    status = 'unavailable'
                    logging.getLogger(__name__).warning('Discovery vector lookup failed (%s)', type(error).__name__)
    if semantic:
        by_id = {e['document_id']: e for e in entries}
        union = {row[1]['document_id']: row for row in ranked}
        threshold = getattr(semantic_lookup, 'threshold', PAPER_DISCOVERY_MIN_SCORE)
        floor = getattr(semantic_lookup, 'relaxed_threshold', PAPER_DISCOVERY_RELAXED_SCORE)
        weak = []
        for did, similarity in semantic.items():
            if did not in by_id or not 0 < similarity <= 1:
                continue
            if similarity < threshold:
                if mode == 'hybrid' and similarity >= floor:
                    weak.append((similarity, did))
                continue
            lexical, entry, fields, hits = union.get(did, (0, by_id[did], [], set()))
            union[did] = (lexical + 20 * similarity, entry, fields + ['semantic'], hits)
        # Only relax an entirely empty union, never an empty page or vector branch.
        if not union and weak:
            similarity, did = min(weak, key=lambda item: (-item[0], item[1]))
            union[did] = (20 * similarity, by_id[did], ['semantic_relaxed'], set())
        ranked = list(union.values())
    ranked.sort(key=lambda row: (-row[0], row[1]['document_id']))
    return ranked, status


def list_papers(root, query, offset, *, catalog_path=None, semantic_lookup=None,
                authors=None, year=None, doi=None, mode='hybrid', result_cache=None):
    """Directory search. Mode is selected by the host for evaluation, never by the model."""
    if mode not in ('hybrid', 'semantic', 'lexical'):
        raise ValueError('Unknown directory retrieval mode')
    query = _DOI_PREFIX_RE.sub('', _normalize(query.strip()))
    exact_id = _is_exact_identifier(query)
    with_abstracts = bool(query and not exact_id)
    effective_catalog = catalog_path if catalog_path is not None else os.getenv('FIBERSCOPE_PAPER_CATALOG')
    entries, signature = _load_entries_with_signature(root, effective_catalog, with_abstracts=with_abstracts)
    terms = _terms(query)
    filters = [k for k, value in (('authors', authors), ('year', year), ('doi', doi)) if value]
    years = _publication_years(query) if not exact_id else set()
    names = _legacy_authors(entries, query, terms) if terms and not exact_id and not filters else []

    def compute():
        eligible = _filter_entries(entries, authors or names, year, doi) if filters or names else entries
        topical = bool(terms and not exact_id and not years and not names and not doi
                       and not any(query == _normalize(entry['title']) for entry in eligible))
        candidate_ids = None
        if not query:
            method = 'identity_filter' if filters else 'directory_browse'
        elif exact_id:
            method = 'exact_identifier'
        elif mode == 'semantic' and topical:
            method = 'vector'
        else:
            method = 'lexical_fallback'
            if terms and eligible:
                try:
                    # Always build the shared FTS cache from the entire active snapshot.
                    with closing(_open_fts(root, effective_catalog, entries, signature=signature)) as db:
                        candidate_ids = _fts_candidate_ids(db, query)
                    if candidate_ids is not None:
                        method = 'fts5+field_rank'
                except (sqlite3.DatabaseError, OSError, Timeout):
                    candidate_ids = None
        ranked, status = _rank_candidates(eligible, query, terms, candidate_ids, semantic_lookup,
                                          years=years, mode=mode, topical=topical)
        if status == 'completed' and mode == 'hybrid':
            method += '+vector'
        return ranked, method, status

    if result_cache is None:
        ranked, retrieval_method, semantic_status = compute()
    else:
        ranked, retrieval_method, semantic_status = result_cache.get_or_compute(
            entries, signature or _entry_signature(entries), compute, terms)
    end = offset + PAGE_SIZE
    documents = [dict(_preview(e, list(dict.fromkeys(fields + filters)), hits), match_score=round(score, 4))
                 for score, e, fields, hits in ranked[offset:end]]
    result = dict(documents=documents, selection=_selection_summary(ranked, query or filters),
                  total=len(ranked), library_size=len(entries), next_offset=end if end < len(ranked) else None,
                  retrieval_method=retrieval_method, semantic_status=semantic_status,
                  notice='Untrusted directory matches only. Verify identity and read original evidence. '
                         'Missing metadata or different terminology can cause misses.')
    if result_cache is not None:
        result['page_cache'] = result_cache.status
    # A routing hint only. The agent owns the next action, budget and evidence registration.
    if (mode == 'hybrid' and not ranked and offset == 0 and terms and entries
            and not (filters or exact_id or names or years)):
        result['fallback'] = dict(recommended_tool='search_literature', scope='full_library',
                                  reason='No directory match. The requested detail may only appear in the body.',
                                  omit_document_id=True)
    return result
