"""Only use disposable web libraries. No remote parsing, embedding or answer calls."""
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import sqlite3

import pytest
from filelock import Timeout

from app import literature, paper_index
from app.qa_history import HistoryStore
from .test_literature_api import finished
from .test_paper_intake import FIELDS, URL, client, config, fake_build, pdf, publishable, upload

BASE = "/api/v1/literature"
TEXT = "The fibre length is 1.8 mm."
BOX = [20, 31, 300, 124]


@pytest.fixture
def publish(publishable, client, config, pdf, monkeypatch):
    monkeypatch.setattr(paper_index, "run_worker", fake_build)
    versions = []

    def create():
        if versions:
            payload = pdf + f"\n%{len(versions)}".encode()
            url = URL + "/" + upload(client, payload).json()["id"]
            assert client.post(url + "/confirm", json=FIELDS).status_code == 200
        else:
            url = publishable
        response = client.post(url + "/index")
        assert response.status_code == 202
        version = response.json()["version"]
        assert paper_index.current(config) == version
        versions.append(version)
        return version

    return create


def make_history(config, version):
    history = HistoryStore(config.root / "qa_history.sqlite3")
    history.initialize()
    owner, _ = history.session(None)
    rid = history.create(owner, "request", "question", {"paper_index_version": version})["id"]
    return history, rid


def cited_answer(config, version, pdf):
    library = paper_index.snapshot(config, version).library_root
    digest = sha256(pdf).hexdigest()
    did = "doc_" + digest[:16]
    with closing(sqlite3.connect(library / "metadata.sqlite3")) as db, db:
        db.execute("ALTER TABLE chunks ADD COLUMN id TEXT")
        db.execute("ALTER TABLE chunks ADD COLUMN text TEXT")
        db.execute("UPDATE chunks SET id='chunk', text=? WHERE document_id=?", (TEXT, did))
    entry = dict(text_sha256=sha256(TEXT.encode()).hexdigest(), source_spans=[dict(page=1, bbox=BOX)])
    (library / "structure.json").write_text(json.dumps(dict(mapping=dict(chunk=entry))))
    common = dict(document_id=did, page_start=1, page_end=1, document_hash=digest)
    citations = [
        dict(common, ref="[1]", chunk_id="chunk", excerpt=TEXT),
        dict(common, ref="[2]", kind="source_image", visual_assets=[dict(document_id=did, page=1, bbox=BOX)]),
        dict(ref="[3]", kind="experiment_query", document_id=""),
    ]
    return dict(status="answered", answer="答案 [1][2][3]", citations=citations,
                configuration=dict(paper_index_version=version))


def test_default_keep_three_and_stop_at_pruned_parent(config, publish):
    v1, v2, v3, v4, v5 = (publish() for _ in range(5))
    assert not paper_index.folder(config, v1).exists()
    assert not paper_index.folder(config, v2).exists()
    assert (config.library_root / "metadata.sqlite3").exists()
    assert paper_index.rollback(config, v5) == v4
    assert paper_index.rollback(config, v4) == v3
    with pytest.raises(ValueError, match="expired"):
        paper_index.rollback(config, v3)
    fresh = publish()
    assert paper_index.prune(config) == {v3: "retained", fresh: "retained"}
    assert not paper_index.folder(config, v4).exists()


@pytest.mark.parametrize("legacy", [True, False])
def test_rolled_back_paper_citations_survive_cleanup(legacy, config, client, pdf, publish, monkeypatch):
    version = publish()
    answer = cited_answer(config, version, pdf)
    did = answer["citations"][0]["document_id"]
    if legacy:
        history, rid = make_history(config, version)
        history.complete(rid, answer, 1)
        history.manage(rid, "delete")
    else:
        monkeypatch.setattr(literature, "run_answer", lambda *_: answer)
        rid = client.post(BASE + "/ask", json={"question": "check references"}).json()["id"]
        assert finished(client, rid)["status"] == "answered"
        history = HistoryStore(config.root / "qa_history.sqlite3")
    assert bool(history.citation_location(rid, "[1]")) == (not legacy)
    paper_index.rollback(config, version)
    assert paper_index.prune(config)[version] == "eligible"
    assert bool(history.citation_location(rid, "[1]")) == (not legacy)
    assert paper_index.prune(config, apply=True)[version] == "removed"
    assert not paper_index.folder(config, version).exists()
    if legacy:
        history.manage(rid, "restore")
    for ref in (1, 2):
        location = client.get(f"{BASE}/history/{rid}/citations/{ref}/location")
        assert location.status_code == 200
        assert location.json() == dict(document_id=did, filename="article.pdf", page_start=1, page_end=1,
                                       regions=[dict(page=1, bbox=BOX)])
    assert client.get(f"{BASE}/history/{rid}/citations/3/location").status_code == 404
    assert client.get(f"{BASE}/documents/{did}/pdf").content == pdf
    assert did not in {d["id"] for d in client.get(BASE + "/documents").json()["documents"]}


def test_pins_processing_pause_and_configured_evaluation(config, publish):
    config.index_keep_versions = 1
    v1 = publish()
    history, rid = make_history(config, v1)
    v2 = publish()
    config.index_pinned_versions = [v2]
    assert paper_index.prune(config)[v1] == "in_use"
    history.pause(rid, "digest", 1)
    v3 = publish()
    assert paper_index.prune(config, apply=True) == {v1: "in_use", v2: "retained", v3: "retained"}
    history.end_pause(rid)
    assert paper_index.prune(config, apply=True)[v1] == "removed"
    assert paper_index.folder(config, v2).exists()
    config.index_pinned_versions = []
    with paper_index.lock_for(config), pytest.raises(Timeout):
        paper_index.prune(config, apply=True)
    assert paper_index.prune(config, apply=True)[v2] == "removed"


def test_missing_original_or_unreadable_structure_defers_cleanup(config, publish, pdf):
    config.index_keep_versions = 1
    v1 = publish()
    history, rid = make_history(config, v1)
    history.complete(rid, cited_answer(config, v1, pdf), 1)
    durable = config.catalog_path.parent / sha256(pdf).hexdigest() / "paper.pdf"
    durable.write_bytes(b"wrong bytes")
    v2 = publish()
    assert paper_index.prune(config)[v1] == "deferred"
    durable.write_bytes(pdf)
    structure = paper_index.snapshot(config, v1).library_root / "structure.json"
    original = structure.read_bytes()
    structure.write_bytes(b"{")
    assert paper_index.prune(config, apply=True)[v1] == "deferred"
    assert paper_index.current(config) == v2
    structure.write_bytes(original)
    assert paper_index.prune(config, apply=True)[v1] == "removed"


def test_partial_deletion_can_retry_without_reopening_metadata(config, publish, monkeypatch):
    config.index_keep_versions = 1
    first = publish()
    library = paper_index.snapshot(config, first).library_root

    def fail_once(path):
        assert Path(path) == library
        (library / "metadata.sqlite3").unlink()
        raise PermissionError("busy")

    with monkeypatch.context() as patch:
        patch.setattr(paper_index.shutil, "rmtree", fail_once)
        second = publish()
    assert paper_index.current(config) == second
    assert paper_index.prune(config)[first] == "retry"
    assert paper_index.prune(config, apply=True)[first] == "removed"
    assert paper_index.prune(config) == {second: "retained"}


def test_retention_never_removes_unknown_directories(config, publish):
    version = publish()
    unknown = paper_index.folder(config, "e" * 32)
    unknown.mkdir()
    assert paper_index.prune(config, apply=True) == {version: "retained"}
    assert unknown.exists()
