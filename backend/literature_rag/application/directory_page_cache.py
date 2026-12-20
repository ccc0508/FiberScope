"""Short-lived directory rankings shared by the tool workers of a single question."""
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
from time import time

from filelock import FileLock, Timeout

TTL_SECONDS = 600
MAX_ROWS = 128
MAX_BYTES = 256 * 1024
_SETTINGS = ('embedding_provider', 'embedding_model', 'embedding_dimensions', 'embedding_base_url',
             'paper_discovery_semantic', 'paper_discovery_min_score', 'paper_discovery_relaxed_score')


class DirectoryPageCache:
    """Cache only ordered IDs and match metadata. Always render from the active directory."""

    def __init__(self, trace_path, run_id, root, settings, request):
        self.folder = Path(trace_path).parent / 'directory-pages'
        self.root = Path(root)
        # Only a digest reaches disk. Never include API keys, reasons, or pagination offsets.
        filters = {k: v for k, v in request.items() if k not in ('offset', 'reason') and v is not None}
        config = {k: getattr(settings, k, None) for k in _SETTINGS}
        self.scope = (run_id, config, filters)
        self.status = 'bypass'

    def _key(self, signature):
        try:
            info = (self.root / 'paper-vectors.json').stat()
            vectors = (info.st_mtime_ns, info.st_size)
        except FileNotFoundError:
            vectors = None
        scope = ('v2', str(self.root.resolve()), signature, vectors, self.scope)
        return sha256(json.dumps(scope, sort_keys=True).encode()).hexdigest()

    def _read(self, key, entries, terms):
        with closing(sqlite3.connect(self.folder / 'pages.sqlite3', timeout=.25)) as db:
            db.execute('CREATE TABLE IF NOT EXISTS rankings (key TEXT PRIMARY KEY, expires REAL, payload BLOB)')
            row = db.execute('SELECT payload FROM rankings WHERE key=? AND expires>?', (key, time())).fetchone()
        if row is None:
            return None
        rows, method, semantic_status = json.loads(row[0])
        directory = {item['document_id']: item for item in entries}
        ranked = [(score, directory[did], fields, {terms[i] for i in indices})
                  for did, score, fields, indices in rows]
        return ranked, method, semantic_status

    def _write(self, key, ranking, terms):
        rows, method, semantic_status = ranking
        if semantic_status == 'unavailable' or method.startswith('lexical_fallback'):
            return
        # Match indices recreate the excerpt without storing abstract text or user terms.
        positions = {term: i for i, term in enumerate(terms)}
        compact = [(entry['document_id'], score, fields, [positions[t] for t in hits])
                   for score, entry, fields, hits in rows]
        payload = json.dumps([compact, method, semantic_status], separators=(',', ':')).encode()
        if len(payload) > MAX_BYTES:
            return
        with closing(sqlite3.connect(self.folder / 'pages.sqlite3', timeout=.25)) as db, db:
            now = time()
            db.execute('DELETE FROM rankings WHERE expires<=?', (now,))
            db.execute('INSERT OR REPLACE INTO rankings VALUES (?,?,?)', (key, now + TTL_SECONDS, payload))
            db.execute('DELETE FROM rankings WHERE rowid IN '
                       '(SELECT rowid FROM rankings ORDER BY rowid DESC LIMIT -1 OFFSET ?)', (MAX_ROWS,))
        self.status = 'miss'

    def get_or_compute(self, entries, signature, compute, terms):
        # A bounded set of lock files coalesces concurrent requests without holding
        # a SQLite transaction during embedding. Cache failure never retries compute().
        terms = sorted(terms)
        try:
            key = self._key(signature)
            self.folder.mkdir(exist_ok=True, parents=True)
            lock = FileLock(self.folder / (key[:2] + '.lock'), timeout=3)
            lock.acquire()
        except (OSError, Timeout):
            return compute()
        try:
            try:
                result = self._read(key, entries, terms)
            except (sqlite3.Error, ValueError, TypeError, KeyError, IndexError):
                return compute()
            if result is not None:
                self.status = 'hit'
                return result
            result = compute()
            try:
                self._write(key, result, terms)
            except (sqlite3.Error, ValueError, TypeError, KeyError):
                pass
            return result
        finally:
            lock.release()
