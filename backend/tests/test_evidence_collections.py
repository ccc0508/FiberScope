"""Real Chroma, synthetic embeddings. No API calls or project data."""
from hashlib import sha256
import json

import pytest

from literature_rag.adapters.chroma.evidence_index import EvidenceIndex
from literature_rag.adapters.chroma.vector_store import ChromaVectorStore
from literature_rag.application.table_evidence import TableRelations, TableVectorSearch
from literature_rag.application.visual_evidence import VisualCatalog, VisualVectorSearch
from literature_rag.domain.errors import InfrastructureError
from tests.test_table_evidence import chunk, relations, table_text
from tests.test_visual_evidence import fixture as visual_fixture


MODEL = dict(provider="test", model="fake", dimensions=3)


def create(base, kind, entries, vectors):
    declaration = EvidenceIndex.create(base.client, kind, MODEL)
    collection = base.client.get_collection(declaration["collection"], embedding_function=None)
    EvidenceIndex.append(collection, entries, vectors, 3)
    return declaration, collection


def test_real_collections_no_json_and_unchanged_parent_fusion(tmp_path):
    base = ChromaVectorStore(tmp_path / "chroma", **MODEL)
    table = relations(chunk("table", table_text(), "table"))
    images, _, _ = visual_fixture(tmp_path)
    store = table.metadata
    for asset in images.assets:
        key = asset.parent_chunk_id
        store.chunks[key] = chunk(key, f"Figure {asset.page}. Caption", "figure_caption", page=asset.page)
    (tmp_path / "structure.json").write_bytes(b"{}")
    images.manifest["structure_sha256"] = sha256(b"{}").hexdigest()
    for kind, data, key, file in [
        ("table_rows", table, "rows", "table-retrieval.json"),
        ("images", images, "assets", "visual-retrieval.json"),
    ]:
        entries = data.manifest[key]
        declaration, _ = create(base, kind, entries, [data.vectors[e["id"]] for e in entries])
        (tmp_path / file).write_text(json.dumps(dict(data.manifest, vector_store=declaration)))
    assert len(base.client.list_collections()) == 3
    assert not list(tmp_path.glob("*-vectors.json"))
    loaded = TableRelations.load(tmp_path, store, **MODEL)
    crops = VisualCatalog.load(tmp_path, store, **MODEL)
    assert not loaded.vectors and not crops.vectors
    loaded.index.verify_vectors()
    crops.index.verify_vectors()
    migrated = VisualVectorSearch(TableVectorSearch(base, loaded), crops)
    original = VisualVectorSearch(TableVectorSearch(base, table), images)
    for docs in (None, ["doc"], [], ["other"]):
        assert migrated.search([1., 0., 0.], 50, document_ids=docs) == original.search(
            [1., 0., 0.], 50, document_ids=docs)
    assert migrated.last_diagnostics["row_backend"] == "chroma"
    assert migrated.last_visual_diagnostics["image_backend"] == "chroma"
    base.client.delete_collection(loaded.index.collection.name)
    with pytest.raises(InfrastructureError):
        TableRelations.load(tmp_path, store, **MODEL)
    assert len(base.client.list_collections()) == 2


def test_expand_duplicate_parents_filter_and_append(tmp_path):
    base = ChromaVectorStore(tmp_path / "chroma", **MODEL)
    entries = [dict(id=str(i), document_id="a", parent_chunk_id="first") for i in range(12)]
    declaration, collection = create(base, "table_rows", entries, [[1., 0., 0.]] * 12)
    extra = [dict(id="second", document_id="a", parent_chunk_id="second"),
             dict(id="third", document_id="b", parent_chunk_id="third")]
    EvidenceIndex.append(collection, extra, [[.9, .1, 0.], [.8, .2, 0.]], 3)
    index = EvidenceIndex(tmp_path, "table_rows", MODEL, entries + extra, declaration)
    vec = [1., 0., 0.]
    assert "second" in dict(index.search(vec, 2, ["a"]))
    assert "third" not in dict(index.search(vec, 2, ["a"]))
    assert list(dict(index.search(vec, 2, ["b"]))) == ["third"]
    assert index.search(vec, 2, []) == []
    assert index.search(vec, 2, ["missing"]) == []
    assert index.search(vec, 0, None) == []
    assert {key for key, score in index.search(vec, 1, None) if score == 1.} == {str(i) for i in range(12)}


def test_wrong_collection_parent_and_bad_vectors_fail_closed(tmp_path):
    base = ChromaVectorStore(tmp_path / "chroma", **MODEL)
    entry = dict(id="image", document_id="doc", parent_chunk_id="caption")
    declaration, collection = create(base, "images", [entry], [[1., 0., 0.]])
    for kind, model, entries in [
        ("table_rows", MODEL, [entry]),
        ("images", dict(MODEL, model="another"), [entry]),
        ("images", MODEL, []),
        ("images", MODEL, [dict(entry, document_id="other")]),
        ("images", MODEL, [dict(entry, parent_chunk_id="other")]),
        ("images", MODEL, [dict(entry, id="other")]),
    ]:
        with pytest.raises(InfrastructureError):
            EvidenceIndex(tmp_path, kind, model, entries, declaration)
    for bad in ([0., 0., 0.], [float("nan"), 0., 0.], [1., 2.]):
        with pytest.raises(ValueError):
            EvidenceIndex.append(collection, [dict(entry, id="wrong")], [bad], 3)
    assert collection.count() == 1
