"""Directory pagination should not consume a fresh query embedding on later worker calls."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from time import sleep
from types import SimpleNamespace

import pytest

from literature_rag.application import directory_page_cache as cache, paper_catalog


def _cache(tmp_path, *, run='run', root=None, threshold=.60, relaxed=.44, **request):
    return cache.DirectoryPageCache(
        tmp_path / 'traces.sqlite3', run, root or tmp_path,
        SimpleNamespace(paper_discovery_min_score=threshold, paper_discovery_relaxed_score=relaxed),
        dict(query='privatewords', **request))


def _read(item, compute, signature='signature'):
    return item.get_or_compute([dict(document_id='doc1')], signature, compute, {'privatewords'})


def _result():
    return [(3, dict(document_id='doc1'), ['abstract'], {'privatewords'})], 'fts5+field_rank+vector', 'completed'


def test_scope_isolation_and_expiration(tmp_path, monkeypatch):
    clock = [100]
    monkeypatch.setattr(cache, 'time', lambda: clock[0])
    monkeypatch.setattr(cache, 'MAX_ROWS', 3)
    def check(status, *, signature='signature', **kwargs):
        item = _cache(tmp_path, **kwargs)
        assert _read(item, _result, signature) == _result()
        assert item.status == status

    check('miss')
    check('hit', offset=5, reason='second page')
    check('miss', run='other')
    check('miss', authors=['Li'])
    check('miss', year=2022)
    check('miss', doi='10.1000/xyz')
    check('miss', root=tmp_path/'snapshot2')
    check('miss', threshold=.7)
    check('miss', relaxed=.43)
    check('miss', signature='updated catalog')
    check('miss')  # initial row was evicted
    check('hit')
    (tmp_path/'paper-vectors.json').touch()
    check('miss')
    check('hit')
    path = tmp_path/'directory-pages/pages.sqlite3'
    with paper_catalog.connect(path) as db:
        assert db.execute('select count(*) from rankings').fetchone()[0] == 3
    assert b'privatewords' not in path.read_bytes()
    clock[0] += cache.TTL_SECONDS
    check('miss')
    with paper_catalog.connect(path) as db:
        assert db.execute('select count(*) from rankings').fetchone()[0] == 1


def test_degraded_unavailable_and_oversize_results_bypass_cache(tmp_path, monkeypatch):
    item = _cache(tmp_path)
    _read(item, lambda: ([], 'fts5+field_rank', 'unavailable'))
    _read(item, lambda: ([], 'lexical_fallback', 'disabled'))
    assert item.status == 'bypass'
    monkeypatch.setattr(cache, 'MAX_BYTES', 1)
    assert _read(item, _result) == _result()
    assert item.status == 'bypass'
    monkeypatch.setattr(cache, 'MAX_BYTES', 1024)
    assert _read(item, _result) == _result()
    assert item.status == 'miss'


def test_unreadable_cache_does_not_block_queries_or_duplicate_failed_calls(tmp_path):
    folder = tmp_path/'directory-pages'
    folder.mkdir()
    (folder/'pages.sqlite3').write_bytes(b'broken')
    assert _read(_cache(tmp_path), _result) == _result()
    calls = []
    def fail():
        calls.append(True)
        raise sqlite3.DatabaseError('source database')
    with pytest.raises(sqlite3.DatabaseError, match='source database'):
        _read(_cache(tmp_path), fail)
    assert len(calls) == 1


def test_concurrent_pages_share_one_computation(tmp_path):
    calls = []
    def compute():
        calls.append(True)
        sleep(.08)
        return _result()
    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(lambda i: _read(_cache(tmp_path, offset=i*5), compute), range(4)))
    assert len(calls) == 1
    assert results == [_result()] * 4


_WORKER = """
import json, sys
from pathlib import Path
from types import SimpleNamespace as NS
from literature_rag.application.tools import ToolTraceStore
from literature_worker import _execute

folder = Path(sys.argv[1])
store = ToolTraceStore(folder/'traces.sqlite3')
def embed(*args, **kwargs):
    with (folder/'embeddings.txt').open('a') as out:
        out.write('1')
    return [1.0]
runtime = NS(
    root=folder, tools_store=lambda:store,
    settings=NS(paper_discovery_semantic=True, paper_discovery_min_score=.55),
    metadata=NS(get_chunks=lambda ids: []),
    search_clients=lambda:(NS(embed_query=embed), NS(search=lambda *_: [])))
body = dict(run_id='r', tool_call=dict(tool='list_papers',query='specialterm',offset=int(sys.argv[2]),
                                        reason='page ' + sys.argv[2]))
print(json.dumps(_execute(body, runtime)['result']))
"""


def test_real_worker_boundary_uses_fresh_metadata_and_no_second_embedding(tmp_path):
    catalog = tmp_path / 'catalog.sqlite3'
    (tmp_path / 'chroma').mkdir()
    (tmp_path / 'chroma/chroma.sqlite3').touch()
    with paper_catalog.connect(tmp_path/'metadata.sqlite3') as db:
        db.executescript("""
            CREATE TABLE documents(id TEXT PRIMARY KEY, filename TEXT, file_hash TEXT);
            CREATE TABLE chunks(document_id TEXT);
        """)
        for i in range(8):
            db.execute('INSERT INTO documents VALUES (?,?,?)', (f'doc_{i}', f'{i}.pdf', f'hash{i}'))
            db.execute('INSERT INTO chunks VALUES (?)', (f'doc_{i}',))
    paper_catalog.initialize(catalog, tmp_path)
    with paper_catalog.connect(catalog) as db:
        for i in range(8):
            db.execute('INSERT INTO identities VALUES (?,?,?,?,?,?,?,?,?,CURRENT_TIMESTAMP)',
                       (f'doc_{i}', f'hash{i}', f'Paper {i}', '["Li"]', 2024, '', '{}', '',
                        'start ' * 100 + 'specialterm in abstract'))
    env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1]),
               FIBERSCOPE_PAPER_CATALOG=str(catalog), FIBERSCOPE_DISCOVERY_CACHE_DIR=str(tmp_path))
    def page(offset):
        return json.loads(subprocess.check_output(
            [sys.executable, '-X', 'utf8', '-c', _WORKER, str(tmp_path), str(offset)], env=env, timeout=30))

    first = page(0)
    second = page(first['next_offset'])
    assert first['page_cache'] == 'miss' and second['page_cache'] == 'hit'
    assert len(first['documents']) == 5 and len(second['documents']) == 3
    assert 'specialterm' in second['documents'][0]['abstract_excerpt']
    assert second['citation_records'] == []
    assert (tmp_path/'embeddings.txt').read_text() == '1'
    with paper_catalog.connect(catalog) as db:
        db.execute("UPDATE identities SET title='Updated title' WHERE document_id='doc_5'")
    updated = page(5)
    assert updated['page_cache'] == 'miss' and updated['documents'][0]['title'] == 'Updated title'
    assert (tmp_path/'embeddings.txt').read_text() == '11'
