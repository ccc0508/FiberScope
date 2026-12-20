"""Build paper-level discovery vectors into a new snapshot copy.

The active snapshot is never opened for writing. The command copies a snapshot to
an empty sibling directory, embeds verified title/abstract metadata there, and
writes paper-vectors.json only after the collection is verified.
"""
import argparse
from contextlib import suppress
import json
import shutil
import sys
from pathlib import Path
from time import perf_counter

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "backend"), str(ROOT / "scripts")]

from literature_rag.adapters.chroma.paper_index import MANIFEST, sync_papers
from literature_rag.adapters.chroma.vector_store import ChromaVectorStore
from literature_rag.application.paper_discovery import _load_entries
from literature_rag.config import Settings
from literature_rag.diagnostics import combined_usage
from literature_rag.adapters.providers.dashscope import DashScopeEmbedder
from freeze_qa_baseline import backup_database


def _safe_destination(source: Path, output: Path) -> None:
    source = source.resolve()
    output = output.resolve()
    if output == source or output.is_relative_to(source) or source.is_relative_to(output):
        raise ValueError("output must be a new directory outside source")
    if output.exists():
        raise FileExistsError(f"output already exists: {output.name}")


def migrate(source: Path, output: Path, *, catalog: Path | None = None,
            settings: Settings | None = None) -> dict:
    source = source.resolve()
    output = output.resolve()
    _safe_destination(source, output)
    if not (source / "metadata.sqlite3").is_file() or not (source / "chroma/chroma.sqlite3").is_file():
        raise ValueError("source is not a complete paper index snapshot")
    settings = settings or Settings(_env_file=ROOT / "backend/.env.literature")
    if settings.embedding_provider != "dashscope" or not settings.embedding_api_key:
        raise ValueError("DashScope embedding configuration is required")
    identity = dict(provider=settings.embedding_provider, model=settings.embedding_model,
                    dimensions=settings.embedding_dimensions)
    started = perf_counter()
    usage = []
    # Claim this path before entering the cleanup block. A competing process
    # that creates it first owns it, even if our earlier existence check passed.
    output.mkdir(parents=True, exist_ok=False)
    try:
        # Copy SQLite through the online backup API so committed WAL pages are
        # included without ever opening the source in write mode.
        shutil.copytree(source, output, dirs_exist_ok=True,
                        ignore=shutil.ignore_patterns("*.sqlite3", "*-wal", "*-shm", "*.lock", MANIFEST))
        backup_database(source / "metadata.sqlite3", output / "metadata.sqlite3")
        backup_database(source / "chroma/chroma.sqlite3", output / "chroma/chroma.sqlite3")
        entries = _load_entries(output, catalog, with_abstracts=True)
        if not entries:
            raise ValueError("source has no active papers")

        def embed(values):
            vectors = embedder.embed_documents(values)
            usage.append({"usage": embedder.last_usage})
            return vectors

        embedder = DashScopeEmbedder(settings.embedding_model, settings.embedding_dimensions,
                                    settings.embedding_api_key.get_secret_value(),
                                    settings.embedding_base_url)
        try:
            store = ChromaVectorStore(output / "chroma", **identity)
            with store.client:
                manifest = sync_papers(store, entries, embed, lambda *_: None)
        finally:
            with suppress(Exception):
                embedder.client.close()
        (output / MANIFEST).write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf8")
        elapsed = round((perf_counter() - started) * 1000, 3)
        return dict(status="ready", source=str(source), output=str(output), collection=manifest["collection"],
                    papers=manifest["count"], embedded=manifest["embedded"],
                    embedding_batches=len(usage), embedding_usage=combined_usage(usage),
                    elapsed_ms=elapsed)
    except BaseException:
        shutil.rmtree(output, ignore_errors=True)
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--catalog", type=Path, help="paper intake catalog.sqlite3")
    args = parser.parse_args()
    result = migrate(args.source, args.output, catalog=args.catalog)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

