import json
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import SecretStr

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'scripts'))
import migrate_paper_vectors
from literature_rag.adapters.chroma.vector_store import ChromaVectorStore
from literature_rag.application.paper_catalog import connect, initialize


def snapshot(tmp_path):
    root = tmp_path / 'source'
    (root / 'chroma').mkdir(parents=True)
    (root / 'papers').mkdir()
    (root / 'metadata.sqlite3').touch()
    with sqlite3.connect(root / 'metadata.sqlite3') as db:
        db.executescript('CREATE TABLE documents(id TEXT PRIMARY KEY, filename TEXT, file_hash TEXT);'
                         'CREATE TABLE chunks(document_id TEXT);')
        db.execute('INSERT INTO documents VALUES (?,?,?)', ('doc_a', 'a.pdf', 'hash-a'))
        db.execute('INSERT INTO chunks VALUES (?)', ('doc_a',))
    identity = dict(provider='dashscope', model='qwen3-vl-embedding', dimensions=8)
    ChromaVectorStore(root / 'chroma', **identity)
    catalog = tmp_path / 'catalog.sqlite3'
    initialize(catalog, root)
    with connect(catalog) as db:
        db.execute('INSERT INTO identities(document_id,pdf_sha256,title,authors,year,label,provenance,doi,abstract)'
                   ' VALUES (?,?,?,?,?,?,?,?,?)',
                   ('doc_a', 'hash-a', 'A paper', json.dumps(['A Author']), 2024, 'A（2024）', '{}', '', 'A study'))
    return root, catalog


class FakeEmbedder:
    def __init__(self, *args, **kwargs):
        self.last_usage = {'input_tokens': 2, 'total_tokens': 2}
        self.client = SimpleNamespace(close=lambda: None)
    def embed_documents(self, values):
        return [[1.0] + [0.0] * 7 for _ in values]


def test_migration_writes_new_snapshot_without_touching_source(tmp_path, monkeypatch):
    source, catalog = snapshot(tmp_path)
    settings = SimpleNamespace(embedding_provider='dashscope', embedding_model='qwen3-vl-embedding',
                               embedding_dimensions=8, embedding_api_key=SecretStr('secret'),
                               embedding_base_url='https://dashscope.aliyuncs.com/api/v1')
    monkeypatch.setattr(migrate_paper_vectors, 'DashScopeEmbedder', FakeEmbedder)
    before = (source / 'metadata.sqlite3').read_bytes()
    result = migrate_paper_vectors.migrate(source, tmp_path / 'output', catalog=catalog, settings=settings)
    assert result['status'] == 'ready' and result['papers'] == result['embedded'] == 1
    assert (tmp_path / 'output' / 'paper-vectors.json').is_file()
    assert (source / 'metadata.sqlite3').read_bytes() == before


def test_migration_rejects_nested_destination(tmp_path):
    source, catalog = snapshot(tmp_path)
    with pytest.raises(ValueError, match='outside source'):
        migrate_paper_vectors.migrate(source, source / 'nested', catalog=catalog)
