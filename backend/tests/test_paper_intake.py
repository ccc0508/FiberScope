from contextlib import closing
from hashlib import sha256
from io import BytesIO
import json
import math
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path
import shutil
from zipfile import ZipFile

from fastapi import FastAPI
from fastapi.testclient import TestClient
from filelock import FileLock
import httpx
from pypdf import PdfWriter
import pytest

from app import intake_mineru, literature, paper_index, paper_intake
from literature_rag.application.paper_catalog import connect, initialize, legacy_identities
from literature_rag.application.paper_directory import load_paper_directory

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

URL = "/api/v1/literature/intake"
FIELDS = dict(title="修正后的题名", authors=["甲", "乙"], year=2023, doi="10.1234/2022.foo", abstract="摘要")


def archive(page=0):
    buf = BytesIO()
    with ZipFile(buf, "w") as z:
        blocks = [
            dict(type="text", text="Paper title", text_level=1),
            dict(type="text", text="Alice A<sup>1</sup>, Sof<sup>fi</sup>a B"),
            dict(type="text", text="To cite this article: Alice A (2023) DOI: 10.1234/2022.foo"),
            dict(type="text", text="Abstract: Research"),
            dict(type="header", text="Journal (2022) 10:200"),
            dict(type="image"), dict(type="table"),
        ]
        z.writestr("folder/test_content_list.json", json.dumps([dict(b, page_idx=page) for b in blocks]))
    return buf.getvalue()


@pytest.fixture
def pdf():
    buf = BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(width=300, height=480)
    writer.write(buf)
    return buf.getvalue()


@pytest.fixture
def config(tmp_path, monkeypatch):
    monkeypatch.setenv("MINERU_API_TOKEN", "fake")
    monkeypatch.setenv("MINERU_API_BASE_URL", "https://mineru.net")
    index = tmp_path / "snapshot"
    index.mkdir()
    with sqlite3.connect(index / "metadata.sqlite3") as db:
        db.executescript("""CREATE TABLE documents (id TEXT,filename TEXT,file_hash TEXT,
                            status TEXT DEFAULT 'completed', page_count INTEGER,chunk_count INTEGER);
                            CREATE TABLE chunks(document_id TEXT);""")
        for did, item in legacy_identities().items():
            db.execute("INSERT INTO documents(id,filename,file_hash) VALUES (?,?,?)",
                       (did, did + ".pdf", item["pdf_sha256"]))
            db.execute("INSERT INTO chunks(document_id) VALUES (?)", (did,))
    return literature.LiteratureSettings(_env_file=None, enabled=True, intake_enabled=True,
                                         data_dir=tmp_path, library_dir=index)


@pytest.fixture
def client(config, monkeypatch):
    def offline(settings, folder, batch, save):
        (folder / "mineru-result.zip").write_bytes(archive())

    monkeypatch.setattr(paper_intake, "fetch_archive", offline)
    app = FastAPI()
    app.include_router(literature.router(config))
    with TestClient(app) as test:
        yield test


def upload(client, data):
    return client.post(URL, content=data, params={"filename": "article.pdf"},
                       headers={"Content-Type": "application/pdf"})


def test_seed_is_idempotent_hash_bound_and_read_only(config):
    index = config.library_root
    before = (index / "metadata.sqlite3").read_bytes()
    initialize(config.catalog_path, index)
    initialize(config.catalog_path, index)
    original = load_paper_directory(index)
    assert original and load_paper_directory(index, config.catalog_path) == original
    assert (index / "metadata.sqlite3").read_bytes() == before
    with connect(config.catalog_path) as db:
        assert db.execute("SELECT COUNT(*) FROM identities").fetchone()[0] == len(original)
        db.execute("UPDATE identities SET title='SQLite title'")
    initialize(config.catalog_path, index)
    assert load_paper_directory(index, config.catalog_path)[0]["title"] == "SQLite title"
    with sqlite3.connect(index / "metadata.sqlite3") as db:
        db.execute("UPDATE documents SET file_hash='changed'")
    assert load_paper_directory(index, config.catalog_path)[0]["identity_status"] == "unverified"


def test_management_is_opt_in(config):
    config.intake_enabled = False
    app = FastAPI()
    app.include_router(literature.router(config))
    with TestClient(app) as client:
        assert client.get(URL).status_code == 404
        assert not config.catalog_path.exists()


def test_shared_intake_and_pdf_validation(client, config, pdf):
    assert client.get("/api/v1/literature/documents").json()["intake_enabled"] is True
    response = client.get(URL)
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    assert client.get(URL + "/" + "a" * 64 + "/pdf").status_code == 404
    assert client.get(URL, headers={"origin": "https://example.org"}).status_code == 403
    assert upload(client, b"invalid").status_code == 422
    assert upload(client, b"%PDF-broken").status_code == 422
    assert client.get(URL + "/invalid/pdf").status_code == 422
    with sqlite3.connect(config.library_root / "metadata.sqlite3") as db:
        db.execute("UPDATE documents SET file_hash=?", (sha256(pdf).hexdigest(),))
    assert upload(client, pdf).status_code == 409
    assert not client.get(URL).json()["items"]


def test_upload_review_and_confirm_do_not_publish(config, client, pdf):
    original = load_paper_directory(config.library_root)
    result = upload(client, pdf)
    assert result.status_code == 202
    url = URL + "/" + result.json()["id"]
    assert upload(client, pdf).status_code == 409
    assert client.get(url + "/pdf").content == pdf
    data = client.get(url).json()
    assert (data["year"], data["doi"], data["tables"], data["images"]) == (2023, FIELDS["doi"], 1, 1)
    assert data["authors"] == ["Alice A", "Soffia B"] and data["abstract"] == "Research"
    assert data["status"] == "review"
    for invalid in ({"year": None}, {"authors": ["  "]}, {"title": ""}, {"extra": "not allowed"}):
        assert client.post(url + "/confirm", json={**FIELDS, **invalid}).status_code == 422
    assert client.post(url + "/confirm", json=FIELDS).status_code == 200
    assert client.post(url + "/confirm", json=FIELDS).status_code == 409
    assert client.post(url + "/retry").status_code == 409
    confirmed = client.get(url).json()
    assert confirmed["status"] == "confirmed" and FIELDS.items() <= confirmed.items()
    with connect(config.catalog_path) as db:
        assert json.loads(db.execute("SELECT proposal FROM intakes").fetchone()[0])["title"] == "Paper title"
    assert load_paper_directory(config.library_root, config.catalog_path) == original
    assert len(client.get("/api/v1/literature/documents").json()["documents"]) == len(original)


def test_failure_redaction_busy_recovery_and_retry(config, client, pdf, monkeypatch):
    def fail(settings, folder, batch, save):
        save("batch")
        raise RuntimeError("secret provider detail")

    with monkeypatch.context() as patch:
        patch.setattr(paper_intake, "fetch_archive", fail)
        url = URL + "/" + upload(client, pdf).json()["id"]
    item = client.get(URL).json()["items"][0]
    assert item["status"] == "failed" and "secret" not in item["error"]
    with connect(config.catalog_path) as db:
        db.execute("UPDATE intakes SET status='parsing'")
    with FileLock(str(config.catalog_path) + ".lock"):
        assert client.get(URL).json()["items"][0]["status"] == "parsing"
        assert upload(client, pdf).status_code == 409
    assert client.get(URL).json()["items"][0]["status"] == "failed"
    assert client.post(url + "/retry").status_code == 202
    assert client.get(url).json()["status"] == "review"


@pytest.mark.parametrize("status", [404, 410, 403, 429, 503])
def test_batch_retry_only_reuploads_after_missing_batch(tmp_path, pdf, monkeypatch, status):
    calls, saved = [], ["old"]

    def handle(request):
        calls.append(request.method)
        if len(calls) == 1:
            return httpx.Response(status)
        if request.method == "POST":
            data = dict(batch_id="new", file_urls=["https://files.example/upload"])
        elif request.method == "PUT":
            assert request.content == pdf
            return httpx.Response(200)
        elif request.url.host == "mineru.net":
            assert request.url.path.endswith("/" + saved[-1])
            data = dict(extract_result=[dict(state="done", full_zip_url="https://files.example/result")])
        else:
            return httpx.Response(200, content=archive())
        return httpx.Response(200, json={"code": 0, "data": data})

    client_type = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kw: client_type(transport=httpx.MockTransport(handle), **kw))
    (tmp_path / "paper.pdf").write_bytes(pdf)
    settings = intake_mineru.MinerUSettings(_env_file=None, api_token="fake")
    with pytest.raises(intake_mineru.ParseError):
        intake_mineru.fetch_archive(settings, tmp_path, saved[-1], saved.append)
    assert calls == ["GET"]
    intake_mineru.fetch_archive(settings, tmp_path, saved[-1], saved.append)
    if status in (404, 410):
        assert saved == ["old", None, "new"]
        assert calls == ["GET", "POST", "PUT", "GET", "GET"]
    else:
        assert saved == ["old"]
        assert calls == ["GET", "GET", "GET"]


def test_mineru_protocol_and_resume(tmp_path, pdf, monkeypatch):
    calls = []
    batch_ids = []
    def handle(request):
        calls.append(request.method)
        if request.url.host == "mineru.net":
            assert request.headers["Authorization"] == "Bearer fake"
            if request.method == "POST":
                data = dict(batch_id="b", file_urls=["https://files.example/upload"])
            else:
                data = dict(extract_result=[dict(state="done", full_zip_url="https://files.example/result")])
            return httpx.Response(200, json={"code": 0, "data": data})
        assert "Authorization" not in request.headers
        if request.method == "PUT":
            assert request.content == pdf
            return httpx.Response(200)
        return httpx.Response(200, content=archive())

    client_type = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kw: client_type(transport=httpx.MockTransport(handle), **kw))
    (tmp_path / "paper.pdf").write_bytes(pdf)
    for batch in [None, "b"]:
        intake_mineru.fetch_archive(intake_mineru.MinerUSettings(_env_file=None, api_token="fake"),
                                    tmp_path, batch, batch_ids.append)
    assert calls == ["POST", "PUT", "GET", "GET", "GET", "GET"] and batch_ids == ["b"]
    assert intake_mineru.propose(tmp_path / "mineru-result.zip", 1)["year"] == 2023
    with pytest.raises(intake_mineru.ParseError):
        intake_mineru.propose(BytesIO(archive(2)), 1)


def fake_build(job):
    source, output, folder = map(Path, (job["source"], job["output"], job["folder"]))
    shutil.copytree(source, output)
    digest = folder.name
    did = "doc_" + digest[:16]
    path = "papers/" + digest + ".pdf"
    (output / "papers").mkdir(exist_ok=True)
    shutil.copyfile(folder / "paper.pdf", output / path)
    with closing(sqlite3.connect(output / "metadata.sqlite3")) as db, db:
        db.execute("INSERT INTO documents(id,filename,file_hash,file_path,page_count,chunk_count) VALUES(?,?,?,?,1,1)",
                   (did, job["filename"], digest, path))
        db.execute("INSERT INTO chunks(document_id) VALUES (?)", (did,))
    (output / "verified.json").write_text(json.dumps(dict(sha256=digest, chunks=1, rows=0, images=0, warnings=0)))


@pytest.fixture
def publishable(config, client, pdf):
    url = URL + "/" + upload(client, pdf).json()["id"]
    assert client.post(url + "/index").status_code == 409
    assert client.post(url + "/confirm", json=FIELDS).status_code == 200
    assert client.post(url + "/index").status_code == 409
    (config.library_root / "structure.json").write_text("{}")
    with sqlite3.connect(config.library_root / "metadata.sqlite3") as db:
        db.execute("ALTER TABLE documents ADD COLUMN file_path TEXT")
    return url


def test_publish_version_chain_pin_and_rollback(publishable, config, client, pdf, monkeypatch):
    docs = "/api/v1/literature/documents"
    before = client.get(docs).json()["documents"]
    baseline = config.library_root / "metadata.sqlite3"
    original = baseline.read_bytes()
    monkeypatch.setattr(paper_index, "run_worker", fake_build)
    with paper_index.lock_for(config):
        assert client.post(publishable + "/index").status_code == 409
    first = client.post(publishable + "/index")
    assert first.status_code == 202
    v1 = first.json()["version"]
    assert client.post(publishable + "/index").status_code == 409
    assert client.get(publishable).json()["status"] == "indexed"
    assert client.get(URL).json()["items"][0]["summary"]["chunks"] == 1
    assert len(client.get(docs).json()["documents"]) == len(before) + 1
    health_url = "/api/v1/literature/discovery/health"
    health = client.get(health_url).json()
    assert health["status"] == "ok" and health["version"] == v1
    assert health["active_papers"] == health["indexed_papers"] == len(before) + 1
    pinned = paper_index.snapshot(config, v1)
    assert any(p["title"] == FIELDS["title"] for p in load_paper_directory(pinned.library_root, config.catalog_path))
    other = URL + "/" + upload(client, pdf + b"\n%other").json()["id"]
    assert client.post(other + "/confirm", json=FIELDS).status_code == 200
    v2 = client.post(other + "/index").json()["version"]
    assert len(client.get(docs).json()["documents"]) == len(before) + 2
    assert len(literature.documents(pinned)) == len(before) + 1
    assert paper_index.snapshot(config, "") == config
    with pytest.raises(ValueError):
        paper_index.rollback(config, v1)
    assert paper_index.rollback(config, v2) == v1
    assert paper_index.rollback(config, v1) == ""
    assert client.get(publishable).json()["status"] == "confirmed"
    assert client.get(docs).json()["documents"] == before
    assert client.get(health_url).json()["version"] == ""
    assert client.get(docs + "/doc_" + sha256(pdf).hexdigest()[:16] + "/pdf").content == pdf
    assert baseline.read_bytes() == original


@pytest.mark.parametrize("broken", ["provider", "hash", "contents"])
def test_failed_publication_preserves_previous_version_and_retries(publishable, config, client, monkeypatch, broken):
    def fail(job):
        fake_build(job)
        path = Path(job["output"])
        observed.append(client.get(URL).json()["items"][0]["status"])
        if broken == "provider":
            raise RuntimeError("secret provider detail")
        if broken == "hash":
            (path / "verified.json").write_text('{"chunks": 1, "sha256": "bad"}')
        else:
            with sqlite3.connect(path / "metadata.sqlite3") as db:
                db.execute("DELETE FROM chunks")

    observed = []
    monkeypatch.setattr(paper_index, "run_worker", fail)
    first = client.post(publishable + "/index")
    assert first.status_code == 202 and observed == ["indexing"]
    assert paper_index.current(config) == ""
    item = client.get(URL).json()["items"][0]
    assert item["status"] == "index_failed" and "secret" not in item["error"]
    monkeypatch.setattr(paper_index, "run_worker", fake_build)
    second = client.post(publishable + "/index")
    assert first.json()["version"] != second.json()["version"] == paper_index.current(config)


def test_interrupted_index_recovery_requires_released_lock(publishable, client, config):
    abandoned = "f" * 32
    abandoned_dir = paper_index.folder(config, abandoned)
    (abandoned_dir / "library").mkdir(parents=True)
    (abandoned_dir / "progress.json").write_text('{"stage":"text","done":1,"total":2}')
    with connect(config.catalog_path) as db:
        db.execute("INSERT INTO index_builds(version,base,parent,pdf_sha256,status) VALUES(?,?,?,?,?)",
                   (abandoned, str(config.library_root), "", publishable.split("/")[-1], "building"))
    with paper_index.lock_for(config):
        assert client.get(publishable).json()["status"] == "indexing"
        assert abandoned_dir.exists()
    assert client.get(publishable).json()["status"] == "index_failed"
    assert not abandoned_dir.exists()
    assert paper_index.current(config) == ""


def test_failed_build_removes_entire_version_folder_and_maps_config_stage(publishable, config, client, monkeypatch):
    versions_seen = []

    def fail_config(job):
        version_dir = Path(job["output"]).parent
        versions_seen.append(version_dir)
        version_dir.mkdir(parents=True, exist_ok=True)
        (version_dir / "progress.json").write_text(json.dumps({"stage": "config", "done": 0, "total": 0}))
        (Path(job["output"])).mkdir(parents=True, exist_ok=True)
        raise RuntimeError("Worker failed")

    monkeypatch.setattr(paper_index, "run_worker", fail_config)
    resp = client.post(publishable + "/index")
    assert resp.status_code == 202
    assert len(versions_seen) == 1 and not versions_seen[0].exists()
    item = client.get(URL).json()["items"][0]
    assert item["status"] == "index_failed"
    assert "向量服务配置" in item["error"]


def test_records_and_detail_stay_consistent_across_concurrent_publish(publishable, config, client, monkeypatch):
    digest = publishable.split("/")[-1]
    version = "a" * 32
    job = dict(
        source=str(config.library_root),
        output=str(paper_index.folder(config, version) / "library"),
        folder=str(config.catalog_path.parent / digest),
        filename="article.pdf",
        pages=1,
    )
    fake_build(job)
    with connect(config.catalog_path) as db:
        db.execute(
            "INSERT INTO index_builds(version,base,parent,pdf_sha256,status) VALUES(?,?,?,?,?)",
            (version, str(config.library_root), "", digest, "building"),
        )

    original_recover = paper_index.recover_interrupted
    flipped = False

    def publish_right_after_recover(cfg):
        nonlocal flipped
        original_recover(cfg)
        if not flipped:
            flipped = True
            with connect(cfg.catalog_path) as db:
                db.execute(
                    "UPDATE index_builds SET status='published',summary=? WHERE version=?",
                    (json.dumps({"sha256": digest, "chunks": 1, "rows": 0, "images": 0, "warnings": 0}), version),
                )

    monkeypatch.setattr(paper_index, "recover_interrupted", publish_right_after_recover)
    with paper_index.lock_for(config):
        listing = client.get(URL).json()
    assert listing["version"] == version
    assert listing["items"][0]["status"] == "indexed"
    assert listing["items"][0]["summary"]["chunks"] == 1
    assert any(doc["id"] == "doc_" + digest[:16] for doc in listing["indexed"])
    assert client.get(publishable).json()["status"] == "indexed"


def test_index_subprocess_env_filters_secrets_and_close_workers_terminates(tmp_path, monkeypatch):
    monkeypatch.setenv("PGPASSWORD", "db-secret")
    monkeypatch.setenv("MINERU_API_TOKEN", "mineru-secret")
    monkeypatch.setenv("FIBERSCOPE_EVALUATION_TOKEN", "eval-secret")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "lf-secret")
    monkeypatch.setenv("UNRELATED_SECRET", "other-secret")
    monkeypatch.setenv("RAG_EMBEDDING_API_KEY", "qwen-key")

    env = paper_index.index_subprocess_env()
    assert env["RAG_EMBEDDING_API_KEY"] == "qwen-key"
    assert env["ANONYMIZED_TELEMETRY"] == "False"
    for forbidden in ("PGPASSWORD", "MINERU_API_TOKEN", "FIBERSCOPE_EVALUATION_TOKEN",
                      "LANGFUSE_SECRET_KEY", "UNRELATED_SECRET"):
        assert forbidden not in env

    catalog = tmp_path / "catalog.sqlite3"
    sleeper = tmp_path / "scripts" / "build_paper_index.py"
    sleeper.parent.mkdir(parents=True)
    sleeper.write_text("import sys, time\nsys.stdin.read()\ntime.sleep(30)\n", encoding="utf-8")
    monkeypatch.setattr(paper_index, "ROOT", tmp_path)

    job = dict(
        source=str(tmp_path / "src"),
        output=str(tmp_path / "versions" / ("b" * 32) / "library"),
        folder=str(tmp_path / ("c" * 64)),
        filename="article.pdf",
        pages=1,
    )
    errors = []

    def target():
        try:
            paper_index.run_worker(job)
        except Exception as exc:
            errors.append(exc)

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        with paper_index._WORKERS_LOCK:
            if paper_index._ACTIVE_WORKERS:
                break
        time.sleep(0.05)
    assert paper_index._ACTIVE_WORKERS

    started = time.monotonic()
    paper_index.close_workers(catalog)
    thread.join(timeout=5.0)
    assert not thread.is_alive()
    assert time.monotonic() - started < 5.0
    assert errors and isinstance(errors[0], RuntimeError)
    with paper_index._WORKERS_LOCK:
        assert not paper_index._ACTIVE_WORKERS


def test_historical_citation_location_and_pdf_survive_rollback_and_disable(config, pdf, monkeypatch):
    def offline(settings, folder, batch, save):
        (folder / "mineru-result.zip").write_bytes(archive())

    monkeypatch.setattr(paper_intake, "fetch_archive", offline)
    monkeypatch.setattr(paper_index, "run_worker", fake_build)
    (config.library_root / "structure.json").write_text("{}")
    with sqlite3.connect(config.library_root / "metadata.sqlite3") as db:
        db.execute("ALTER TABLE documents ADD COLUMN file_path TEXT")

    app = FastAPI()
    app.include_router(literature.router(config))
    with TestClient(app) as client:
        publishable = URL + "/" + upload(client, pdf).json()["id"]
        assert client.post(publishable + "/confirm", json=FIELDS).status_code == 200
        v1 = client.post(publishable + "/index").json()["version"]
        digest = publishable.split("/")[-1]
        did = "doc_" + digest[:16]

        def fake_answer(pinned, question):
            assert pinned.library_root == paper_index.snapshot(config, v1).library_root
            return {
                "status": "answered",
                "answer": "根据新发布论文 [1]。",
                "citations": [{
                    "ref": "[1]",
                    "kind": "source_text",
                    "document_id": did,
                    "filename": "article.pdf",
                    "page_start": 1,
                    "page_end": 1,
                    "excerpt": "Paper title",
                }],
                "latency_ms": 10,
                "reason_code": None,
                "configuration": {"pipeline_version": "test"},
            }

        monkeypatch.setattr(literature, "run_answer", fake_answer)
        ask = client.post(
            "/api/v1/literature/ask",
            json={"question": "新论文写了什么？", "request_id": "11111111-1111-4111-8111-111111111111"},
        )
        assert ask.status_code in (200, 202)
        record_id = ask.json()["id"]
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            detail = client.get(f"/api/v1/literature/history/{record_id}").json()
            if detail["status"] != "processing":
                break
            time.sleep(0.05)
        assert detail["status"] == "answered"
        assert detail["configuration"]["paper_index_version"] == v1

        assert paper_index.rollback(config, v1) == ""
        loc = client.get(f"/api/v1/literature/history/{record_id}/citations/1/location")
        assert loc.status_code == 200 and loc.json()["document_id"] == did
        pdf_resp = client.get(f"/api/v1/literature/documents/{did}/pdf")
        assert pdf_resp.status_code == 200 and pdf_resp.content == pdf

    # After server restart with intake disabled, historical citation location and PDF stay readable together.
    disabled_config = config.model_copy(update={"intake_enabled": False})
    disabled_app = FastAPI()
    disabled_app.include_router(literature.router(disabled_config))
    with TestClient(disabled_app) as disabled_client:
        docs_resp = disabled_client.get("/api/v1/literature/documents").json()
        assert docs_resp["intake_enabled"] is False
        assert all(d["id"] != did for d in docs_resp["documents"])
        loc_disabled = disabled_client.get(f"/api/v1/literature/history/{record_id}/citations/1/location")
        assert loc_disabled.status_code == 200 and loc_disabled.json()["document_id"] == did
        pdf_disabled = disabled_client.get(f"/api/v1/literature/documents/{did}/pdf")
        assert pdf_disabled.status_code == 200 and pdf_disabled.content == pdf

    # A Stage-1 catalog.sqlite3 without index_builds must not break PDF lookup when intake is disabled.
    with connect(config.catalog_path) as db:
        db.execute("DROP TABLE index_builds")
    first_baseline = next(iter(legacy_identities()))
    (config.library_root / "papers").mkdir(exist_ok=True)
    (config.library_root / "papers" / f"{first_baseline}.pdf").write_bytes(pdf)
    with sqlite3.connect(config.library_root / "metadata.sqlite3") as db:
        db.execute("UPDATE documents SET file_path=? WHERE id=?", (f"papers/{first_baseline}.pdf", first_baseline))
    assert paper_index.original_pdf(disabled_config, first_baseline) is None
    with TestClient(disabled_app) as disabled_client:
        baseline_pdf = disabled_client.get(f"/api/v1/literature/documents/{first_baseline}/pdf")
        assert baseline_pdf.status_code == 200 and baseline_pdf.content == pdf


def test_cached_batch_reuses_recovers_corrupt_and_rejects_invalid_embeddings(tmp_path):
    import build_paper_index

    identity = dict(provider="dashscope", model="qwen3-vl-embedding", dimensions=2)
    calls = []

    class FakeEmbedder:
        def __init__(self, response):
            self.response = response

        def embed_documents(self, values):
            calls.append(list(values))
            return self.response(values)

        def embed_images(self, values):
            calls.append([Path(v).name for v in values])
            return self.response(values)

    cache = tmp_path / "embedding-cache"
    good = FakeEmbedder(lambda vals: [[0.5, -0.5] for _ in vals])
    first = build_paper_index.cached_batch(cache, "text", ["alpha", "beta"], identity, good)
    second = build_paper_index.cached_batch(cache, "text", ["alpha", "beta"], identity, good)
    assert first == second == [[0.5, -0.5], [0.5, -0.5]]
    assert len(calls) == 1

    # Corrupt cache files (invalid JSON, wrong schema, wrong dimensions) must be discarded and recomputed.
    cache_file, = cache.glob("*.json")
    for payload in ("{broken", json.dumps({}), json.dumps({"vectors": [[1.0]]})):
        cache_file.write_text(payload, encoding="utf-8")
        recomputed = build_paper_index.cached_batch(cache, "text", ["alpha", "beta"], identity, good)
        assert recomputed == [[0.5, -0.5], [0.5, -0.5]]
    assert len(calls) == 4

    # Invalid fresh embedder outputs must raise without writing to cache.
    bad_cache = tmp_path / "bad-cache"
    for bad_vectors in ([[0.0, 0.0]], [[math.nan, 1.0]], [[1.0, 2.0, 3.0]]):
        bad = FakeEmbedder(lambda _vals, out=bad_vectors: out)
        with pytest.raises(ValueError, match="Invalid embedding batch"):
            build_paper_index.cached_batch(bad_cache, "text", ["gamma"], identity, bad)
        assert not list(bad_cache.glob("*.json"))


def test_rollback_cli_script(publishable, config, client, monkeypatch, capsys):
    import rollback_paper_index

    monkeypatch.setattr(paper_index, "run_worker", fake_build)
    v1 = client.post(publishable + "/index").json()["version"]
    monkeypatch.setattr(rollback_paper_index, "LiteratureSettings", lambda: config)

    monkeypatch.setattr(sys, "argv", ["rollback_paper_index.py"])
    rollback_paper_index.main()
    assert capsys.readouterr().out.strip() == v1

    monkeypatch.setattr(sys, "argv", ["rollback_paper_index.py", "--expect", "0" * 32])
    with pytest.raises(SystemExit) as exc:
        rollback_paper_index.main()
    assert exc.value.code == 2

    monkeypatch.setattr(sys, "argv", ["rollback_paper_index.py", "--expect", v1])
    rollback_paper_index.main()
    assert capsys.readouterr().out.strip() == "baseline"
    assert paper_index.current(config) == ""


def test_prepare_delta_crops_valid_image_and_uses_unique_atomic_save(tmp_path, pdf):
    import import_paper_collection
    from literature_rag.adapters.sqlite.metadata_store import SqliteMetadataStore
    from literature_rag.config import Settings

    source = tmp_path / "source"
    output = tmp_path / "output"
    for d in ("papers", "imports", "visual-assets"):
        (output / d).mkdir(parents=True)
    source.mkdir()
    SqliteMetadataStore(output / "metadata.sqlite3").initialize()
    for name, payload in (
        ("structure.json", {"mapping": {}, "sections": []}),
        ("table-retrieval.json", {"rows": [], "parent_text_sha256": {}, "links": []}),
        ("visual-retrieval.json", {"assets": [], "parent_text_sha256": {}, "source_regions": {}}),
        ("source-pages.json", []),
    ):
        (output / name).write_text(json.dumps(payload), encoding="utf-8")

    pdf_path = tmp_path / "paper.pdf"
    pdf_path.write_bytes(pdf)
    blocks = [
        {"type": "text", "text": "Introduction", "text_level": 1, "page_idx": 0, "bbox": [10, 10, 200, 40]},
        {"type": "text", "text": "Figure 1 shows pulp refining results.", "page_idx": 0, "bbox": [10, 50, 400, 90]},
        {"type": "image", "image_caption": ["Figure 1. Pulp refining trend"], "page_idx": 0, "bbox": [10, 100, 300, 300]},
    ]
    settings = Settings(_env_file=None, embedding_model="qwen3-vl-embedding")
    import_paper_collection.prepare_delta(
        source, output, settings, [(pdf_path, "paper.pdf", blocks, "a" * 64)]
    )
    plan = json.loads((output / "import-plan.json").read_text(encoding="utf-8"))
    assert len(plan["documents"]) == 1 and plan["documents"][0]["chunks"] >= 1
    assert len(plan["asset_ids"]) == 1
    assert not list(output.glob("*.tmp"))

    # Malformed block bboxes are rejected explicitly during organization rather than silently corrupted.
    bad_blocks = [
        {"type": "text", "text": "Introduction", "text_level": 1, "page_idx": 0, "bbox": [10, 10, 200, 40]},
        {"type": "image", "image_caption": ["Figure 2"], "page_idx": 0},
    ]
    pdf_path2 = tmp_path / "paper2.pdf"
    pdf_path2.write_bytes(pdf + b"\n%second")
    with pytest.raises(ValueError, match="Invalid normalized native bbox"):
        import_paper_collection.prepare_delta(
            source, output, settings, [(pdf_path2, "paper2.pdf", bad_blocks, "b" * 64)]
        )
