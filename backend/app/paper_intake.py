"""Shared PDF intake, deliberately separate from publishing an index."""
from contextlib import asynccontextmanager
from datetime import date
from hashlib import sha256
import json
import logging
from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse
from filelock import FileLock, Timeout
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from starlette.concurrency import run_in_threadpool

from literature_rag.application.paper_catalog import active_papers, connect, initialize, verified_identities
from . import paper_index
from .intake_mineru import MinerUSettings, ParseError, fetch_archive, propose

logger = logging.getLogger(__name__)
Digest = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]


class Confirmation(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    title: str = Field(min_length=1, max_length=1000)
    authors: list[Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]] = Field(
        min_length=1, max_length=200)
    year: int = Field(ge=1500, le=date.today().year + 1, strict=True)
    doi: str = Field(default="", max_length=255, pattern=r"^(?:10\.\d{4,9}/\S+)?$")
    abstract: str = Field(default="", max_length=8000)


def page_count(payload):
    # Optional parsing dependency, loaded only on upload.
    try:
        import pymupdf
    except ImportError:
        raise HTTPException(503, "请安装文献解析依赖 PyMuPDF。") from None
    try:
        with pymupdf.open(stream=payload, filetype="pdf") as pdf:
            if pdf.is_pdf and not pdf.needs_pass and 1 <= len(pdf) <= 200:
                return len(pdf)
    except (ValueError, RuntimeError):
        pass
    raise HTTPException(422, "请选择可打开、未加密且不超过 200 页的 PDF。")


def parse(path, settings, digest, lock):
    def save_batch(value):
        with connect(path) as db:
            db.execute("UPDATE intakes SET batch_id=? WHERE pdf_sha256=?", (value, digest))

    try:
        folder = path.parent / digest
        with connect(path) as db:
            item = db.execute("SELECT * FROM intakes WHERE pdf_sha256=?", (digest,)).fetchone()
        try:
            fetch_archive(settings, folder, item["batch_id"], save_batch)
            proposal = propose(folder / "mineru-result.zip", item["pages"])
        except Exception as exc:
            # Provider exceptions can include signed URLs and credentials.
            logger.warning("PDF intake %s failed (%s)", digest[:16], type(exc).__name__)
            message = str(exc) if isinstance(exc, ParseError) else "解析服务或结果读取异常，请稍后重试。"
            with connect(path) as db:
                db.execute("""UPDATE intakes SET status='failed',error=?,updated_at=CURRENT_TIMESTAMP
                              WHERE pdf_sha256=?""", (message, digest))
        else:
            with connect(path) as db:
                db.execute("""UPDATE intakes SET status='review',proposal=?,updated_at=CURRENT_TIMESTAMP
                              WHERE pdf_sha256=?""", (json.dumps(proposal, ensure_ascii=False), digest))
    finally:
        lock.release()


def begin(path, settings, tasks, digest, *, upload=None):
    # One parser per installation. A new lock instance avoids reentrancy across requests.
    lock = FileLock(str(path) + ".lock", thread_local=False)
    try:
        lock.acquire(timeout=0)
    except Timeout:
        raise HTTPException(409, "已有论文正在解析，请完成后再试。") from None
    try:
        with connect(path) as db:
            row = db.execute("SELECT status FROM intakes WHERE pdf_sha256=?", (digest,)).fetchone()
            if upload:
                if row:
                    raise HTTPException(409, "这份 PDF 已上传，请打开已有记录。")
                filename, payload = upload
                pages = page_count(payload)
                folder = path.parent / digest
                folder.mkdir(exist_ok=True)
                (folder / "paper.pdf").write_bytes(payload)
                db.execute("INSERT INTO intakes(pdf_sha256,filename,pages,status) VALUES(?,?,?,'parsing')",
                           (digest, filename, pages))
            else:
                if not row or row["status"] != "failed":
                    raise HTTPException(409, "只有解析失败的任务可以重试。")
                db.execute("""UPDATE intakes SET status='parsing',error=NULL,updated_at=CURRENT_TIMESTAMP
                              WHERE pdf_sha256=?""", (digest,))
        tasks.add_task(parse, path, settings, digest, lock)
    except BaseException:
        lock.release()
        raise
    return {"id": digest, "status": "parsing"}


def router(config, check_origin):
    path = config.catalog_path
    settings = MinerUSettings()

    def intake_request(request: Request, response: Response):
        check_origin(request)
        response.headers["Cache-Control"] = "no-store"

    @asynccontextmanager
    async def lifespan(_):
        await run_in_threadpool(initialize, path, config.library_root)
        try:
            yield
        finally:
            await run_in_threadpool(paper_index.close_workers, path)

    routes = APIRouter(prefix="/intake", dependencies=[Depends(intake_request)], lifespan=lifespan)

    @routes.get("")
    def records():
        # A process that died while parsing has released the OS lock.
        try:
            with FileLock(str(path) + ".lock", timeout=0), connect(path) as db:
                db.execute("""UPDATE intakes SET status='failed',error='解析中断，请重试。'
                              WHERE status='parsing'""")
        except Timeout:
            pass
        version, active, latest = paper_index.load_state(config)
        identities = verified_identities(path, active)
        indexed = [dict(id=did, filename=name, **identities.get(did, {})) for did, name, _ in active]
        with connect(path) as db:
            items = [dict(row) for row in db.execute("""
                SELECT pdf_sha256 AS id,filename,pages,status,error,updated_at
                FROM intakes ORDER BY updated_at DESC, rowid DESC""")]
        paper_index.annotate(config, items, active, latest=latest)
        return dict(parser_ready=settings.ready, indexed=indexed, items=items, version=version)

    @routes.post("", status_code=202)
    async def submit(request: Request, tasks: BackgroundTasks, filename: str = Query(min_length=1, max_length=200)):
        if not settings.ready:
            raise HTTPException(503, "请先配置 MinerU 解析服务。")
        if (request.headers.get("content-type", "").split(";")[0].lower() != "application/pdf"
                or not filename.lower().endswith(".pdf")):
            raise HTTPException(415, "仅接受 PDF。")
        payload = bytearray()
        async for chunk in request.stream():
            if len(payload) + len(chunk) > 25 * 1024 * 1024:
                raise HTTPException(413, "PDF 不能超过 25 MB。")
            payload.extend(chunk)
        if not payload.startswith(b"%PDF-"):
            raise HTTPException(422, "PDF 文件头无效。")
        digest = sha256(payload).hexdigest()
        if any(digest == h for _, _, h in active_papers(paper_index.snapshot(config).library_root)):
            raise HTTPException(409, "这份 PDF 已在问答库中。")
        name = filename.replace("\\", "/").split("/")[-1]
        return await run_in_threadpool(begin, path, settings, tasks, digest, upload=(name, payload))

    @routes.post("/{digest}/index", status_code=202)
    def build_index(digest: Digest, tasks: BackgroundTasks):
        return paper_index.start(config, tasks, digest)

    @routes.post("/{digest}/retry", status_code=202)
    def retry(digest: Digest, tasks: BackgroundTasks):
        if not settings.ready:
            raise HTTPException(503, "请先配置 MinerU 解析服务。")
        return begin(path, settings, tasks, digest)

    @routes.get("/{digest}")
    def detail(digest: Digest):
        with connect(path) as db:
            row = db.execute("SELECT proposal,status FROM intakes WHERE pdf_sha256=?", (digest,)).fetchone()
            if not row:
                raise HTTPException(404, "未找到导入记录。")
            data = json.loads(row["proposal"] or "{}")
            if row["status"] == "confirmed":
                confirmed = db.execute("""SELECT title,authors,year,doi,abstract FROM identities
                    WHERE document_id=? AND pdf_sha256=?""", ("doc_" + digest[:16], digest)).fetchone()
                data.update(confirmed)
                data["authors"] = json.loads(confirmed["authors"])
        result = dict(id=digest, status=row["status"], **data)
        if row["status"] == "confirmed":
            _, active, latest = paper_index.load_state(config)
            paper_index.annotate(config, [result], active, latest=latest)
        return result

    @routes.get("/{digest}/pdf")
    def pdf(digest: Digest):
        file = path.parent / digest / "paper.pdf"
        if not file.is_file():
            raise HTTPException(404, "找不到原始 PDF。")
        return FileResponse(file, media_type="application/pdf", filename="paper.pdf",
                            headers={"Cache-Control": "no-store"})

    @routes.post("/{digest}/confirm")
    def confirm(digest: Digest, data: Confirmation):
        with connect(path) as db:
            changed = db.execute("""UPDATE intakes SET status='confirmed',updated_at=CURRENT_TIMESTAMP
                                     WHERE pdf_sha256=? AND status='review'""", (digest,))
            if not changed.rowcount:
                raise HTTPException(409, "任务不在待确认状态，请刷新记录。")
            label = data.authors[0] + ("等" if len(data.authors) > 1 else "") + f"（{data.year}）"
            db.execute("""INSERT INTO identities(document_id,pdf_sha256,title,authors,year,label,provenance,doi,abstract)
                          VALUES(?,?,?,?,?,?,?,?,?)""",
                       ("doc_" + digest[:16], digest, data.title, json.dumps(data.authors), data.year,
                        label, json.dumps({"method": "manually_verified", "source": "paper_intake"}),
                        data.doi, data.abstract))
        return {"status": "confirmed"}

    return routes
