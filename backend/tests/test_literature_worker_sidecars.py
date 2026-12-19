"""literature_worker loads heavy sidecars only for tools that use them."""
from types import SimpleNamespace as NS
import json

import pytest

import literature_worker
from literature_rag.config import Settings


class FakeMetadata:
    def __init__(self, path):
        self.path = path

    def list_documents(self):
        return []


@pytest.fixture
def worker(tmp_path, monkeypatch):
    (tmp_path / 'chroma').mkdir()
    (tmp_path / 'chroma/chroma.sqlite3').touch()
    base = Settings(_env_file=None, embedding_model='fake', embedding_dimensions=3, embedding_api_key='test-only',
                    llm_provider='openai', llm_model='fake-generator', llm_api_key='test-only',
                    context_expansion_enabled=True)
    # Bypass validation on purpose: we only observe which loaders the worker calls.
    settings = base.model_copy(update=dict(table_retrieval_enabled=True, visual_retrieval_enabled=True))
    loads, seen = [], {}

    class Embedder:
        def __init__(self, *args): pass

    class Generator:
        model_name = 'fake-generator'
        def __init__(self, *args, **kwargs): pytest.fail('a tool must not initialize the generator')

    class Tools:
        def __init__(self, retriever, root, store, **kwargs):
            seen.update(visual=retriever.visual_catalog, tables=retriever.table_relations,
                        vectors=retriever.vectors, embedder=retriever.embedder)

        def call(self, request, **kwargs):
            return {'status': 'completed', 'tool': request['tool']}

    from literature_rag.application import table_evidence, visual_evidence
    monkeypatch.setattr('literature_rag.config.Settings', lambda **kwargs: settings)
    monkeypatch.setattr('literature_rag.diagnostics.configuration_snapshot', lambda *a, **k: {})
    monkeypatch.setattr('literature_rag.adapters.sqlite.metadata_store.SqliteMetadataStore', FakeMetadata)
    monkeypatch.setattr('literature_rag.adapters.providers.openai.OpenAIEmbedder', Embedder)
    monkeypatch.setattr('literature_rag.adapters.providers.openai.OpenAIGenerator', Generator)
    monkeypatch.setattr('literature_rag.adapters.chroma.vector_store.ChromaVectorStore', lambda *a: NS(search=lambda *_: []))
    monkeypatch.setattr('literature_rag.application.tools.LiteratureTools', Tools)
    monkeypatch.setattr('literature_rag.application.tools.ToolTraceStore', lambda path: None)
    monkeypatch.setattr(table_evidence.TableRelations, 'load',
                        staticmethod(lambda *a, **k: loads.append('tables') or NS(validate_body_catalog=lambda c: None)))
    monkeypatch.setattr(table_evidence, 'TableVectorSearch', lambda vectors, relations: vectors)
    monkeypatch.setattr(visual_evidence.VisualCatalog, 'load',
                        staticmethod(lambda *a, **k: loads.append('visual') or NS(assets=['full'])))
    monkeypatch.setattr(visual_evidence, 'VisualVectorSearch', lambda vectors, catalog: vectors)
    monkeypatch.setattr(visual_evidence.VisualAssetDirectory, 'load',
                        staticmethod(lambda root, metadata=None: loads.append('checked' if metadata else 'assets') or NS(assets=['handles'])))

    def run(tool):
        loads.clear(); seen.clear()
        literature_worker.main(dict(data_dir=str(tmp_path), run_id='run-1', tool_call={'tool': tool}))
        return loads, seen
    return run


@pytest.mark.parametrize('tool', ['list_sections', 'read_section', 'find_documents', 'find_table'])
def test_directory_tools_skip_visual_and_table_sidecars(worker, tool, capsys):
    loads, seen = worker(tool)
    assert loads == []
    assert seen == {'visual': None, 'tables': None, 'vectors': None, 'embedder': None}
    assert json.loads(capsys.readouterr().out)['tool'] == tool


def test_read_table_uses_asset_handles_without_full_visual_catalog(worker, capsys):
    loads, seen = worker('read_table')
    assert loads == ['assets']
    assert seen['visual'].assets == ['handles'] and seen['tables'] is None


@pytest.mark.parametrize('tool', ['view_image', 'find_figure'])
def test_image_lookups_check_sources_without_loading_vectors(worker, tool):
    loads, seen = worker(tool)
    assert loads == ['checked']
    assert seen['visual'].assets == ['handles']
    assert seen['tables'] is seen['vectors'] is seen['embedder'] is None


def test_search_keeps_full_sidecars(worker):
    loads, seen = worker('search_literature')
    assert loads == ['tables', 'visual']
    assert seen['vectors'] is not None and seen['embedder'] is not None
    assert seen['visual'].assets == ['full'] and seen['tables'] is not None


def test_sidecar_needs_defaults_to_full_for_answers_and_shared_assembly():
    assert literature_worker.sidecar_needs({'question': 'q'}) == (True, 'full')
    assert literature_worker.sidecar_needs({'assemble_scoped_search': {}, 'tool_call': {'tool': 'list_sections'}}) == (True, 'full')
    assert literature_worker.sidecar_needs({'tool_call': {'tool': 'unknown_future_tool'}}) == (True, 'full')
    assert literature_worker.sidecar_needs({'tool_call': 'not-a-dict'}) == (True, 'full')


@pytest.mark.parametrize('value,expected', [
    (None, 370), (90, 90), (370, 370), (600, 600), (601, 370), (4, 370), (True, 370), ('120', 370), (450.0, 370),
])
def test_request_budget_accepts_up_to_600_seconds(value, expected):
    body = {} if value is None else {'request_timeout_seconds': value}
    assert literature_worker.request_budget(body) == expected


def test_visual_asset_directory_reads_manifest_without_touching_images(tmp_path):
    from hashlib import sha256
    from literature_rag.application.visual_evidence import VERSION, VisualAssetDirectory
    from literature_rag.domain.errors import InfrastructureError
    (tmp_path / 'structure.json').write_text('{"mapping": {}}', encoding='utf-8')
    asset = dict(id='img1', document_id='doc1', parent_chunk_id='c1', label='Table 1', page=2,
                 bbox=[1, 2, 3, 4], image_path='visual-assets/' + 'a' * 64 + '.png', sha256='a' * 64,
                 width=10, height=10, byte_size=100, kind='table')
    manifest = dict(version=VERSION, status='ready', assets=[asset],
                    structure_sha256=sha256((tmp_path / 'structure.json').read_bytes()).hexdigest())
    (tmp_path / 'visual-retrieval.json').write_text(json.dumps(manifest), encoding='utf-8')
    # No visual-assets/ directory and no vectors file exist: handles still load.
    directory = VisualAssetDirectory.load(tmp_path)
    assert [a.id for a in directory.assets] == ['img1'] and directory.assets[0].bbox == (1, 2, 3, 4)
    (tmp_path / 'structure.json').write_text('{"mapping": {"changed": {}}}', encoding='utf-8')
    with pytest.raises(InfrastructureError):
        VisualAssetDirectory.load(tmp_path)
    manifest.update(status='building')
    (tmp_path / 'visual-retrieval.json').write_text(json.dumps(manifest), encoding='utf-8')
    with pytest.raises(InfrastructureError):
        VisualAssetDirectory.load(tmp_path)


def test_direct_table_cli_without_chroma_or_provider_clients(tmp_path):
    """Run in a clean interpreter to catch expensive imports even when clients aren't constructed."""
    import os
    import subprocess
    import sys
    from pathlib import Path
    from tests.test_body_table_context import source_library

    source, chunks = source_library(tmp_path)
    request = dict(tool='read_table', document_id='paper', chunk_id=chunks[2].id, reason='verify table')
    env = {k: v for k, v in os.environ.items() if not k.startswith('RAG_')}
    env.update(RAG_CONTEXT_EXPANSION_ENABLED='true', RAG_CONTEXT_EXPANSION_STRATEGY='body_section')
    script = """
import sys
sys.path.insert(0, sys.argv[1])
import literature_worker
literature_worker.__file__ = sys.argv[2]
literature_worker.run_cli()
unwanted = {'openai', 'chromadb', 'langfuse', 'literature_rag.adapters.providers.rerank',
            'literature_rag.adapters.providers.deepseek', 'literature_rag.adapters.providers.dashscope',
            'literature_rag.adapters.providers.evidence_review'} & sys.modules.keys()
assert not unwanted, unwanted
"""
    p = subprocess.run([sys.executable, '-I', '-X', 'utf8', '-c', script,
                        str(Path(literature_worker.__file__).parent), str(tmp_path / 'backend/literature_worker.py')],
                       input=json.dumps(dict(data_dir=str(source), run_id='test', tool_call=request)),
                       capture_output=True, encoding='utf-8', env=env, timeout=30)
    assert p.returncode == 0, p.stderr
    result = json.loads(p.stdout)['result']
    assert result['table']['text'] == chunks[2].text
    assert result['table']['ref'] == '[1]'


def test_direct_image_lookup_rejects_wrong_parent_and_changed_pixels(tmp_path):
    from hashlib import sha256
    from literature_rag.application.visual_evidence import VERSION, VisualAssetDirectory, verified_image_path
    from literature_rag.domain.errors import InfrastructureError

    (tmp_path / 'structure.json').write_bytes(b'{}')
    pixels = b'\x89PNG\r\n\x1a\noriginal'
    digest = sha256(pixels).hexdigest()
    image = tmp_path / 'visual-assets' / (digest + '.png')
    image.parent.mkdir()
    image.write_bytes(pixels)
    asset = dict(id='image', document_id='doc', parent_chunk_id='c1', label='Fig. 1', page=2,
                 bbox=[1, 2, 3, 4], image_path='visual-assets/' + image.name, sha256=digest,
                 width=10, height=10, byte_size=len(pixels), kind='figure')
    manifest = dict(version=VERSION, status='ready', assets=[asset], structure_sha256=sha256(b'{}').hexdigest(),
                    parent_text_sha256={'c1': sha256(b'caption').hexdigest()})
    (tmp_path / 'visual-retrieval.json').write_text(json.dumps(manifest), encoding='utf-8')
    parent = NS(id='c1', document_id='other', kind='figure_caption', text='caption', page_start=2, page_end=2)
    metadata = NS(get_chunks=lambda ids: [parent])
    with pytest.raises(InfrastructureError, match='invalid source parent'):
        VisualAssetDirectory.load(tmp_path, metadata)
    parent.document_id = 'doc'
    handle = VisualAssetDirectory.load(tmp_path, metadata).assets[0]
    assert verified_image_path(tmp_path, handle) == image.resolve()
    image.write_bytes(pixels[:-1] + b'x')
    with pytest.raises(InfrastructureError):
        verified_image_path(tmp_path, handle)
