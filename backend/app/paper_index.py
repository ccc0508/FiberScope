"""Versioned publication for web QA. Benchmark settings keep their original library."""
from contextlib import closing, contextmanager
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
from uuid import uuid4

from fastapi import HTTPException
from filelock import FileLock, Timeout

from literature_rag.application.paper_catalog import active_papers, connect
from .agent_answer import _reap_process, terminate_process_tree

ROOT = Path(__file__).resolve().parents[2]
logger = logging.getLogger(__name__)
_WORKER_ENV_ALLOWLIST = frozenset({
    "PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT",
    "TEMP", "TMP", "TMPDIR",
    "HOME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH",
    "LANG", "LC_ALL", "LC_CTYPE", "TZ",
    "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE", "OS",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE",
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY",
    "http_proxy", "https_proxy", "no_proxy", "all_proxy",
})
_WORKER_ENV_ALLOWLIST_UPPER = frozenset(k.upper() for k in _WORKER_ENV_ALLOWLIST)
_WORKER_ENV_PREFIXES = ("RAG_",)
_WORKERS_LOCK = threading.Lock()
_ACTIVE_WORKERS: dict[int, tuple[Path, subprocess.Popen]] = {}


def current(config):
    if not config.intake_enabled or not config.catalog_path.is_file():
        return ""
    with connect(config.catalog_path) as db:
        return _head(config, db)


def _head(config, db):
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


@contextmanager
def pin_submission(config):
    """Keep the catalog head fixed until the processing row is visible to retention."""
    if not config.intake_enabled:
        yield None
        return
    if not config.catalog_path.is_file():
        yield ""
        return
    with connect(config.catalog_path) as db:
        db.execute("BEGIN IMMEDIATE")
        yield _head(config, db)


def _original(config, digest):
    if not re.fullmatch(r"[a-f0-9]{64}", digest):
        raise ValueError("Invalid document digest")
    path = config.catalog_path.parent / digest / "paper.pdf"
    if path.resolve() != path:
        raise ValueError("Unexpected document path")
    with path.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
            raise ValueError("Original PDF checksum mismatch")
    return path


def original_pdf(config, document_id):
    """Serve the durable upload even after rollback, retirement or disabled intake, never unconfirmed PDFs."""
    if not config.catalog_path.is_file():
        return None
    try:
        with closing(sqlite3.connect(config.catalog_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
            db.row_factory = sqlite3.Row
            row = db.execute("""SELECT b.pdf_sha256, i.filename FROM index_builds b
                JOIN intakes i USING(pdf_sha256)
                WHERE b.base=? AND b.status IN ('published','rolled_back')
                  AND 'doc_' || substr(b.pdf_sha256,1,16)=? ORDER BY b.rowid DESC LIMIT 1""",
                             (str(config.library_root), document_id)).fetchone()
    except sqlite3.OperationalError as exc:
        if "no such table" not in str(exc).lower():
            raise
        return None
    if not row:
        return None
    try:
        return _original(config, row["pdf_sha256"]), row["filename"]
    except (ValueError, OSError):
        raise HTTPException(503, "论文原件缺失或校验失败，请检查上传文件。") from None


def lock_for(config):
    return FileLock(str(config.catalog_path) + ".index.lock", thread_local=False, timeout=0)


def progress(config, version):
    try:
        return json.loads((folder(config, version) / "progress.json").read_text("utf8"))
    except (OSError, ValueError):
        return {}


def recover_interrupted(config):
    if not config.catalog_path.is_file():
        return
    try:
        with lock_for(config):
            with connect(config.catalog_path) as db:
                abandoned = [
                    r[0]
                    for r in db.execute("SELECT version FROM index_builds WHERE status='building'").fetchall()
                ]
                if abandoned:
                    db.execute("""UPDATE index_builds SET status='failed',error='上次建索引中断，可重新尝试。'
                                  WHERE status='building'""")
            for version in abandoned:
                try:
                    shutil.rmtree(folder(config, version), ignore_errors=True)
                except ValueError:
                    pass
    except Timeout:
        pass


def load_state(config):
    """Recover crashed builds, then read active version and build statuses from one SQLite snapshot."""
    recover_interrupted(config)
    with connect(config.catalog_path) as db:
        rows = db.execute(
            "SELECT * FROM index_builds WHERE base=? ORDER BY rowid", (str(config.library_root),)
        ).fetchall()
    published = [r["version"] for r in rows if r["status"] == "published"]
    version = published[-1] if (config.intake_enabled and published) else ""
    latest = {r["pdf_sha256"]: r for r in rows}
    active = active_papers(snapshot(config, version).library_root)
    return version, active, latest


def annotate(config, items, active=None, *, latest=None):
    if latest is None:
        _, loaded_active, latest = load_state(config)
        if active is None:
            active = loaded_active
    elif active is None:
        active = active_papers(snapshot(config).library_root)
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


def index_subprocess_env():
    """Build an explicit allowlisted environment for isolated (-I) index builder subprocesses."""
    env = {}
    is_windows = os.name == "nt"
    for key, value in os.environ.items():
        probe = key.upper() if is_windows else key
        allowed = probe in _WORKER_ENV_ALLOWLIST_UPPER if is_windows else key in _WORKER_ENV_ALLOWLIST
        if allowed or any(probe.startswith(prefix) for prefix in _WORKER_ENV_PREFIXES):
            env[key] = value
    env["ANONYMIZED_TELEMETRY"] = "False"
    return env


def close_workers(catalog_path=None):
    """Terminate active index builder subprocesses (optionally scoped to one catalog)."""
    target = Path(catalog_path).resolve().parent if catalog_path is not None else None
    with _WORKERS_LOCK:
        procs = [
            proc
            for root, proc in _ACTIVE_WORKERS.values()
            if target is None or root == target
        ]
    for proc in procs:
        terminate_process_tree(proc)


def run_worker(job):
    root = Path(job["folder"]).resolve().parent
    proc = subprocess.Popen(
        [sys.executable, "-I", "-X", "utf8", str(ROOT / "scripts/build_paper_index.py")],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        cwd=ROOT,
        env=index_subprocess_env(),
        start_new_session=os.name != "nt",
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    with _WORKERS_LOCK:
        _ACTIVE_WORKERS[id(proc)] = (root, proc)
    try:
        _, stderr = proc.communicate(input=json.dumps(job).encode(), timeout=1800)
    except subprocess.TimeoutExpired:
        terminate_process_tree(proc)
        _reap_process(proc)
        logger.warning("Index worker timed out after 1800s")
        raise RuntimeError("Worker timed out") from None
    except BaseException:
        terminate_process_tree(proc)
        _reap_process(proc)
        raise
    finally:
        with _WORKERS_LOCK:
            _ACTIVE_WORKERS.pop(id(proc), None)
    if proc.returncode:
        # Avoid logging provider payloads, file contents or secrets.
        last = (stderr or b"").decode("utf8", "replace").strip().splitlines()[-1:]
        kind = last[0].split(":")[0] if last else ""
        logger.warning("Index worker exit %s (%s)", proc.returncode,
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
            "config": "向量服务配置不完整，请检查千问向量模型与密钥配置。",
            "copy": "原索引复制或一致性检查失败，请检查存储空间和模型配置。",
            "organize": "切块或图表处理失败，请检查 PDF 和解析结果。",
            "verify": "新索引校验失败，原版本仍可用。",
        }.get(stage, "向量生成失败，请检查千问服务和额度后重试。" if stage in ("text", "rows", "images", "papers")
              else "建索引失败，请检查服务配置、原文与解析包。")
        with connect(config.catalog_path) as db:
            db.execute("""UPDATE index_builds SET status='failed',error=?
                          WHERE version=? AND status='building'""", (message, version))
        shutil.rmtree(folder(config, version), ignore_errors=True)
        if output.exists():
            shutil.rmtree(output, ignore_errors=True)
    else:
        # FTS is a derived cache. Its failure must not invalidate a verified publication.
        try:
            from literature_rag.application.paper_discovery import discovery_index_health
            health = discovery_index_health(output, config.catalog_path, rebuild=True)
            if health['stale']:
                logger.warning("Directory cache not ready for published snapshot %s", version)
        except Exception as error:
            logger.warning("Directory warmup failed for %s (%s)", version, type(error).__name__)
        # Publication is committed. Retention failures must never invalidate the new head.
        try:
            _prune_locked(config)
        except Exception:
            logger.exception("Snapshot cleanup deferred after publication %s", version)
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
            job = dict(source=str(source), catalog=str(config.catalog_path),
                       output=str(folder(config, version) / "library"),
                       folder=str(config.catalog_path.parent / digest), **item)
            db.execute("""INSERT INTO index_builds(version,base,parent,pdf_sha256,status)
                          VALUES(?,?,?,?,'building')""", (version, str(config.library_root), parent, digest))
        tasks.add_task(publish, config, version, parent, job, lock)
    except BaseException:
        lock.release()
        raise
    return {"version": version, "status": "indexing"}


def rollback(config, expected):
    """Only allow a single step to a retained direct parent."""
    with lock_for(config), connect(config.catalog_path) as db:
        if not expected or current(config) != expected:
            raise ValueError("Current version changed or already at baseline")
        parent = db.execute("SELECT parent FROM index_builds WHERE version=?", (expected,)).fetchone()[0]
        if parent and db.execute("SELECT 1 FROM index_retirements WHERE version=?", (parent,)).fetchone():
            raise ValueError("Previous snapshot has expired")
        if not (snapshot(config, parent).library_root / "metadata.sqlite3").is_file():
            raise ValueError("Previous snapshot missing")
        db.execute("UPDATE index_builds SET status='rolled_back' WHERE version=?", (expected,))
        return parent


def _protected_versions(config, builds):
    # Follow actual ancestry, not the most recent timestamps (a rollback may fork the chain).
    keep = set(config.index_pinned_versions)
    head = current(config)
    for _ in range(config.index_keep_versions):
        if not head:
            break
        if head not in builds or builds[head]["status"] != "published":
            raise ValueError("Broken snapshot lineage")
        if builds[head]["retired_at"]:
            break
        keep.add(head)
        head = builds[head]["parent"]
    return keep


def _retire(config, row, baseline, history, apply):
    version = row["version"]
    root = folder(config, version)
    library = root / "library"
    if library.resolve() != library or config.library_root.is_relative_to(library):
        raise ValueError("Unsafe snapshot path")
    if not row["retired_at"]:
        if row["status"] not in ("failed", "building"):
            # A full snapshot contains older uploads too. Never remove the last
            # accessible copy of an original in case the intake store was damaged.
            if not (library / "verified.json").is_file() or not (library / "metadata.sqlite3").is_file():
                raise ValueError("Snapshot not available for archival")
            for _, _, digest in active_papers(library):
                if digest not in baseline:
                    _original(config, digest)
            if not history.archive_version(version, library, apply=apply):
                return "in_use"
        if not apply:
            return "eligible"
        # After this commit rollback cannot enter this version, even if the OS
        # interrupts deletion halfway through. A later sweep can finish the job.
        with connect(config.catalog_path) as db:
            db.execute("INSERT INTO index_retirements(version) VALUES(?)", (version,))
    if not apply:
        return "retry"
    from literature_rag.application.paper_discovery import remove_discovery_cache
    remove_discovery_cache(library, config.catalog_path)
    if library.exists():
        shutil.rmtree(library)
    (root / "progress.json").unlink(missing_ok=True)
    if root.is_dir() and not any(root.iterdir()):
        root.rmdir()
    with connect(config.catalog_path) as db:
        db.execute("UPDATE index_retirements SET removed_at=CURRENT_TIMESTAMP WHERE version=?", (version,))
    logger.info("Removed paper index snapshot %s", version)
    return "removed"


def _prune_locked(config, *, apply=True):
    from .qa_history import HistoryStore

    if not config.intake_enabled or not config.catalog_path.exists():
        return {}
    with connect(config.catalog_path) as db:
        if apply:
            db.execute("""UPDATE index_builds SET status='failed',error='上次建索引中断，可重新尝试。'
                          WHERE base=? AND status='building'""", (str(config.library_root),))
        builds = {r['version']: r for r in db.execute("""
            SELECT b.*, r.retired_at, r.removed_at FROM index_builds b
            LEFT JOIN index_retirements r USING(version)
            WHERE base=? AND status IN ('published','rolled_back','failed','building') ORDER BY b.rowid
        """, (str(config.library_root),))}
        # A snapshot configured as the base of another catalog branch is immutable too.
        bases = {Path(r[0]).resolve() for r in db.execute("SELECT DISTINCT base FROM index_builds")}
    keep = _protected_versions(config, builds)
    baseline = {digest for _, _, digest in active_papers(config.library_root)}
    history = HistoryStore(config.root / "qa_history.sqlite3")
    report = {}
    for version, row in builds.items():
        if row["removed_at"]:
            continue
        try:
            if not row["retired_at"] and (version in keep or folder(config, version) / 'library' in bases):
                report[version] = "retained"
            else:
                report[version] = _retire(config, row, baseline, history, apply)
        except Exception as exc:
            logger.warning("Deferred cleanup of paper snapshot %s (%s)", version, type(exc).__name__)
            report[version] = "deferred"
    return report


def prune(config, *, apply=False):
    """Local maintenance only. Publication already holds the same exclusive lock."""
    if not config.intake_enabled or not config.catalog_path.exists():
        return {}
    with lock_for(config):
        return _prune_locked(config, apply=apply)
