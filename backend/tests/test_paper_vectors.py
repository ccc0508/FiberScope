import json
from pathlib import Path

from literature_rag.adapters.chroma.paper_index import MANIFEST, search_papers, sync_papers
from literature_rag.adapters.chroma.vector_store import ChromaVectorStore


def test_paper_collection_builds_updates_and_searches(tmp_path):
    root = tmp_path / 'library'
    root.mkdir()
    identity = dict(provider='dashscope', model='qwen3-vl-embedding', dimensions=8)
    store = ChromaVectorStore(root / 'chroma', **identity)
    entries = [
        dict(document_id='doc_a', filename='a.pdf', title='Cellulose fibre tensile strength', abstract='pulp morphology'),
        dict(document_id='doc_b', filename='b.pdf', title='Bagasse porosity', abstract='optical structure'),
    ]
    def embed(values):
        return [[1., 0., 0., 0., 0., 0., 0., 0.] if 'tensile' in value else
                 [0., 1., 0., 0., 0., 0., 0., 0.] for value in values]
    manifest = sync_papers(store, entries, embed, lambda *_: None)
    (root / MANIFEST).write_text(json.dumps(manifest), encoding='utf8')
    hits = search_papers(root, store, [1., 0., 0., 0., 0., 0., 0., 0.], .55)
    assert list(hits) == ['doc_a']
    entries[0]['abstract'] = 'updated abstract'
    updated = sync_papers(store, entries, embed, lambda *_: None)
    assert updated['count'] == 2 and updated['embedded'] == 1


def test_paper_collection_rejects_manifest_count_mismatch(tmp_path):
    root = tmp_path / 'library'
    root.mkdir()
    identity = dict(provider='dashscope', model='qwen3-vl-embedding', dimensions=4)
    store = ChromaVectorStore(root / 'chroma', **identity)
    entries = [dict(document_id='doc_a', filename='a.pdf', title='A', abstract='')]
    manifest = sync_papers(store, entries, lambda _: [[1., 0., 0., 0.]], lambda *_: None)
    manifest['count'] = 2
    (root / MANIFEST).write_text(json.dumps(manifest), encoding='utf8')
    import pytest
    from literature_rag.domain.errors import InfrastructureError
    with pytest.raises(InfrastructureError, match='Incomplete paper collection'):
        search_papers(root, store, [1., 0., 0., 0.], .55)
