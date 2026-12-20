from hashlib import sha256
from io import BytesIO
import json
import sqlite3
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
            db.execute("INSERT INTO chunks VALUES (?)", (did,))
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
    with sqlite3.connect(output / "metadata.sqlite3") as db:
        db.execute("INSERT INTO documents(id,filename,file_hash,file_path,page_count,chunk_count) VALUES(?,?,?,?,1,1)",
                   (did, job["filename"], digest, path))
        db.execute("INSERT INTO chunks VALUES (?)", (did,))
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
    with connect(config.catalog_path) as db:
        db.execute("INSERT INTO index_builds(version,base,parent,pdf_sha256,status) VALUES(?,?,?,?,?)",
                   ("f"*32, str(config.library_root), "", publishable.split("/")[-1], "building"))
    with paper_index.lock_for(config):
        assert client.get(publishable).json()["status"] == "indexing"
    assert client.get(publishable).json()["status"] == "index_failed"
    assert paper_index.current(config) == ""
