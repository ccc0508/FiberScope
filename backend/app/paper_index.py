"""Versioned publication for web QA. Benchmark settings keep their original library."""
import json
import logging
from pathlib import Path
import re
import shutil
import subprocess
import sys
from uuid import uuid4

from fastapi import HTTPException
from filelock import FileLock, Timeout

from literature_rag.application.paper_catalog import active_papers, connect

ROOT = Path(__file__).resolve().parents[2]
logger = logging.getLogger(__name__)


def current(config):
    if not config.intake_enabled or not config.catalog_path.is_file():
        return ""
    with connect(config.catalog_path) as db:
        row = db.execute("""SELECT version FROM index_builds WHERE base=? AND status='published'
                            ORDER BY rowid DESC LIMIT 1""", (str(config.library_root),)).fetchone()
    return row[0] if row else ""


def folder(config, version):
    if not re.fullmatch("[a-f0-9]{32}", version):
        raise ValueError("Invalid index version")
    return config.catalog_path.parent / "versions" / version


def snapshot(config, version=None):
    if version is None:
        version = current(config)
    if not version:
        return config
    root = folder(config, version) / "library"
    if not (root / "verified.json").is_file():
        raise HTTPException(503, "文献索引快照不可用，请检查快照或回退版本。")
    return config.model_copy(update={"library_dir": root})


def for_document(config, document_id):
    """A rollback removes search visibility, not the original PDF behind older citations."""
    if config.intake_enabled and config.catalog_path.is_file():
        with connect(config.catalog_path) as db:
            row = db.execute("""SELECT version FROM index_builds WHERE base=?
                AND status IN ('published','rolled_back') AND 'doc_' || substr(pdf_sha256,1,16)=?
                ORDER BY rowid DESC LIMIT 1""", (str(config.library_root), document_id)).fetchone()
        if row:
            return snapshot(config, row[0])
    return snapshot(config)


def lock_for(config):
    return FileLock(str(config.catalog_path) + ".index.lock", thread_local=False, timeout=0)


def progress(config, version):
    try:
        return json.loads((folder(config, version) / "progress.json").read_text("utf8"))
    except (OSError, ValueError):
        return {}


def annotate(config, items, active):
    try:
        with lock_for(config), connect(config.catalog_path) as db:
            db.execute("""UPDATE index_builds SET status='failed',error='上次建索引中断，可重新尝试。'
                          WHERE status='building'""")
    except Timeout:
        pass
    with connect(config.catalog_path) as db:
        latest = {r["pdf_sha256"]: r for r in db.execute(
            "SELECT * FROM index_builds WHERE base=? ORDER BY rowid", (str(config.library_root),))}
    hashes = {digest for _, _, digest in active}
    for item in items:
        if item["status"] != "confirmed":
            continue
        job = latest.get(item["id"])
        if item["id"] in hashes:
            item["status"] = "indexed"
            if job and job["summary"]:
                item["summary"] = json.loads(job["summary"])
        elif job and job["status"] == "building":
            item.update(status="indexing", progress=progress(config, job["version"]))
        elif job and job["status"] == "failed":
            item.update(status="index_failed", error=job["error"])


def run_worker(job):
    result = subprocess.run(
        [sys.executable, "-I", "-X", "utf8", str(ROOT / "scripts/build_paper_index.py")],
        input=json.dumps(job).encode(), stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
        cwd=ROOT, timeout=1800,
    )
    if result.returncode:
        # Avoid logging provider payloads, file contents or secrets.
        last = result.stderr.decode("utf8", "replace").strip().splitlines()[-1:]
        kind = last[0].split(":")[0] if last else ""
        logger.warning("Index worker exit %s (%s)", result.returncode,
                       kind if re.fullmatch(r"[A-Za-z_.]{1,100}", kind) else "unknown")
        raise RuntimeError("Worker failed")


def publish(config, version, parent, job, lock):
    output = Path(job["output"])
    try:
        run_worker(job)
        summary = json.loads((output / "verified.json").read_text("utf8"))
        digest = Path(job["folder"]).name
        expected = set(active_papers(Path(job["source"])))
        expected.add(("doc_" + digest[:16], job["filename"], digest))
        if (summary["sha256"] != digest or summary["chunks"] < 1
                or set(active_papers(output)) != expected or current(config) != parent):
            raise ValueError("Unexpected contents or stale base")
        # A single committed row makes the already verified snapshot visible to new requests.
        with connect(config.catalog_path) as db:
            changed = db.execute("""UPDATE index_builds SET status='published',summary=?
                                    WHERE version=? AND status='building'""", (json.dumps(summary), version))
            if not changed.rowcount:
                raise RuntimeError("Build is no longer active")
    except Exception as exc:
        logger.warning("Index build %s failed (%s)", version, type(exc).__name__)
        stage = progress(config, version).get("stage", "")
        message = {
            "copy": "原索引复制或一致性检查失败，请检查存储空间和模型配置。",
            "organize": "切块或图表处理失败，请检查 PDF 和解析结果。",
            "verify": "新索引校验失败，原版本仍可用。",
        }.get(stage, "向量生成失败，请检查千问服务和额度后重试。" if stage in ("text", "rows", "images")
              else "建索引失败，请检查服务配置、原文与解析包。")
        with connect(config.catalog_path) as db:
            db.execute("""UPDATE index_builds SET status='failed',error=?
                          WHERE version=? AND status='building'""", (message, version))
        shutil.rmtree(output, ignore_errors=True)
    finally:
        lock.release()


def start(config, tasks, digest):
    lock = lock_for(config)
    try:
        lock.acquire()
    except Timeout:
        raise HTTPException(409, "已有论文正在建索引，请稍后再试。") from None
    try:
        parent = current(config)
        source = snapshot(config, parent).library_root
        for did, _, existing_hash in active_papers(source):
            if existing_hash == digest:
                raise HTTPException(409, "这篇论文已在问答库中。")
            if did == "doc_" + digest[:16]:
                raise HTTPException(409, "文献编号冲突，无法发布。")
        with connect(config.catalog_path) as db:
            item = db.execute("""SELECT filename,pages FROM intakes
                JOIN identities USING(pdf_sha256) WHERE pdf_sha256=? AND document_id=? AND status='confirmed'""",
                              (digest, "doc_" + digest[:16])).fetchone()
            if not item:
                raise HTTPException(409, "请先确认这篇论文的文献信息。")
            if not (source / "structure.json").is_file():
                raise HTTPException(409, "当前文献库缺少结构索引，无法增量发布。")
            version = uuid4().hex
            job = dict(source=str(source), output=str(folder(config, version) / "library"),
                       folder=str(config.catalog_path.parent / digest), **item)
            db.execute("""INSERT INTO index_builds(version,base,parent,pdf_sha256,status)
                          VALUES(?,?,?,?,'building')""", (version, str(config.library_root), parent, digest))
        tasks.add_task(publish, config, version, parent, job, lock)
    except BaseException:
        lock.release()
        raise
    return {"version": version, "status": "indexing"}


def rollback(config, expected):
    """Local operation only. Keep every snapshot for in-flight and historical questions."""
    with lock_for(config), connect(config.catalog_path) as db:
        if not expected or current(config) != expected:
            raise ValueError("Current version changed or already at baseline")
        parent = db.execute("SELECT parent FROM index_builds WHERE version=?", (expected,)).fetchone()[0]
        if not (snapshot(config, parent).library_root / "metadata.sqlite3").is_file():
            raise ValueError("Previous snapshot missing")
        db.execute("UPDATE index_builds SET status='rolled_back' WHERE version=?", (expected,))
        return parent
