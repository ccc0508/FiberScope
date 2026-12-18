"""Durable hand-off between the website and its single-agent child.

Only a committed boundary can authorize another dispatch. The worker owns the
per-run lock until it exits, including when its HTTP server dies first.
"""
from contextlib import contextmanager
from hashlib import sha256
import sqlite3
from time import time

from filelock import FileLock


def execution_lock(folder):
    return FileLock(str(folder / 'agent.lock'))


def checksum(path):
    with path.open('rb') as file:
        return sha256(file.read()).hexdigest()


class RecoveryJournal:
    def __init__(self, db, run_id):
        self.db = db
        self.run_id = run_id

    @contextmanager
    def connection(self):
        db = sqlite3.connect(self.db.resolve().as_uri() + '?mode=rw', uri=True, timeout=5)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def read(self):
        with self.connection() as db:
            row = db.execute('SELECT * FROM qa_recovery WHERE run_id=?', (self.run_id,)).fetchone()
            return dict(row) if row else None

    def begin(self, previous):
        with self.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute("SELECT id,pause_digest FROM questions WHERE status='processing' AND run_id=?",
                             (self.run_id,)).fetchone()
            if not row:
                raise RuntimeError('Run is no longer active')
            existing = db.execute("SELECT phase,digest FROM qa_recovery WHERE run_id=?",
                                  (self.run_id,)).fetchone()
            if existing:
                if not previous or existing['phase'] != 'resuming' or existing['digest'] != previous:
                    raise RuntimeError('Run already claimed or cancelled')
                return
            if previous != row['pause_digest']:
                raise RuntimeError('Missing or changed resume authorization')
            if previous:
                db.execute('UPDATE questions SET pause_digest=NULL WHERE id=?', (row['id'],))
            db.execute('INSERT INTO qa_recovery(run_id,phase,digest,updated) VALUES(?,?,?,?)',
                       (self.run_id, 'restoring' if previous else 'starting', previous, time()))

    def mark(self, phase, path=None):
        # Retire the old authorization before sending anything to a provider.
        value = checksum(path) if path else None
        with self.connection() as db:
            updated = db.execute("""UPDATE qa_recovery SET phase=?,digest=?,updated=?
                WHERE run_id=? AND phase!='cancelled'""", (phase, value, time(), self.run_id))
            if updated.rowcount != 1:
                raise RuntimeError('Run was stopped')

    def claim(self, expected):
        with self.connection() as db:
            return db.execute("""UPDATE qa_recovery SET phase='resuming', attempts=attempts+1
                WHERE run_id=? AND phase='ready' AND digest=? AND attempts=0""",
                              (self.run_id, expected)).rowcount == 1
