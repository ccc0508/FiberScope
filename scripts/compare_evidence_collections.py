"""Paired FS8 retrieval replay. No generation or reranker, no network unless --embed."""
import argparse
from hashlib import sha256
import json
from pathlib import Path
from statistics import mean
import sys
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from literature_rag.adapters.chroma.vector_store import ChromaVectorStore
from literature_rag.adapters.sqlite.metadata_store import SqliteMetadataStore
from literature_rag.application.table_evidence import TableRelations, TableVectorSearch
from literature_rag.application.visual_evidence import VisualCatalog, VisualVectorSearch


def read(path):
    return json.loads(path.read_bytes())


def query_vectors(args, ids, identity):
    questions = [(ROOT / "fiberscope-eval-8papers-v1/tasks" / f"{key}.md").read_text("utf8")
                 .split("## 本题\n", 1)[1].strip() for key in ids]
    signature = sha256(json.dumps([ids, questions, identity]).encode()).hexdigest()
    if not args.cache.exists() and args.embed:
        from literature_rag.config import Settings
        from literature_rag.adapters.providers.dashscope import DashScopeEmbedder
        settings = Settings(_env_file=ROOT / "backend/.env.literature")
        if identity["provider"] != "dashscope" or not settings.embedding_api_key:
            raise ValueError("Configure the DashScope embedding key")
        embedder = DashScopeEmbedder(identity["model"], identity["dimensions"],
                                    settings.embedding_api_key.get_secret_value(), settings.embedding_base_url)
        values = embedder.embed_documents(questions)
        args.cache.parent.mkdir(parents=True, exist_ok=True)
        tmp = args.cache.with_name(f"{args.cache.stem[:32]}.{uuid4().hex[:8]}.tmp")
        try:
            tmp.write_text(
                json.dumps(dict(signature=signature, vectors=values, usage=embedder.last_usage)),
                encoding="utf8",
            )
            tmp.replace(args.cache)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
    cache = read(args.cache)
    if cache["signature"] != signature:
        raise ValueError("Queries or model changed. Use a new cache.")
    return dict(zip(ids, cache["vectors"], strict=True))


def pipeline(root, text, identity):
    store = SqliteMetadataStore(root / "metadata.sqlite3")
    tables = TableRelations.load(root, store, **identity)
    images = VisualCatalog.load(root, store, **identity)
    return VisualVectorSearch(TableVectorSearch(text, tables), images)


def metrics(ids, gold, k):
    selected = ids[:k]
    n = len(gold.intersection(selected))
    return {"precision": n/k, "recall": n/len(gold), "hit": int(n > 0),
            "mrr": next((1/i for i, key in enumerate(selected, 1) if key in gold), 0)}


def probe(search, vector, docs):
    ranked = search.search(vector, 50, document_ids=docs)
    table = search.last_diagnostics["row_hits"]
    images = search.last_visual_diagnostics["image_hits"]
    return dict(fused=[m.chunk_id for m in ranked],
                rows=[r["row_id"] for r in table[:10]], images=[i["asset_id"] for i in images[:10]])


def compare(source, target, vectors, relevant, identity):
    # Both arms share the copied, unchanged text index. Never open the live Chroma DB.
    text = ChromaVectorStore(target / "chroma", **identity)
    old, new = (pipeline(root, text, identity) for root in (source, target))
    if (old.base.relations.index or old.catalog.index or
            not new.base.relations.index or not new.catalog.index):
        raise ValueError("Expected JSON as source and Chroma as destination")
    if (old.catalog.assets != new.catalog.assets or old.base.relations.rows != new.base.relations.rows
            or (target / "structure.json").read_bytes() != (source / "structure.json").read_bytes()):
        raise ValueError("Mismatched paper snapshots")
    store = SqliteMetadataStore(target / "metadata.sqlite3")
    parents = {c.id: c.document_id for c in store.get_chunks(sorted(set().union(*relevant.values())))}
    rows, scoped = [], []
    for key, vector in vectors.items():
        gold = set(relevant[key])
        before, after = (probe(search, vector, None) for search in (old, new))
        stats = {}
        for k in (10, 50):
            a, b = before["fused"][:k], after["fused"][:k]
            stats[k] = dict(before=metrics(a, gold, k), after=metrics(b, gold, k),
                            overlap=len(set(a) & set(b))/k, same_order=a == b,
                            lost_relevant=sorted((set(a)-set(b)) & gold),
                            gained_relevant=sorted((set(b)-set(a)) & gold))
        rows.append(dict(case=key, stats=stats, rows_equal=before["rows"] == after["rows"],
                         images_equal=before["images"] == after["images"]))
        for doc in sorted({parents[c] for c in gold}):
            a, b = (probe(search, vector, [doc]) for search in (old, new))
            if any(c.document_id != doc for c in store.get_chunks(b["fused"])):
                raise ValueError("Document filter leaked")
            scoped.append(dict(case=key, document=doc, same_order=a["fused"] == b["fused"],
                               same_set=set(a["fused"]) == set(b["fused"])))
    summary = {}
    for k in (10, 50):
        records = [r["stats"][k] for r in rows]
        summary[k] = {arm: {m: mean(r[arm][m] for r in records) for m in records[0][arm]}
                      for arm in ("before", "after")}
        summary[k].update(same_order=sum(r["same_order"] for r in records),
                          overlap=mean(r["overlap"] for r in records))
    summary.update(questions=len(rows), row_top10_equal=sum(r["rows_equal"] for r in rows),
                   image_top10_equal=sum(r["images_equal"] for r in rows),
                   scoped=len(scoped), scoped_same_order=sum(r["same_order"] for r in scoped),
                   scoped_same_set=sum(r["same_set"] for r in scoped))
    return dict(summary=summary, questions=rows, scoped=scoped)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("target", type=Path)
    parser.add_argument("--cache", required=True, type=Path)
    parser.add_argument("--report", required=True, type=Path)
    parser.add_argument("--embed", action="store_true", help="Allow paid query embedding on cache miss")
    args = parser.parse_args()
    gold = read(ROOT / "data/agent-evaluation/diagnostics-v1/chunk-qrels.json")
    for name, field in (("metadata.sqlite3", "metadata_sha256"), ("structure.json", "structure_sha256")):
        if sha256((args.source / name).read_bytes()).hexdigest() != gold[field]:
            parser.error("Source library differs from the frozen chunk labels")
    identity = read(args.source / "table-retrieval.json")["embedding"]
    vectors = query_vectors(args, sorted(gold["relevant"]), identity)
    report = compare(args.source.resolve(), args.target.resolve(), vectors, gold["relevant"], identity)
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(json.dumps(report, indent=2), "utf8")
    print(json.dumps(report["summary"], indent=2))


if __name__ == "__main__":
    main()
