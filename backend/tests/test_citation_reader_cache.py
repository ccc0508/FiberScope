"""structure.json parse cache used by citation location requests."""
from hashlib import sha256
import json
import os
import sqlite3

import pytest

from app import citation_reader
from app.citation_reader import citation_regions, clear_structure_cache


@pytest.fixture(autouse=True)
def fresh_cache():
    clear_structure_cache()
    yield
    clear_structure_cache()


def library(tmp_path, page=3, name='lib'):
    root = tmp_path / name
    root.mkdir(exist_ok=True)
    text = 'Measured value'
    span = dict(source_id='a', page=page, bbox=[10, 20, 30, 40], text=text)
    entry = dict(text_sha256=sha256(text.encode()).hexdigest(), source_spans=[span])
    (root / 'structure.json').write_text(json.dumps({'mapping': {'c': entry}}), encoding='utf-8')
    conn = sqlite3.connect(':memory:')
    conn.row_factory = sqlite3.Row
    conn.execute('CREATE TABLE chunks (id TEXT, document_id TEXT, text TEXT)')
    conn.execute('INSERT INTO chunks VALUES (?,?,?)', ('c', 'doc1', text))
    return root, conn


def regions(conn, root):
    citation = dict(document_id='doc1', source_chunks=[dict(chunk_id='c', text='Measured value')])
    return [r['page'] for r in citation_regions(conn, root, {}, citation, 1, 9)]


def test_unchanged_structure_is_parsed_once(tmp_path, monkeypatch):
    root, conn = library(tmp_path)
    loads = []
    real = citation_reader.json.loads
    monkeypatch.setattr(citation_reader.json, 'loads', lambda s: loads.append(1) or real(s))
    assert regions(conn, root) == [3]
    assert regions(conn, root) == [3]
    assert len(loads) == 1


def test_rewritten_structure_invalidates_cache(tmp_path):
    root, conn = library(tmp_path, page=3)
    assert regions(conn, root) == [3]
    path = root / 'structure.json'
    before = path.stat()
    library(tmp_path, page=5)
    # Force a distinct mtime even on coarse-resolution filesystems.
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns + 1_000_000))
    assert regions(conn, root) == [5]
    # Only the current parse of this library is retained.
    assert [k for k in citation_reader._structure_cache if k[0] == str(root)] == [
        (str(root), path.stat().st_mtime_ns, path.stat().st_size)]


def test_cache_is_bounded(tmp_path, monkeypatch):
    monkeypatch.setattr(citation_reader, '_STRUCTURE_CACHE_SIZE', 2)
    roots = []
    for i in range(3):
        root, conn = library(tmp_path, name=f'lib{i}')
        roots.append(str(root))
        assert regions(conn, root) == [3]
    assert [k[0] for k in citation_reader._structure_cache] == roots[1:]


def test_missing_or_invalid_structure_is_not_cached(tmp_path):
    root, conn = library(tmp_path)
    (root / 'structure.json').write_text('{not json', encoding='utf-8')
    assert regions(conn, root) == []
    assert not citation_reader._structure_cache
    (root / 'structure.json').unlink()
    assert regions(conn, root) == []
