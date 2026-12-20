"""Resolve saved citations to normalized PDF page regions."""

from collections import OrderedDict
from contextlib import closing
from hashlib import sha256
import json
import sqlite3
import threading

_STRUCTURE_CACHE_SIZE = 4
_structure_cache: OrderedDict = OrderedDict()
_structure_lock = threading.Lock()


def _structure_mapping(library):
    """Return structure.json's mapping, reusing the parse while the file is unchanged."""
    path = library / 'structure.json'
    st = path.stat()
    root = str(library)
    key = (root, st.st_mtime_ns, st.st_size)
    with _structure_lock:
        if key in _structure_cache:
            _structure_cache.move_to_end(key)
            return _structure_cache[key]
    mapping = json.loads(path.read_text(encoding='utf-8'))['mapping']
    with _structure_lock:
        # A rewritten file supersedes older parses of the same library.
        for stale in [k for k in _structure_cache if k[0] == root and k != key]:
            del _structure_cache[stale]
        _structure_cache[key] = mapping
        _structure_cache.move_to_end(key)
        while len(_structure_cache) > _STRUCTURE_CACHE_SIZE:
            _structure_cache.popitem(last=False)
    return mapping


def clear_structure_cache():
    with _structure_lock:
        _structure_cache.clear()


def _region(page, bbox, first, last):
    if type(page) is not int or not first <= page <= last:
        return None
    if not isinstance(bbox, (list, tuple)) or len(bbox) != 4:
        return None
    if any(type(value) not in (int, float) or not 0 <= value <= 1000 for value in bbox):
        return None
    x0, y0, x1, y1 = bbox
    return (page, x0, y0, x1, y1) if x0 < x1 and y0 < y1 else None


def _matching_regions(entry, text, part):
    excerpt = part['text']
    spans = entry.get('source_spans', [])
    verified = {
        item['source_id']: item['verified_regions']
        for item in entry.get('quality_provenance', [])
        if item.get('verified_regions')
    }
    if 'start_char' in part or 'end_char' in part:
        start, end = part.get('start_char'), part.get('end_char')
        if (type(start) is not int or type(end) is not int or
                not 0 <= start < end <= len(text) or text[start:end] != excerpt):
            return
    else:
        # Older citations have no offsets. Repeated text is ambiguous.
        start = text.find(excerpt)
        if start < 0 or text.find(excerpt, start + 1) >= 0:
            return
        end = start + len(excerpt)
    if excerpt == text:
        for span in spans:
            yield from verified.get(span.get('source_id'), [span])
        return

    # MinerU chunks have an optional section prefix followed by the joined spans.
    if not all(isinstance(span.get('text'), str) for span in spans):
        return
    body = '\n\n'.join(span['text'] for span in spans)
    if not text.endswith(body):
        return
    cursor = len(text) - len(body)
    for span in spans:
        stop = cursor + len(span['text'])
        if max(start, cursor) < min(end, stop):
            regions = verified.get(span.get('source_id'), [span])
            # A corrected span may cover multiple boxes without per-box text.
            if len(regions) == 1 or (start <= cursor and stop <= end):
                yield from regions
        cursor = stop + 2


def _text_regions(connection, library, citation):
    try:
        mapping = _structure_mapping(library)
    except (OSError, ValueError, KeyError, TypeError):
        return
    if not isinstance(mapping, dict):
        return
    parts = citation.get('source_chunks') or [{
        'chunk_id': citation.get('chunk_id'),
        'text': citation.get('excerpt'),
    }]
    for part in parts:
        entry = mapping.get(part.get('chunk_id'))
        excerpt = part.get('text')
        if not entry or not excerpt:
            continue
        row = connection.execute(
            'SELECT text FROM chunks WHERE id=? AND document_id=?',
            (part['chunk_id'], citation['document_id']),
        ).fetchone()
        if row is None:
            continue
        if entry.get('text_sha256') != sha256(row['text'].encode()).hexdigest():
            continue
        yield from _matching_regions(entry, row['text'], part)


def citation_regions(connection, library, document, citation, first, last):
    document_hash = citation.get('document_hash')
    if document_hash and document_hash != document['file_hash']:
        return []
    if citation.get('kind') == 'source_image':
        sources = (
            asset for asset in citation.get('visual_assets', [])
            if asset.get('document_id') == citation['document_id']
        )
    else:
        sources = _text_regions(connection, library, citation)
    boxes = {
        box for source in sources
        if (box := _region(source.get('page'), source.get('bbox'), first, last)) is not None
    }
    return [
        {'page': page, 'bbox': [x0, y0, x1, y1]}
        for page, x0, y0, x1, y1 in sorted(boxes, key=lambda box: (box[0], box[2], box[1], box[4], box[3]))
    ]


def resolve_location(connection, library, citation):
    document_id = citation['document_id']
    document = connection.execute(
        "SELECT * FROM documents WHERE id=? AND status='completed'", (document_id,),
    ).fetchone()
    if not document or not document['page_count']:
        return None
    total = document['page_count']
    first = min(total, max(1, citation.get('page_start') or 1))
    last = min(total, max(first, citation.get('page_end') or first))
    regions = citation_regions(connection, library, document, citation, first, last)
    return dict(document_id=document_id, filename=document['filename'], page_start=first,
                page_end=last, regions=regions)


def capture_locations(library, citations):
    """Freeze only the verified page/box response. Never guess boxes for page-only citations."""
    papers = [c for c in citations if c.get('document_id')]
    if not papers:
        return {}
    if any(c.get('kind') != 'source_image' for c in papers):
        # The interactive reader tolerates unreadable structure files. A permanent
        # archive must instead fail closed and keep the original snapshot.
        if not isinstance(_structure_mapping(library), dict):
            raise ValueError('Missing paper structure')
    path = library / 'metadata.sqlite3'
    with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        locations = {c['ref']: resolve_location(conn, library, c) for c in papers}
    if len(locations) != len(papers) or not all(locations.values()):
        raise ValueError('Unresolved paper citation')
    return locations
