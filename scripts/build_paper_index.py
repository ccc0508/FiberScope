"""Build one private snapshot from an existing MinerU/Qwen library and a confirmed PDF.

Runs in a separate process so Chroma and rendering resources close before publication.
"""
from hashlib import sha256
import json
import math
from pathlib import Path
import shutil
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "backend"), str(ROOT / "scripts")]

from app.intake_mineru import read_blocks
from freeze_qa_baseline import backup_database
from import_paper_collection import digest, prepare_delta, read, save
from literature_rag.adapters.chroma.evidence_index import EvidenceIndex
from literature_rag.adapters.chroma.paper_index import MANIFEST, sync_papers
from literature_rag.application.paper_discovery import _load_entries
from literature_rag.adapters.chroma.vector_store import ChromaVectorStore
from literature_rag.adapters.providers.dashscope import DashScopeEmbedder
from literature_rag.adapters.sqlite.metadata_store import SqliteMetadataStore
from literature_rag.application.body_context import BodySectionCatalog
from literature_rag.application.table_evidence import TableRelations
from literature_rag.application.visual_evidence import VisualCatalog
from literature_rag.config import Settings
from literature_rag.domain.models import DocumentStatus, VectorRecord


def copy_snapshot(source, output):
    output.mkdir(parents=True, exist_ok=False)
    for name in ("papers", "imports", "visual-assets", "chroma"):
        shutil.copytree(source / name, output / name,
                        ignore=shutil.ignore_patterns("*.lock", "*-wal", "*-shm", "chroma.sqlite3"))
    for name in ("metadata.sqlite3", "chroma/chroma.sqlite3"):
        backup_database(source / name, output / name)
    for name in ("structure.json", "source-pages.json", "table-retrieval.json", "visual-retrieval.json"):
        shutil.copyfile(source / name, output / name)
    if (source / MANIFEST).is_file():
        shutil.copyfile(source / MANIFEST, output / MANIFEST)
    for manifest, data in (("table-retrieval.json", "table-row-vectors.json"),
                           ("visual-retrieval.json", "visual-vectors.json")):
        if "vector_store" not in read(source / manifest):
            shutil.copyfile(source / data, output / data)


def check_snapshot(root, store, identity, vectors):
    structure_hash = digest(root / "structure.json")
    if (read(root / "structure.json")["source_pages_sha256"] != digest(root / "source-pages.json")
            or read(root / "table-retrieval.json")["source_structure_sha256"] != structure_hash
            or read(root / "visual-retrieval.json")["structure_sha256"] != structure_hash):
        raise ValueError("Inconsistent source and structure manifests")
    catalog = BodySectionCatalog.load(root, store)
    tables = TableRelations.load(root, store, **identity)
    tables.validate_body_catalog(catalog)
    images = VisualCatalog.load(root, store, **identity)
    for resource in (tables, images):
        if resource.index is not None:
            resource.index.verify_vectors()
    if set(vectors.collection.get(include=[])["ids"]) != set(catalog.chunks):
        raise ValueError("Inconsistent vector index")
    for doc in store.list_documents():
        path = (root / str(doc.file_path).replace(chr(92), "/")).resolve()
        if (not path.is_relative_to((root / "papers").resolve()) or digest(path) != doc.file_hash
                or doc.status != DocumentStatus.COMPLETED):
            raise ValueError("Invalid source document")
    return tables, images


def migrate_collections(root, store, identity, vectors):
    """Convert only inside an unpublished copy, including the first incremental update."""
    tables, images = check_snapshot(root, store, identity, vectors)
    for kind, resource, key, manifest_file, payload_file, checksum_key in (
        ("table_rows", tables, "rows", "table-retrieval.json", "table-row-vectors.json", "row_vectors_sha256"),
        ("images", images, "assets", "visual-retrieval.json", "visual-vectors.json", "vectors_sha256"),
    ):
        if resource.index is not None:
            continue
        manifest = resource.manifest
        declaration = EvidenceIndex.create(vectors.client, kind, identity)
        collection = vectors.client.get_collection(declaration["collection"], embedding_function=None)
        entries = manifest[key]
        for start in range(0, len(entries), 128):
            batch = entries[start:start+128]
            EvidenceIndex.append(collection, batch, [resource.vectors[e["id"]] for e in batch],
                                 identity["dimensions"])
        EvidenceIndex(root, kind, identity, entries, declaration).verify_vectors()
        manifest.pop(checksum_key)
        manifest["vector_store"] = declaration
        save(root / manifest_file, manifest)
        (root / payload_file).unlink()


def _valid_vectors(vectors, count, dimensions):
    return (
        isinstance(vectors, list)
        and len(vectors) == count
        and all(
            isinstance(row, list)
            and len(row) == dimensions
            and all(isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x) for x in row)
            and any(row)
            for row in vectors
        )
    )


def cached_batch(cache, kind, values, identity, embedder):
    keys = [digest(v) for v in values] if kind == "images" else values
    key = sha256(json.dumps([identity, kind, keys], sort_keys=True).encode()).hexdigest()
    path = cache / (key + ".json")
    data = None
    if path.exists():
        try:
            loaded = read(path)
            if isinstance(loaded, dict) and _valid_vectors(loaded.get("vectors"), len(values), identity["dimensions"]):
                data = loaded
            else:
                path.unlink(missing_ok=True)
        except (OSError, ValueError, UnicodeError):
            path.unlink(missing_ok=True)
    if data is None:
        vectors = embedder.embed_images(values) if kind == "images" else embedder.embed_documents(values)
        if not _valid_vectors(vectors, len(values), identity["dimensions"]):
            raise ValueError("Invalid embedding batch")
        save(path, dict(vectors=vectors))
        return vectors
    return data["vectors"]


def index_papers(root, catalog, vectors, embedder, cache, progress):
    identity = dict(provider=vectors.provider, model=vectors.model, dimensions=vectors.dimensions)
    entries = _load_entries(root, catalog, with_abstracts=True)
    manifest = sync_papers(vectors, entries,
                           lambda texts: cached_batch(cache, "papers", texts, identity, embedder), progress)
    save(root / MANIFEST, manifest)
    return manifest


def build(source, output, folder, filename, pages, settings, embedder, progress, *, catalog=None):
    identity = dict(provider=settings.embedding_provider, model=settings.embedding_model,
                    dimensions=settings.embedding_dimensions)
    pdf = folder / "paper.pdf"
    archive = folder / "mineru-result.zip"
    if digest(pdf) != folder.name:
        raise ValueError("Uploaded PDF hash changed")
    blocks = read_blocks(archive, pages)
    progress("copy")
    copy_snapshot(source, output)
    store = SqliteMetadataStore(output / "metadata.sqlite3")
    vectors = ChromaVectorStore(output / "chroma", **identity)
    migrate_collections(output, store, identity, vectors)
    progress("organize")
    native_hash = sha256(json.dumps(blocks, sort_keys=True).encode()).hexdigest()
    prepare_delta(source, output, settings, [(pdf, filename, blocks, native_hash)])
    plan = read(output / "import-plan.json")
    doc, = plan["documents"]
    if doc["pages"] != pages or doc["sha256"] != folder.name or not doc["chunks"]:
        raise ValueError("Unexpected import plan")
    structure = read(output / "structure.json")
    structure.update(status="ready", vector_index_built=True)
    save(output / "structure.json", structure)
    structure_hash = digest(output / "structure.json")
    cache = folder / "embedding-cache"
    chunks = store.get_chunks(plan["chunk_ids"])
    if not chunks or len(chunks) != doc["chunks"]:
        raise ValueError("Missing document chunks")
    for i in range(0, len(chunks), 20):
        batch = chunks[i:i + 20]
        progress("text", i, len(chunks))
        values = cached_batch(cache, "text", [c.text for c in batch], identity, embedder)
        vectors.upsert([VectorRecord(c.id, c.document_id, c.text, c.page_start, c.page_end, c.filename)
                        for c in batch], values)

    for kind, manifest_name, id_key, entries, size in [
        ("rows", "table-retrieval.json", "row_ids", "rows", 20),
        ("images", "visual-retrieval.json", "asset_ids", "assets", 5),
    ]:
        manifest = read(output / manifest_name)
        ids = set(plan[id_key])
        new = [r for r in manifest[entries] if r["id"] in ids]
        collection = vectors.client.get_collection(manifest["vector_store"]["collection"],
                                                   embedding_function=None)
        for i in range(0, len(new), size):
            progress(kind, i, len(new))
            batch = new[i:i + size]
            inputs = [output / a["image_path"] if kind == "images" else a["text"] for a in batch]
            values = cached_batch(cache, kind, inputs, identity, embedder)
            EvidenceIndex.append(collection, batch, values, identity["dimensions"])
        manifest["structure_sha256" if kind == "images" else "source_structure_sha256"] = structure_hash
        save(output / manifest_name, manifest)

    if settings.paper_discovery_semantic:
        manifest = index_papers(output, catalog, vectors, embedder, cache, progress)
    else:
        # Never send a new paper to a stale, copied directory collection.
        (output / MANIFEST).unlink(missing_ok=True)
        manifest = None
    progress("verify")
    check_snapshot(output, store, identity, vectors)
    summary = dict(sha256=folder.name, chunks=doc["chunks"], rows=doc["table_rows"],
                   images=len(plan["asset_ids"]), warnings=len(plan["warnings"]))
    if manifest:
        summary.update(paper_vectors=manifest["count"], paper_embeddings_added=manifest["embedded"])
    save(output / "verified.json", summary)
    return summary


class EmbeddingConfigError(ValueError):
    """Raised when required DashScope embedding configuration is missing or incompatible."""


def main():
    job = json.load(sys.stdin)
    output = Path(job["output"])

    def progress(stage, done=0, total=0):
        save(output.parent / "progress.json", dict(stage=stage, done=done, total=total))

    progress("config")
    settings = Settings(_env_file=ROOT / "backend/.env.literature")
    if settings.embedding_provider != "dashscope" or not settings.embedding_api_key:
        raise EmbeddingConfigError("DashScope embedding configuration required")
    embedder = DashScopeEmbedder(settings.embedding_model, settings.embedding_dimensions,
                                settings.embedding_api_key.get_secret_value(), settings.embedding_base_url)

    build(Path(job["source"]), output, Path(job["folder"]), job["filename"], job["pages"],
          settings, embedder, progress, catalog=job.get('catalog'))


if __name__ == "__main__":
    main()
