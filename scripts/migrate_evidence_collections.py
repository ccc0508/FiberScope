"""Offline conversion. A private worker closes Chroma before promoting the new library."""
import argparse
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory


def convert(source, target):
    os.environ["ANONYMIZED_TELEMETRY"] = "False"
    from build_paper_index import (ChromaVectorStore, SqliteMetadataStore, check_snapshot,
                                   copy_snapshot, migrate_collections, read, save)
    copy_snapshot(source, target)
    identity = read(target / "table-retrieval.json")["embedding"]
    store = SqliteMetadataStore(target / "metadata.sqlite3")
    vectors = ChromaVectorStore(target / "chroma", **identity)
    migrate_collections(target, store, identity, vectors)
    tables, images = check_snapshot(target, store, identity, vectors)
    summary = dict(chunks=vectors.collection.count(), rows=len(tables.rows), images=len(images.assets))
    save(target / "collection-migration.json", summary)
    print(summary)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("target", type=Path)
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    source, target = args.source.resolve(), args.target.resolve()
    if target.exists() or target.is_relative_to(source):
        parser.error("Select a new destination outside the source library")
    if args.worker:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        convert(source, target)
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=target.parent, prefix=".chroma-migration-") as stage:
        output = Path(stage) / "library"
        env = dict(os.environ, ANONYMIZED_TELEMETRY="False")
        subprocess.run(
            [sys.executable, "-I", "-X", "utf8", str(Path(__file__).resolve()),
             str(source), str(output), "--worker"],
            check=True,
            env=env,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if target.exists():
            raise FileExistsError(target)
        output.rename(target)


if __name__ == "__main__":
    main()
