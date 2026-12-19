from hashlib import sha256
from io import BytesIO
import json
import sqlite3
from zipfile import ZipFile

from fastapi import FastAPI
from fastapi.testclient import TestClient
from filelock import FileLock
import httpx
from pypdf import PdfWriter
import pytest

from app import intake_mineru, literature, paper_intake
from literature_rag.application.paper_catalog import connect, initialize, legacy_identities
from literature_rag.application.paper_directory import load_paper_directory

URL = "/api/v1/literature/intake"
AUTH = {"Authorization": "Bearer local-test"}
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
    return literature.LiteratureSettings(_env_file=None, enabled=True, intake_token="local-test",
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
                       headers={**AUTH, "Content-Type": "application/pdf"})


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
    config.intake_token = ""
    app = FastAPI()
    app.include_router(literature.router(config))
    with TestClient(app) as client:
        assert client.get(URL).status_code == 404
        assert not config.catalog_path.exists()


def test_private_upload_and_pdf_validation(client, config, pdf):
    assert client.get(URL).status_code == 401
    assert client.get(URL + "/" + "a" * 64 + "/pdf").status_code == 401
    assert client.get(URL, headers={**AUTH, "origin": "https://example.org"}).status_code == 403
    assert upload(client, b"invalid").status_code == 422
    assert upload(client, b"%PDF-broken").status_code == 422
    assert client.get(URL + "/invalid/pdf", headers=AUTH).status_code == 422
    with sqlite3.connect(config.library_root / "metadata.sqlite3") as db:
        db.execute("UPDATE documents SET file_hash=?", (sha256(pdf).hexdigest(),))
    assert upload(client, pdf).status_code == 409
    assert not client.get(URL, headers=AUTH).json()["items"]


def test_upload_review_and_confirm_do_not_publish(config, client, pdf):
    original = load_paper_directory(config.library_root)
    result = upload(client, pdf)
    assert result.status_code == 202
    url = URL + "/" + result.json()["id"]
    assert upload(client, pdf).status_code == 409
    assert client.get(url + "/pdf", headers=AUTH).content == pdf
    data = client.get(url, headers=AUTH).json()
    assert (data["year"], data["doi"], data["tables"], data["images"]) == (2023, FIELDS["doi"], 1, 1)
    assert data["authors"] == ["Alice A", "Soffia B"] and data["abstract"] == "Research"
    assert data["status"] == "review"
    for invalid in ({"year": None}, {"authors": ["  "]}, {"title": ""}, {"extra": "not allowed"}):
        assert client.post(url + "/confirm", headers=AUTH, json={**FIELDS, **invalid}).status_code == 422
    assert client.post(url + "/confirm", json=FIELDS, headers=AUTH).status_code == 200
    assert client.post(url + "/confirm", json=FIELDS, headers=AUTH).status_code == 409
    assert client.post(url + "/retry", headers=AUTH).status_code == 409
    confirmed = client.get(url, headers=AUTH).json()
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
    item = client.get(URL, headers=AUTH).json()["items"][0]
    assert item["status"] == "failed" and "secret" not in item["error"]
    with connect(config.catalog_path) as db:
        db.execute("UPDATE intakes SET status='parsing'")
    with FileLock(str(config.catalog_path) + ".lock"):
        assert client.get(URL, headers=AUTH).json()["items"][0]["status"] == "parsing"
        assert upload(client, pdf).status_code == 409
    assert client.get(URL, headers=AUTH).json()["items"][0]["status"] == "failed"
    assert client.post(url + "/retry", headers=AUTH).status_code == 202
    assert client.get(url, headers=AUTH).json()["status"] == "review"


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
