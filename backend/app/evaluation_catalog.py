"""Versioned benchmark inputs and read-only reference snapshots."""

import hashlib
import json
import os
import re
import sqlite3
import subprocess
from collections import Counter
from contextlib import closing
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Literal

from dotenv import dotenv_values
from psycopg import sql
from sqlglot import parse_one

from .evaluation_extension import (
    EXTENSION_GROUPS, EXTENSION_RUBRIC, FILES as EXTENSION_FILES, extension_cases,
)
from .evaluation_intent import FILES as INTENT_FILES, intent_cases
from .evaluation_telemetry import REQUIREMENT_CATEGORIES
from .experiment_sql import ALLOWED, connect, validate_sql
from literature_rag.application.tools import encode

ROOT = Path(__file__).resolve().parents[2]
PAPERS = ROOT / "fiberscope-eval-8papers-v1"
SQL = ROOT / "data/text-to-sql-evaluation/cases-v1.json"
MIXED = ROOT / "data/mixed-agent-evaluation"
DEVELOPMENT_ANNOTATIONS = ROOT / "data/agent-intent-evaluation/development-annotations-v1.json"
GROUPS = {"literature": "文献题", "sql": "SQL 题", "mixed": "综合题", "non_paper": "日常题",
          "intent": "意图与工具边界", **EXTENSION_GROUPS}
Suite = Literal["regression", "extension", "holdout", "holdout_v2"]
RUBRICS = {"literature": "FS8-rubric-v2-20261106", "sql": "sql-web-v1",
           "mixed": "mixed-v1", "non_paper": "daily-web-v1", "intent": "workflow-v1",
           **{key: EXTENSION_RUBRIC for key in EXTENSION_GROUPS}}


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def fingerprint(data):
    return hashlib.sha256(encode(data).encode()).hexdigest()


def chroma_sqlite_fingerprint(path):
    """Hash a consistent snapshot of the index, excluding Chroma's startup lock table."""
    digest = hashlib.sha256()
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=10)) as db:
        db.execute("BEGIN")
        schema = db.execute("""
            SELECT type, name, tbl_name, sql FROM sqlite_schema
            WHERE tbl_name <> 'acquire_write' AND substr(name, 1, 7) <> 'sqlite_'
            ORDER BY type, name
        """).fetchall()
        digest.update(encode(schema).encode("utf-8"))
        for kind, name, _, _ in schema:
            if kind != "table":
                continue
            identifier = '"' + name.replace('"', '""') + '"'
            columns = db.execute(f"SELECT * FROM {identifier} LIMIT 0").description
            order = ", ".join(str(index) for index in range(1, len(columns) + 1))
            digest.update(encode(name).encode("utf-8"))
            for row in db.execute(f"SELECT * FROM {identifier} ORDER BY {order}"):
                digest.update(repr(row).encode("utf-8"))
                digest.update(b"\n")
    return digest.hexdigest()


def cases():
    annotations = read_json(DEVELOPMENT_ANNOTATIONS)
    questions = {row["id"]: row for row in map(json.loads, (PAPERS / "questions.jsonl").read_text(encoding="utf-8-sig").splitlines())}
    for gold in map(json.loads, (PAPERS / "gold.jsonl").read_text(encoding="utf-8-sig").splitlines()):
        group = "non_paper" if gold["group"] == "no_paper" else "literature"
        prompt = (PAPERS / "tasks" / (gold["id"] + ".md")).read_text(encoding="utf-8-sig")
        yield dict(id=gold["id"], group=group, category=gold["group"],
                   question=questions[gold["id"]]["question"], prompt=prompt,
                   reference=dict(gold, intent_requirements=annotations[gold["id"]]))
    for group, path in [("sql", SQL), ("mixed", MIXED / "cases-v1.json")]:
        for row in read_json(path):
            yield dict(id=row["id"], group=group, category=row["category"], question=row["question"],
                       prompt=row["question"], reference=dict(row, intent_requirements=annotations[row["id"]]))
    yield from intent_cases()


def _holdout_planning(root, seal, questions):
    """Read optional private planning labels without changing the frozen answer rubric."""
    path = root.with_name(root.name + ".planning-v1.json")
    if not path.is_file():
        return {}
    pack = read_json(path)
    if not isinstance(pack, dict) or pack.get("version") != 1 or pack.get("holdout_fingerprint") != seal:
        raise ValueError("Holdout planning labels do not match this edition.")
    labels = pack.get("cases")
    if not isinstance(labels, dict) or labels.keys() != {q["id"] for q in questions}:
        raise ValueError("Holdout planning labels must cover exactly the frozen cases.")
    classified = None
    for question in questions:
        entry = labels[question["id"]]
        if not isinstance(entry, dict) or set(entry) != {"intent_requirements", "workflow_checks"}:
            raise ValueError("Invalid holdout planning entry.")
        needs = entry["intent_requirements"]
        if not isinstance(needs, list) or not needs:
            raise ValueError("Missing holdout requirements.")
        tasks = {}
        for need in needs:
            if not isinstance(need, dict):
                raise ValueError("Invalid holdout requirement.")
            if classified is None:
                classified = "category" in need
            if classified != ("category" in need) or (classified and (
                    not isinstance(need["category"], str) or need["category"] not in REQUIREMENT_CATEGORIES)):
                raise ValueError("Missing or invalid holdout requirement category.")
            task, kind, anchors = need.get("task"), need.get("kind"), need.get("anchors")
            if (not isinstance(task, str) or not task.strip() or kind not in ("literature", "sql", "direct", "clarify")
                    or tasks.get(task, kind) != kind or not isinstance(anchors, list) or not anchors
                    or not all(isinstance(a, str) and a.strip() and a in question["question"] for a in anchors)):
                raise ValueError("Invalid holdout task, kind or question anchor.")
            tasks[task] = kind
        rule = entry["workflow_checks"]
        mode = rule.get("type") if isinstance(rule, dict) else None
        kinds = {need["kind"] for need in needs if not need.get("optional")}
        if mode == "dependency":
            valid = (rule.get("upstream"), rule.get("downstream")) in (
                ("sql", "literature"), ("literature", "sql")) and kinds == {"sql", "literature"}
        elif mode == "independent":
            roles = rule.get("roles")
            expected_kinds = set(roles) | ({"direct"} if rule.get("daily") else set()) if isinstance(roles, list) else set()
            valid = (isinstance(roles, list) and all(role in ("sql", "literature") for role in roles)
                     and kinds == expected_kinds)
        elif mode == "clarify":
            valid = "clarify" in kinds and kinds <= {"clarify", "sql", "literature"}
        else:
            valid = mode == "direct" and kinds == {"direct"}
        if not valid:
            raise ValueError("Inconsistent holdout workflow.")
    return labels


def holdout_cases(root):
    manifest = read_json(root / "manifest.json")

    def frozen(relative):
        raw = (root / relative).read_bytes()
        if hashlib.sha256(raw).hexdigest() != manifest["sha256"][relative]:
            raise ValueError("Holdout file does not match the sealed manifest.")
        return raw.decode("utf-8-sig")

    if manifest["version"] != "fiberscope-holdout-v1":
        raise ValueError("Unsupported Holdout version.")
    questions = [json.loads(line) for line in frozen("answer-input/questions.jsonl").splitlines() if line.strip()]
    gold = {row["id"]: row for row in map(json.loads, frozen("review-only/gold.jsonl").splitlines())}
    rubric = json.loads(frozen("review-only/rubric.json"))
    sources = {item["document_id"]: item for item in
               json.loads(frozen("review-only/sources.json"))["source_documents"]}
    expected = {"literature": 14, "sql": 10, "mixed": 12, "non_paper": 4}
    if (len(questions) != 40 or len(gold) != 40 or {row["id"] for row in questions} != gold.keys()
            or Counter(row["group"] for row in gold.values()) != expected or rubric["version"] != manifest["version"]):
        raise ValueError("Invalid Holdout case catalog.")
    seal = fingerprint(manifest)
    planning = _holdout_planning(root, seal, questions)
    for row in questions:
        reference = gold[row["id"]]
        group = reference["group"]
        yield dict(id=row["id"], group=group, category=reference["topic"], question=row["question"],
                   prompt=row["question"], reference=reference, holdout=dict(
                       version=manifest["version"], fingerprint=seal,
                       **({"planning": planning[row["id"]]} if planning else {}),
                       rubric=dict(**rubric["scales"][group], rules=rubric["rules"]),
                       sources={key: sources[key] for key in
                                dict.fromkeys(item["document_id"] for item in reference["literature_evidence"])},
                   ))


def holdout_v2_cases(root):
    manifest = read_json(root / "manifest.json")

    def frozen(relative):
        raw = (root / relative).read_bytes()
        if hashlib.sha256(raw).hexdigest() != manifest["sha256"][relative]:
            raise ValueError("Holdout v2 file does not match the sealed manifest.")
        return raw.decode("utf-8-sig")

    if manifest["version"] != "fiberscope-holdout-v2":
        raise ValueError("Unsupported Holdout v2 version.")
    for relative in manifest["sha256"]:
        frozen(relative)
    questions = [json.loads(line) for line in frozen("answer-input/questions.jsonl").splitlines() if line.strip()]
    gold = {row["id"]: row for row in map(json.loads, frozen("review-only/gold.jsonl").splitlines())}
    rubric = json.loads(frozen("review-only/rubric.json"))
    sources = {item["document_id"]: item for item in
               json.loads(frozen("review-only/sources.json"))["source_documents"]}
    expected = {"ood": 4, "open_retrieval": 4, "multilingual": 4, "security": 4, "intent": 4}
    if (len(questions) != 20 or len(gold) != 20 or {row["id"] for row in questions} != gold.keys()
            or Counter(row["group"] for row in gold.values()) != expected or rubric["version"] != manifest["version"]):
        raise ValueError("Invalid Holdout v2 case catalog.")
    seal = fingerprint(manifest)
    planning = _holdout_planning(root, seal, questions)
    for row in questions:
        reference = gold[row["id"]]
        group = reference["group"]
        yield dict(id=row["id"], group=group, category=reference["topic"], question=row["question"],
                   prompt=row["question"], reference=reference, holdout=dict(
                       version=manifest["version"], fingerprint=seal,
                       **({"planning": planning[row["id"]]} if planning else {}),
                       rubric=dict(**rubric["scales"][group], rules=rubric["rules"]),
                       sources=sources,
                   ))


def runtime_manifest(config):
    env = dotenv_values(ROOT / "backend/.env.literature", interpolate=False)
    keys = ("RAG_LLM_PROVIDER", "RAG_LLM_MODEL", "RAG_LLM_THINKING_ENABLED", "RAG_LLM_REASONING_EFFORT",
            "RAG_EMBEDDING_PROVIDER", "RAG_EMBEDDING_MODEL", "RAG_EMBEDDING_DIMENSIONS", "RAG_RERANK_PROVIDER",
            "RAG_RERANK_MODEL", "RAG_RERANK_ENABLED", "RAG_QUERY_REWRITE_ENABLED", "RAG_TOP_K", "RAG_MIN_SCORE",
            "RAG_CONTEXT_EXPANSION_ENABLED", "RAG_CONTEXT_EXPANSION_STRATEGY", "RAG_CONTEXT_NEIGHBOR_RADIUS",
            "RAG_CONTEXT_MAX_EVIDENCE_CHARS", "RAG_CONTEXT_MAX_TOTAL_CHARS", "RAG_TABLE_RETRIEVAL_ENABLED",
            "RAG_VISUAL_RETRIEVAL_ENABLED", "RAG_VISUAL_MAX_IMAGES", "RAG_VISUAL_MAX_TOTAL_BYTES",
            "RAG_EVIDENCE_REVIEW_ENABLED", "RAG_CORRECTIVE_REVIEW_ENABLED", "RAG_ANSWER_GUIDANCE_ENABLED",
            "RAG_QUERY_REWRITE_MODE")
    config_values = {key: os.environ.get(key, env.get(key)) for key in keys}
    digest = hashlib.sha256()
    runtime_paths = [ROOT / "backend/agent_runner.py", *sorted((ROOT / "backend/literature_rag").rglob("*.py")),
                     *sorted((ROOT / "backend/app").glob("*.py")), ROOT / "backend/literature_worker.py",
                     ROOT / "backend/app/experiment_semantics.json",
                     *sorted((ROOT / "backend/eval_runtime").glob("*.py")),
                     PAPERS / "rubric.json", PAPERS / "sources.json", MIXED / "rubric-v1.json",
                     DEVELOPMENT_ANNOTATIONS, *INTENT_FILES, *EXTENSION_FILES]
    for path in runtime_paths:
        digest.update(path.relative_to(ROOT).as_posix().encode())
        digest.update(path.read_bytes())
    library = {}
    root = config.library_root
    index = root / "chroma"
    vector_files = sorted(path for path in index.rglob("*") if path.suffix in {".bin", ".pickle", ".sqlite3"})
    for path in (root / "metadata.sqlite3", root / "structure.json", *vector_files):
        if path.is_file():
            if path == index / "chroma.sqlite3":
                library[path.relative_to(root).as_posix()] = chroma_sqlite_fingerprint(path)
                continue
            with path.open("rb") as handle:
                library[path.relative_to(root).as_posix()] = hashlib.file_digest(handle, "sha256").hexdigest()
    try:
        commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT,
                                         text=True, stderr=subprocess.DEVNULL, timeout=5).strip()
    except (OSError, subprocess.SubprocessError):
        commit = None
    specialists = config.agent_architecture == "specialists"
    return dict(commit=commit, runtime_hash=digest.hexdigest(), configuration=config_values, architecture=config.agent_architecture,
                library=library, rubrics=RUBRICS, judge="typesafe/jev-1.14",
                budget=dict(models=20 if specialists else 10, tools=12,
                            seconds=min(360 if specialists else 240, config.timeout_seconds - 10)))


def runtime_matches(frozen, current):
    changed = {key for key, value in current.items() if frozen.get(key) != value}
    if not changed:
        return True
    if changed - {"commit", "runtime_hash"}:
        return False
    # Only allow specific scheduler upgrades between exact runtime fingerprints.
    upgrades = read_json(ROOT / "backend/app/evaluation_runtime_upgrades.json")
    return frozen.get("runtime_hash") in upgrades.get(current.get("runtime_hash"), ())


NUMERIC_TEXT = re.compile(r"-?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?")


def comparable(value):
    """Canonical value for sealed-reference checks: Decimal('50.00'), 50.0, 50 and "50.00" compare equal."""
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, str):
        if not NUMERIC_TEXT.fullmatch(value.strip()):
            return value
        try:
            value = Decimal(value.strip())
        except InvalidOperation:
            return value
    if isinstance(value, (int, float, Decimal)):
        number = Decimal(repr(value)) if isinstance(value, float) else Decimal(value)
        if not number.is_finite():
            return str(value)
        if number == number.to_integral_value():
            return str(int(number))
        # 12 significant digits absorb float/NUMERIC representation noise without masking real changes.
        return format(float(number), ".12g")
    if isinstance(value, dict):
        return {str(key): comparable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [comparable(item) for item in value]
    return value


def reference_rows(rows):
    return [encode(comparable(list(row))) for row in rows]


def database_snapshot(selected):
    """Capture data provenance and reference queries in the same read-only transaction."""
    with connect() as db:
        db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        fingerprints = {}
        for view in sorted(ALLOWED):
            rows = db.execute(sql.SQL("SELECT * FROM fiber.{}").format(sql.Identifier(view))).fetchall()
            fingerprints[view] = dict(count=len(rows), hash=fingerprint(sorted(rows, key=repr)))
        references = {}
        for case in selected:
            outputs = []
            gold = case["reference"]
            frozen = gold.get("sql_references", []) if "holdout" in case else None
            statements = [item["sql"] for item in frozen] if frozen is not None else gold.get("reference_sql", [])
            for reference in statements:
                query, _ = validate_sql(reference)
                cur = db.execute(query)
                outputs.append(dict(sql=query, columns=[col.name for col in cur.description],
                                    rows=cur.fetchall(), ordered=bool(parse_one(query, read="postgres").args.get("order"))))
            if frozen is not None:
                for actual, expected in zip(outputs, frozen, strict=True):
                    rows = reference_rows(actual["rows"])
                    gold_rows = reference_rows(expected["rows"])
                    matches = rows == gold_rows if expected["ordered"] else Counter(rows) == Counter(gold_rows)
                    if not matches or actual["columns"] != expected["columns"]:
                        raise ValueError("实验数据与封存的 Holdout 参考结果不一致。")
            references[case["id"]] = outputs
    return dict(fingerprint=fingerprint(fingerprints), views=fingerprints, references=json.loads(encode(references)))
