"""Writable bibliography, separate from immutable QA index snapshots."""
from contextlib import closing, contextmanager
from pathlib import Path
import json
import sqlite3


@contextmanager
def connect(path):
    with closing(sqlite3.connect(path, timeout=5)) as db:
        db.row_factory = sqlite3.Row
        with db:
            yield db


def active_papers(root: Path):
    path = root / "metadata.sqlite3"
    if not path.exists():
        return []
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        return db.execute(
            "SELECT id, filename, file_hash FROM documents WHERE EXISTS "
            "(SELECT 1 FROM chunks WHERE chunks.document_id=documents.id) ORDER BY id"
        ).fetchall()


def legacy_identities():
    return json.loads(Path(__file__).with_name("paper_identities.json").read_text("utf-8"))


def initialize(path: Path, root: Path):
    """Seed only verified ID + PDF matches. Never replace human confirmations."""
    path.parent.mkdir(parents=True, exist_ok=True)
    legacy = legacy_identities()
    active = active_papers(root)
    with connect(path) as db:
        db.executescript("""
            CREATE TABLE IF NOT EXISTS identities (
                document_id TEXT NOT NULL, pdf_sha256 TEXT NOT NULL,
                title TEXT NOT NULL, authors TEXT NOT NULL, year INTEGER NOT NULL,
                label TEXT NOT NULL, provenance TEXT NOT NULL, doi TEXT NOT NULL DEFAULT '',
                abstract TEXT NOT NULL DEFAULT '', confirmed_at TEXT DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY(document_id, pdf_sha256)
            );
            CREATE TABLE IF NOT EXISTS index_builds (
                version TEXT PRIMARY KEY, base TEXT NOT NULL, parent TEXT NOT NULL,
                pdf_sha256 TEXT NOT NULL, status TEXT NOT NULL
                    CHECK(status IN ('building','published','failed','rolled_back')),
                summary TEXT, error TEXT, created_at TEXT DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS index_builds_base ON index_builds(base,status);
            CREATE TABLE IF NOT EXISTS index_retirements (
                version TEXT PRIMARY KEY REFERENCES index_builds(version),
                retired_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, removed_at TEXT
            );
            CREATE TABLE IF NOT EXISTS intakes (
                pdf_sha256 TEXT PRIMARY KEY, filename TEXT NOT NULL, pages INTEGER NOT NULL,
                status TEXT NOT NULL CHECK(status IN ('parsing','review','confirmed','failed')),
                proposal TEXT, error TEXT, batch_id TEXT, updated_at TEXT DEFAULT CURRENT_TIMESTAMP
            );
        """)
        for did, _, digest in active:
            item = legacy.get(did)
            if item and digest == item["pdf_sha256"]:
                db.execute("""INSERT OR IGNORE INTO identities
                    (document_id,pdf_sha256,title,authors,year,label,provenance)
                    VALUES (?,?,?,?,?,?,?)""",
                    (did, digest, item["title"], json.dumps(item["authors"]), item["year"],
                     item["label"], json.dumps(item["provenance"])))


def verified_identities(path, active, *, for_search=False):
    """A confirmed draft alone must never make a paper visible to the agent."""
    if not path or not Path(path).is_file():
        return legacy_identities()
    result = {}
    with closing(sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        fields = "title,authors,year,label,provenance,pdf_sha256" + (",doi,abstract" if for_search else "")
        for did, _, digest in active:
            row = db.execute(f"""SELECT {fields}
                                FROM identities WHERE document_id=? AND pdf_sha256=?""",
                             (did, digest)).fetchone()
            if row:
                result[did] = dict(row) | {"authors": json.loads(row["authors"]),
                                           "provenance": json.loads(row["provenance"])}
    return result
