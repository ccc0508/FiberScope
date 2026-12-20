"""Chroma retrieval for table rows and PDF crops, grouped by their source chunks."""
from collections import Counter
from hashlib import sha256
from math import dist, hypot, isfinite
from pathlib import Path
from struct import pack

from literature_rag.adapters.chroma.vector_store import chromadb, _finite_distance, _finite_vector
from literature_rag.domain.errors import InfrastructureError


def _fingerprint(identity):
    return sha256("{provider}|{model}|{dimensions}".format(**identity).encode()).hexdigest()


def _name(kind, identity):
    if kind not in ("table_rows", "images"):
        raise ValueError("Unknown evidence collection")
    return f"{kind}_{_fingerprint(identity)[:12]}"


def _metadata(kind, identity):
    return dict(identity, kind=kind, fingerprint=_fingerprint(identity))


def _binding(entry):
    return dict(document_id=entry["document_id"], parent_chunk_id=entry["parent_chunk_id"])


def _unit(vector):
    length = hypot(*vector)
    return [x / length for x in vector]


def _checksum(vector):
    # Chroma stores float32, even when the source came from decimal JSON.
    return sha256(pack(f"<{len(vector)}f", *vector)).hexdigest()


class EvidenceIndex:
    """Open only declared collections. Never create a missing index on a read."""

    def __init__(self, root, kind, identity, entries, declaration):
        root = Path(root).resolve()
        name = _name(kind, identity)
        if declaration != {"backend": "chroma-v1", "collection": name}:
            raise InfrastructureError("Invalid evidence collection declaration")
        self.dimensions = identity["dimensions"]
        self.bindings = {entry["id"]: _binding(entry) for entry in entries}
        self.counts = Counter(entry["document_id"] for entry in entries)
        self.doc_parents: dict[str, set[str]] = {}
        for entry in entries:
            self.doc_parents.setdefault(entry["document_id"], set()).add(entry["parent_chunk_id"])
        self.total_parents = sum(len(parents) for parents in self.doc_parents.values())
        if len(self.bindings) != len(entries) or not (root / "chroma/chroma.sqlite3").is_file():
            raise InfrastructureError("Duplicate evidence ids or missing Chroma database")
        try:
            self.client = chromadb.PersistentClient(str(root / "chroma"))
            self.collection = self.client.get_collection(name=name, embedding_function=None)
            if (self.collection.metadata != _metadata(kind, identity)
                    or self.collection.configuration["hnsw"]["space"] != "cosine"):
                raise InfrastructureError("Evidence model or metric mismatch")
            if self.collection.count() != len(entries):
                raise InfrastructureError("Evidence collection size mismatch")
            if entries:
                records = self.collection.get(include=["metadatas"])
                if set(records["ids"]) != self.bindings.keys():
                    raise InfrastructureError("Evidence ids do not match manifest")
                for key, meta in zip(records["ids"], records["metadatas"], strict=True):
                    if _binding(meta) != self.bindings[key] or not meta.get("vector_sha256"):
                        raise InfrastructureError("Evidence binding mismatch")
        except InfrastructureError:
            raise
        except Exception as exc:
            raise InfrastructureError("Cannot open evidence collection") from exc

    @classmethod
    def create(cls, client, kind, identity):
        name = _name(kind, identity)
        client.create_collection(name=name, metadata=_metadata(kind, identity), embedding_function=None,
                                 configuration={"hnsw": {"space": "cosine", "ef_search": 200}})
        return {"backend": "chroma-v1", "collection": name}

    @staticmethod
    def append(collection, entries, vectors, dimensions):
        if not entries:
            return
        values, metadata = [], []
        for entry, vector in zip(entries, vectors, strict=True):
            value = _finite_vector(vector, dimensions, "evidence")
            if not any(value):
                raise ValueError("Zero evidence vector")
            values.append(value)
            metadata.append(dict(_binding(entry), vector_sha256=_checksum(value)))
        ids = [e["id"] for e in entries]
        collection.add(ids=ids, embeddings=values, metadatas=metadata)
        # Cosine HNSW may normalize its float32 representation, so verify the
        # direction as well as the original fingerprint, rather than bit equality.
        expected = dict(zip(ids, values, strict=True))
        stored = collection.get(ids=ids, include=["embeddings", "metadatas"])
        if set(stored["ids"]) != expected.keys():
            raise InfrastructureError("Missing evidence after insert")
        for key, vector, meta in zip(stored["ids"], stored["embeddings"], stored["metadatas"], strict=True):
            value = expected[key]
            if (_checksum(value) != meta["vector_sha256"] or not hypot(*vector)
                    or dist(_unit(value), _unit(vector)) > 1e-5):
                raise InfrastructureError("Invalid evidence after insert")

    def verify_vectors(self):
        """Bounded readback during migration/publication, not on the query path."""
        ids = list(self.bindings)
        for offset in range(0, len(ids), 128):
            batch = ids[offset:offset + 128]
            rows = self.collection.get(ids=batch, include=["embeddings"])
            if set(rows["ids"]) != set(batch):
                raise InfrastructureError("Incomplete evidence batch")
            for vector in rows["embeddings"]:
                if len(vector) != self.dimensions or not all(map(isfinite, vector)) or not any(vector):
                    raise InfrastructureError("Invalid stored evidence vector")

    def search(self, query, top_k, document_ids):
        try:
            normalized_query = _finite_vector(query, self.dimensions, "evidence query")
        except ValueError as exc:
            raise InfrastructureError("Invalid evidence query vector") from exc
        if not any(normalized_query):
            raise InfrastructureError("Zero evidence query vector")
        allowed = None if document_ids is None else sorted(set(document_ids))
        allowed_set = None if allowed is None else set(allowed)
        count = len(self.bindings) if allowed is None else sum(self.counts[d] for d in allowed)
        if not count or top_k < 1:
            return []
        max_parents = (
            self.total_parents if allowed is None
            else sum(len(self.doc_parents.get(d, ())) for d in allowed)
        )
        target = min(top_k, max_parents)
        limit = min(count, top_k + 1)
        while True:
            try:
                result = self.collection.query(
                    query_embeddings=[normalized_query], n_results=limit, include=["distances"],
                    **({"where": {"document_id": {"$in": allowed}}} if allowed else {}),
                )
                hits = [(key, max(0., min(1., 1. - _finite_distance(distance))))
                        for key, distance in zip(result["ids"][0], result["distances"][0], strict=True)]
                if not hits:
                    raise InfrastructureError("Empty evidence search response")
                if allowed_set is not None and any(self.bindings[key]["document_id"] not in allowed_set for key, _ in hits):
                    raise InfrastructureError("Evidence outside requested scope")
                parents = {self.bindings[key]["parent_chunk_id"] for key, score in hits
                           if score > hits[-1][1]}
            except InfrastructureError:
                raise
            except Exception as exc:
                raise InfrastructureError("Evidence vector search failed") from exc
            # Rows for a single table must not exhaust the parent candidate budget.
            # Include boundary ties so the caller can break them by stable parent ID,
            # while stopping early once every distinct parent in scope is strictly covered.
            if limit == count or len(parents) >= target:
                return hits
            limit = min(count, 2 * limit)
