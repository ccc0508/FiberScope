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
        def __init__(self, *args, **kwargs): pass

    class Tools:
        def __init__(self, retriever, root, store, **kwargs):
            seen.update(visual=retriever.visual_catalog, tables=retriever.table_relations)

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
                        staticmethod(lambda root: loads.append('assets') or NS(assets=['handles'])))

    def run(tool):
        loads.clear(); seen.clear()
        literature_worker.main(dict(data_dir=str(tmp_path), run_id='run-1', tool_call={'tool': tool}))
        return loads, seen
    return run


@pytest.mark.parametrize('tool', ['list_sections', 'read_section', 'find_documents', 'find_table'])
def test_directory_tools_skip_visual_and_table_sidecars(worker, tool, capsys):
    loads, seen = worker(tool)
    assert loads == []
    assert seen == {'visual': None, 'tables': None}
    assert json.loads(capsys.readouterr().out)['tool'] == tool


def test_read_table_uses_asset_handles_without_full_visual_catalog(worker, capsys):
    loads, seen = worker('read_table')
    assert loads == ['assets']
    assert seen['visual'].assets == ['handles'] and seen['tables'] is None


@pytest.mark.parametrize('tool', ['search_literature', 'view_image', 'find_figure'])
def test_retrieval_and_image_tools_keep_full_sidecars(worker, tool, capsys):
    loads, seen = worker(tool)
    assert loads == ['tables', 'visual']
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
