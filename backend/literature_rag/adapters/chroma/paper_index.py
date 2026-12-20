"""Paper-level cosine retrieval. Only a private, unpublished snapshot may be updated."""
from hashlib import sha256
import json
from math import dist, hypot, isfinite
from pathlib import Path

from literature_rag.adapters.chroma.vector_store import _finite_distance, _finite_vector, chromadb
from literature_rag.domain.errors import InfrastructureError

MANIFEST = "paper-vectors.json"


def paper_collection_health(root, *, active_count=None):
    """Inspect an existing directory collection without creating a missing database."""
    root = Path(root)
    path = root / MANIFEST
    result = dict(status='missing', indexed_papers=0, manifest_papers=0, stale=False)
    if not path.is_file():
        return result
    try:
        manifest = json.loads(path.read_text('utf8'))
        name = manifest.get('collection')
        count = manifest.get('count')
        if (manifest.get('version') != 1 or not isinstance(name, str) or not name.startswith('papers_')
                or type(count) is not int or count < 1):
            return dict(result, status='invalid', stale=True)
        result['manifest_papers'] = count
        if not (root / 'chroma' / 'chroma.sqlite3').is_file():
            return dict(result, status='unavailable', stale=True)
        with chromadb.PersistentClient(str(root / 'chroma')) as client:
            collection = client.get_collection(name=name, embedding_function=None)
            metadata = collection.metadata or {}
            fingerprint = metadata.get('fingerprint')
            if (metadata.get('kind') != 'papers' or metadata.get('version') != 1
                    or not isinstance(fingerprint, str) or name != 'papers_' + fingerprint[:12]
                    or collection.configuration['hnsw']['space'] != 'cosine'):
                return dict(result, status='invalid', stale=True)
            indexed = collection.count()
        result['indexed_papers'] = indexed
        result['stale'] = indexed != count or (active_count is not None and indexed != active_count)
        result['status'] = 'ok' if not result['stale'] else 'stale'
    except Exception:
        result.update(status='unavailable', stale=True)
    return result


def paper_text(entry):
    # Filenames can be the only identity of a legacy PDF. Do not embed the path.
    title = entry.get("title", "").strip() or entry["filename"].replace("\\", "/").split("/")[-1]
    abstract = entry.get("abstract", "").strip()
    return (title + "\n" + abstract).strip()[:4000]


def _name(store):
    return "papers_" + store.fingerprint[:12]


def _metadata(store):
    return dict(kind="papers", fingerprint=store.fingerprint, version=1)


def _check(collection, store):
    if (collection.metadata != _metadata(store)
            or collection.configuration["hnsw"]["space"] != "cosine"):
        raise InfrastructureError("Invalid directory embedding configuration")


def sync_papers(store, entries, embed, progress):
    """Reuse unchanged rows copied with the snapshot. Fail before publication on partial writes."""
    texts = {e["document_id"]: paper_text(e) for e in entries}
    if not texts or len(entries) != len(texts) or not all(texts.values()):
        raise ValueError("Missing or duplicate paper identity")
    name = _name(store)
    coll = store.client.get_or_create_collection(
        name=name, metadata=_metadata(store), embedding_function=None,
        configuration={"hnsw": {"space": "cosine", "ef_search": 200}})
    _check(coll, store)
    rows = coll.get(include=["metadatas"])
    old = dict(zip(rows["ids"], rows["metadatas"], strict=True))
    stale = old.keys() - texts.keys()
    if stale:
        coll.delete(ids=sorted(stale))
    hashes = {key: sha256(text.encode()).hexdigest() for key, text in texts.items()}
    changed = [k for k in texts if (old.get(k) or {}).get("text_sha256") != hashes[k]]
    for start in range(0, len(changed), 20):
        progress("papers", start, len(changed))
        ids = changed[start:start + 20]
        vectors = embed([texts[k] for k in ids])
        if len(vectors) != len(ids):
            raise ValueError("Incomplete paper embeddings")
        expected = {k: _finite_vector(v, store.dimensions, "paper") for k, v in zip(ids, vectors, strict=True)}
        if not all(any(v) for v in expected.values()):
            raise ValueError("Zero paper vector")
        coll.upsert(ids=ids, embeddings=list(expected.values()),
                    metadatas=[dict(text_sha256=hashes[k]) for k in ids])
        readback = coll.get(ids=ids, include=["embeddings"])
        for key, value in zip(readback["ids"], readback["embeddings"], strict=True):
            source = expected[key]
            actual_norm, expected_norm = hypot(*value), hypot(*source)
            if not actual_norm or dist([x / actual_norm for x in value],
                                       [x / expected_norm for x in source]) > 1e-5:
                raise InfrastructureError("Paper vector mismatch")

    progress("verify")
    if coll.count() != len(texts):
        raise InfrastructureError("Unexpected paper count")
    keys = list(texts)
    for start in range(0, len(keys), 128):
        ids = keys[start:start + 128]
        result = coll.get(ids=ids, include=["metadatas", "embeddings"])
        if set(result["ids"]) != set(ids):
            raise InfrastructureError("Paper missing after indexing")
        for key, meta, vec in zip(result["ids"], result["metadatas"], result["embeddings"], strict=True):
            if (meta.get("text_sha256") != hashes[key] or len(vec) != store.dimensions
                    or not all(map(isfinite, vec)) or not any(vec)):
                raise InfrastructureError("Invalid paper metadata or embedding")
    return dict(version=1, collection=name, count=len(keys), embedded=len(changed))


def search_papers(root, store, query, min_score):
    manifest = json.loads((Path(root) / MANIFEST).read_text("utf8"))
    if manifest.get("version") != 1 or manifest.get("collection") != _name(store):
        raise InfrastructureError("Invalid paper collection manifest")
    coll = store.client.get_collection(name=_name(store), embedding_function=None)
    _check(coll, store)
    count = coll.count()
    if count != manifest["count"] or not count:
        raise InfrastructureError("Incomplete paper collection")
    vector = _finite_vector(query, store.dimensions, "paper query")
    if not any(vector):
        raise ValueError("Zero query vector")
    hits = coll.query(query_embeddings=[vector], n_results=min(50, count), include=["distances"])
    scores = {}
    for key, distance in zip(hits["ids"][0], hits["distances"][0], strict=True):
        score = min(1., max(0., 1. - _finite_distance(distance)))
        if score >= min_score:
            scores[key] = score
    return scores
