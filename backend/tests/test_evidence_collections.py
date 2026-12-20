"""Real Chroma, synthetic embeddings. No API calls or project data."""
from dataclasses import asdict
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import sys
from zipfile import ZipFile

from pypdf import PdfWriter
import pytest

from literature_rag.adapters.chroma.evidence_index import EvidenceIndex
from literature_rag.adapters.chroma.vector_store import ChromaVectorStore
from literature_rag.adapters.sqlite.metadata_store import SqliteMetadataStore
from literature_rag.application.table_evidence import TableRelations, TableVectorSearch
from literature_rag.application.visual_evidence import VisualCatalog, VisualVectorSearch
from literature_rag.config import Settings
from literature_rag.domain.errors import InfrastructureError
from literature_rag.domain.models import Document, DocumentStatus, VectorRecord
from tests.test_table_evidence import chunk, relations, table_text
from tests.test_visual_evidence import PNG, fixture as visual_fixture

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))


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


def test_search_stops_early_when_all_scope_parents_covered_and_validates_query(tmp_path):
    base = ChromaVectorStore(tmp_path / "chroma", **MODEL)
    entries, vectors = [], []
    for parent_idx, parent in enumerate(("p1", "p2", "p3")):
        for row_idx in range(30):
            entries.append(dict(id=f"{parent}_{row_idx}", document_id="doc_a", parent_chunk_id=parent))
            # Top rows of each parent sit near [1, 0, 0]; tail rows sit further away.
            offset = (row_idx * 3 + parent_idx) * 0.02
            vectors.append([1.0, offset, 0.0])
    declaration, _ = create(base, "table_rows", entries, vectors)
    index = EvidenceIndex(tmp_path, "table_rows", MODEL, entries, declaration)

    calls = []
    real_query = index.collection.query

    def spy_query(*args, **kwargs):
        calls.append(kwargs.get("n_results"))
        return real_query(*args, **kwargs)

    index.collection.query = spy_query
    # Production top_k=50 exceeds the 3 distinct parents in doc_a; one query strictly covers all 3.
    hits = index.search([1.0, 0.0, 0.0], 50, ["doc_a"])
    assert calls == [51]
    assert {index.bindings[k]["parent_chunk_id"] for k, _ in hits} == {"p1", "p2", "p3"}

    for bad_query in ([0.0, 0.0, 0.0], [float("nan"), 1.0, 0.0], [1.0, 0.0]):
        with pytest.raises(InfrastructureError):
            index.search(bad_query, 5, None)


def test_conflicting_vector_store_and_json_checksum_rejected(tmp_path):
    base = ChromaVectorStore(tmp_path / "chroma", **MODEL)
    table = relations(chunk("table", table_text(), "table"))
    images, _, _ = visual_fixture(tmp_path)
    store = table.metadata
    for asset in images.assets:
        key = asset.parent_chunk_id
        store.chunks[key] = chunk(key, f"Figure {asset.page}. Caption", "figure_caption", page=asset.page)
    (tmp_path / "structure.json").write_bytes(b"{}")
    images.manifest["structure_sha256"] = sha256(b"{}").hexdigest()

    t_decl, _ = create(base, "table_rows", table.manifest["rows"],
                       [table.vectors[e["id"]] for e in table.manifest["rows"]])
    (tmp_path / "table-retrieval.json").write_text(
        json.dumps(dict(table.manifest, vector_store=t_decl, row_vectors_sha256="a" * 64)),
        encoding="utf-8",
    )
    with pytest.raises(InfrastructureError, match="conflicting"):
        TableRelations.load(tmp_path, store, **MODEL)

    v_decl, _ = create(base, "images", images.manifest["assets"],
                       [images.vectors[e["id"]] for e in images.manifest["assets"]])
    (tmp_path / "visual-retrieval.json").write_text(
        json.dumps(dict(images.manifest, vector_store=v_decl, vectors_sha256="b" * 64)),
        encoding="utf-8",
    )
    with pytest.raises(InfrastructureError, match="conflicting"):
        VisualCatalog.load(tmp_path, store, **MODEL)


def _blank_pdf(marker: bytes = b"") -> bytes:
    buf = BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(width=300, height=480)
    writer.write(buf)
    return buf.getvalue() + marker


def _mineru_zip(title: str, table_label: str) -> bytes:
    blocks = [
        {"type": "text", "text": "Introduction", "text_level": 1, "page_idx": 0, "bbox": [10, 10, 200, 40]},
        {"type": "text", "text": f"{title}. See {table_label} and Figure 1.", "page_idx": 0, "bbox": [10, 50, 400, 90]},
        {
            "type": "table",
            "table_caption": [f"{table_label}. Refining data."],
            "table_body": (
                "<table><tr><th>Revolutions</th><th>CI (%)</th></tr>"
                "<tr><td>4000</td><td>70.4</td></tr></table>"
            ),
            "page_idx": 0,
            "bbox": [10, 100, 400, 220],
        },
        {"type": "image", "image_caption": ["Figure 1. Fiber crop."], "page_idx": 0, "bbox": [10, 240, 300, 380]},
    ]
    buf = BytesIO()
    with ZipFile(buf, "w") as z:
        z.writestr("paper/test_content_list.json", json.dumps(blocks))
    return buf.getvalue()


def _legacy_multimodal_library(root: Path, dimensions: int = 256):
    import import_paper_collection

    for sub in ("papers", "imports", "visual-assets", "chroma"):
        (root / sub).mkdir(parents=True, exist_ok=True)
    store = SqliteMetadataStore(root / "metadata.sqlite3")
    store.initialize()
    identity = dict(provider="dashscope", model="qwen3-vl-embedding", dimensions=dimensions)
    vectors = ChromaVectorStore(root / "chroma", **identity)
    for name, payload in (
        ("structure.json", {"version": "mineru-body-sections-v1", "status": "ready", "mapping": {}, "sections": []}),
        ("table-retrieval.json", {
            "version": "table-evidence-v1", "embedding": identity, "rows": [], "links": [], "parent_text_sha256": {},
        }),
        ("visual-retrieval.json", {
            "version": "pdf-visual-evidence-v1", "status": "ready", "embedding": identity,
            "assets": [], "parent_text_sha256": {}, "source_regions": {},
        }),
        ("source-pages.json", []),
    ):
        (root / name).write_text(json.dumps(payload), encoding="utf-8")

    pdf_bytes = _blank_pdf(b"\n%base")
    pdf_path = root / "seed.pdf"
    pdf_path.write_bytes(pdf_bytes)
    with ZipFile(BytesIO(_mineru_zip("Baseline paper", "Table 1"))) as z:
        blocks = json.loads(z.read("paper/test_content_list.json"))
    settings = Settings(_env_file=None, embedding_provider="dashscope",
                        embedding_model="qwen3-vl-embedding", embedding_dimensions=dimensions)
    import_paper_collection.prepare_delta(
        root, root, settings, [(pdf_path, "seed.pdf", blocks, sha256(b"seed").hexdigest())]
    )
    pdf_path.unlink()
    structure = json.loads((root / "structure.json").read_text(encoding="utf-8"))
    structure.update(status="ready", vector_index_built=True)
    import_paper_collection.save(root / "structure.json", structure)
    structure_hash = import_paper_collection.digest(root / "structure.json")

    all_chunks = store.get_chunks(list(structure["mapping"]))
    base_vec = [1.0] + [0.0] * (dimensions - 1)
    vectors.upsert(
        [VectorRecord(c.id, c.document_id, c.text, c.page_start, c.page_end, c.filename) for c in all_chunks],
        [base_vec for _ in all_chunks],
    )
    table = json.loads((root / "table-retrieval.json").read_text(encoding="utf-8"))
    import_paper_collection.save(
        root / "table-row-vectors.json",
        {"rows": [{"id": r["id"], "vector": base_vec} for r in table["rows"]]},
    )
    table.update(
        row_vectors_sha256=import_paper_collection.digest(root / "table-row-vectors.json"),
        source_structure_sha256=structure_hash,
    )
    import_paper_collection.save(root / "table-retrieval.json", table)

    visual = json.loads((root / "visual-retrieval.json").read_text(encoding="utf-8"))
    import_paper_collection.save(
        root / "visual-vectors.json",
        {"rows": [{"id": a["id"], "vector": base_vec} for a in visual["assets"]]},
    )
    visual.update(
        status="ready",
        vectors_sha256=import_paper_collection.digest(root / "visual-vectors.json"),
        structure_sha256=structure_hash,
    )
    import_paper_collection.save(root / "visual-retrieval.json", visual)
    return identity, settings


class _FakeMultiEmbedder:
    def __init__(self, dimensions: int = 256):
        self.dimensions = dimensions
        self.text_calls = 0
        self.image_calls = 0
        self.last_usage = {"input_tokens": 5, "total_tokens": 5}
        self.last_calls = [{"status": "completed", "api_calls": 1}]

    def embed_documents(self, texts):
        self.text_calls += len(texts)
        return [[0.0, 1.0] + [0.0] * (self.dimensions - 2) for _ in texts]

    def embed_images(self, paths):
        self.image_calls += len(paths)
        return [[0.0, 0.0, 1.0] + [0.0] * (self.dimensions - 3) for _ in paths]


def test_migration_and_incremental_build(tmp_path, monkeypatch):
    import build_paper_index
    import migrate_evidence_collections

    legacy = tmp_path / "legacy"
    identity, settings = _legacy_multimodal_library(legacy)

    # 1. Offline CLI migration via isolated subprocess.
    migrated = tmp_path / "migrated"
    monkeypatch.setattr(sys, "argv", ["migrate_evidence_collections.py", str(legacy), str(legacy / "inside")])
    with pytest.raises(SystemExit):
        migrate_evidence_collections.main()
    monkeypatch.setattr(sys, "argv", ["migrate_evidence_collections.py", str(legacy), str(migrated)])
    migrate_evidence_collections.main()
    assert (migrated / "collection-migration.json").is_file()
    assert not (migrated / "table-row-vectors.json").exists()
    assert not (migrated / "visual-vectors.json").exists()
    migrated_store = SqliteMetadataStore(migrated / "metadata.sqlite3")
    migrated_vectors = ChromaVectorStore(migrated / "chroma", **identity)
    tables, images = build_paper_index.check_snapshot(migrated, migrated_store, identity, migrated_vectors)
    assert tables.index is not None and images.index is not None
    assert len(migrated_vectors.client.list_collections()) == 3

    # 2. Incremental build starting from the legacy JSON source auto-migrates and appends Paper 2.
    def stage_upload(name: str, marker: bytes, title: str):
        pdf_bytes = _blank_pdf(marker)
        digest_hex = sha256(pdf_bytes).hexdigest()
        folder = tmp_path / "u" / digest_hex
        folder.mkdir(parents=True)
        (folder / "paper.pdf").write_bytes(pdf_bytes)
        (folder / "mineru-result.zip").write_bytes(_mineru_zip(title, "Table 1"))
        return folder, name

    embedder = _FakeMultiEmbedder(identity["dimensions"])
    upload1, fname1 = stage_upload("paper2.pdf", b"\n%second", "Second paper")
    v1_out = tmp_path / "v1" / "library"
    summary1 = build_paper_index.build(
        legacy, v1_out, upload1, fname1, 1, settings, embedder, lambda *_: None
    )
    assert summary1["paper_vectors"] == summary1["paper_embeddings_added"] == 2
    assert summary1["chunks"] >= 1 and summary1["rows"] >= 1 and summary1["images"] >= 1
    assert not (v1_out / "table-row-vectors.json").exists()
    assert not (v1_out / "visual-vectors.json").exists()
    assert len(SqliteMetadataStore(v1_out / "metadata.sqlite3").list_documents()) == 2

    # 3. Incremental build starting from the already-migrated Chroma snapshot appends Paper 3.
    upload2, fname2 = stage_upload("paper3.pdf", b"\n%third", "Third paper")
    v2_out = tmp_path / "v2" / "library"
    summary2 = build_paper_index.build(
        v1_out, v2_out, upload2, fname2, 1, settings, embedder, lambda *_: None
    )
    assert summary2["paper_vectors"] == 3 and summary2["paper_embeddings_added"] == 1
    assert summary2["chunks"] >= 1 and summary2["rows"] >= 1 and summary2["images"] >= 1
    v2_store = SqliteMetadataStore(v2_out / "metadata.sqlite3")
    assert len(v2_store.list_documents()) == 3
    v2_tables = TableRelations.load(v2_out, v2_store, **identity)
    v2_images = VisualCatalog.load(v2_out, v2_store, **identity)
    assert v2_tables.index is not None and len(v2_tables.rows) == 3
    assert v2_images.index is not None and len(v2_images.assets) == 6


def test_reembed_literature_succeeds_from_migrated_chroma_library(tmp_path):
    import migrate_evidence_collections
    import reembed_literature

    legacy = tmp_path / "legacy"
    identity, _ = _legacy_multimodal_library(legacy)
    migrated = tmp_path / "migrated"
    migrate_evidence_collections.convert(legacy, migrated)

    # Ensure structure.json has table_evidence section expected by reembed_literature.
    structure = json.loads((migrated / "structure.json").read_text(encoding="utf-8"))
    structure.setdefault("table_evidence", {})
    (migrated / "structure.json").write_text(json.dumps(structure), encoding="utf-8")

    reembedded = tmp_path / "reembedded"
    new_settings = Settings(
        _env_file=None,
        embedding_provider="dashscope",
        embedding_model="qwen3-vl-embedding",
        embedding_dimensions=512,
        embedding_batch_size=10,
    )
    result = reembed_literature.build(
        migrated, reembedded, new_settings, embedder=_FakeMultiEmbedder(512)
    )
    assert result["status"] == "ready"
    new_manifest = json.loads((reembedded / "table-retrieval.json").read_text(encoding="utf-8"))
    assert "vector_store" not in new_manifest and new_manifest["row_vectors_sha256"]
    rel = TableRelations.load(
        reembedded, SqliteMetadataStore(reembedded / "metadata.sqlite3"),
        "dashscope", "qwen3-vl-embedding", 512,
    )
    assert rel.index is None and len(rel.rows) >= 1


def test_compare_evidence_collections_creates_report_parent_dir(tmp_path, monkeypatch):
    import compare_evidence_collections

    legacy = tmp_path / "legacy"
    migrated = tmp_path / "migrated"
    identity, _ = _legacy_multimodal_library(legacy)
    import migrate_evidence_collections
    migrate_evidence_collections.convert(legacy, migrated)

    chunks = SqliteMetadataStore(legacy / "metadata.sqlite3").get_chunks(
        list(json.loads((legacy / "structure.json").read_text(encoding="utf-8"))["mapping"])
    )
    qrels = {
        "metadata_sha256": sha256((legacy / "metadata.sqlite3").read_bytes()).hexdigest(),
        "structure_sha256": sha256((legacy / "structure.json").read_bytes()).hexdigest(),
        "relevant": {"FS8-001": [chunks[0].id]},
    }
    cache_path = tmp_path / "cache" / "queries.json"
    report_path = tmp_path / "nested" / "reports" / "out.json"
    monkeypatch.setattr(compare_evidence_collections, "read", lambda p: qrels if p.name == "chunk-qrels.json" else json.loads(p.read_bytes()))
    monkeypatch.setattr(
        compare_evidence_collections,
        "query_vectors",
        lambda args, ids, ident: {ids[0]: [1.0] + [0.0] * (ident["dimensions"] - 1)},
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "compare_evidence_collections.py",
            str(legacy),
            str(migrated),
            "--cache",
            str(cache_path),
            "--report",
            str(report_path),
        ],
    )
    compare_evidence_collections.main()
    assert report_path.is_file()
    summary = json.loads(report_path.read_text(encoding="utf-8"))["summary"]
    assert summary["questions"] == 1 and summary["10"]["same_order"] == 1
