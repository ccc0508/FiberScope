"""Durable public question records with session-owned submissions and legacy feedback."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import re
import secrets
import sqlite3
from uuid import uuid4

DEFAULT_HISTORY_TURNS = 4
DEFAULT_HISTORY_MAX_CHARS = 6000
_CITATION_REF_RE = re.compile(r'[ \t]*(?:\[\d+\]|［\d+］)+')


def sanitize_prior_answer(text: str) -> str:
    """Remove prior-turn inline citation tokens so old [n] indices never leak into new turns."""
    if not isinstance(text, str):
        return ''
    cleaned = _CITATION_REF_RE.sub('', text)
    cleaned = re.sub(r'[ \t]{2,}', ' ', cleaned)
    cleaned = re.sub(r' +([，。；：！？、,.;:!?）)])', r'\1', cleaned)
    return cleaned.strip()


def now():
    return datetime.now(timezone.utc).isoformat()


_LOCATION_SCHEMA = """CREATE TABLE IF NOT EXISTS qa_citation_locations (
    question_id TEXT PRIMARY KEY REFERENCES questions(id) ON DELETE CASCADE,
    locations_json TEXT NOT NULL
)"""


class HistoryStore:
    def __init__(self, path: Path):
        self.path = path

    @contextmanager
    def connection(self):
        conn = sqlite3.connect(self.path, timeout=5)
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA foreign_keys=ON')
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def initialize(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connection() as conn:
            conn.execute('PRAGMA journal_mode=WAL')
            conn.executescript('''
                CREATE TABLE IF NOT EXISTS sessions (
                    id TEXT PRIMARY KEY, created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS questions (
                    id TEXT PRIMARY KEY,
                    owner_id TEXT NOT NULL REFERENCES sessions(id),
                    request_key TEXT NOT NULL,
                    question TEXT NOT NULL,
                    status TEXT NOT NULL CHECK(status IN ('processing','answered','refused','failed','interrupted')),
                    created_at TEXT NOT NULL, completed_at TEXT,
                    latency_ms INTEGER, reason_code TEXT, error_status INTEGER,
                    result_json TEXT, configuration_json TEXT NOT NULL,
                    run_id TEXT,
                    conversation_id TEXT,
                    turn_index INTEGER NOT NULL DEFAULT 1,
                    parent_id TEXT,
                    UNIQUE(owner_id, request_key)
                );
                CREATE INDEX IF NOT EXISTS questions_owner_time ON questions(owner_id, created_at DESC, id DESC);
                CREATE INDEX IF NOT EXISTS questions_time ON questions(created_at DESC, id DESC);
                CREATE TABLE IF NOT EXISTS qa_recovery (
                    run_id TEXT PRIMARY KEY, phase TEXT NOT NULL, digest TEXT, updated REAL NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS feedback (
                    question_id TEXT PRIMARY KEY REFERENCES questions(id),
                    rating TEXT NOT NULL CHECK(rating IN ('helpful','inaccurate')),
                    tags_json TEXT NOT NULL, note TEXT NOT NULL, updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS conversations (
                    id TEXT PRIMARY KEY,
                    title TEXT,
                    deleted_at TEXT,
                    pinned_at TEXT
                );
            ''')
            columns = {row['name'] for row in conn.execute('PRAGMA table_info(questions)')}
            if 'pause_digest' not in columns:
                conn.execute('ALTER TABLE questions ADD COLUMN pause_digest TEXT')
            if 'active_since' not in columns:
                conn.execute('ALTER TABLE questions ADD COLUMN active_since TEXT')
            if 'run_id' not in columns:
                conn.execute('ALTER TABLE questions ADD COLUMN run_id TEXT')
            if 'conversation_id' not in columns:
                conn.execute('ALTER TABLE questions ADD COLUMN conversation_id TEXT')
            if 'turn_index' not in columns:
                conn.execute('ALTER TABLE questions ADD COLUMN turn_index INTEGER NOT NULL DEFAULT 1')
            if 'parent_id' not in columns:
                conn.execute('ALTER TABLE questions ADD COLUMN parent_id TEXT')
            conn.execute('UPDATE questions SET conversation_id = id WHERE conversation_id IS NULL')
            conn.execute(
                'CREATE INDEX IF NOT EXISTS questions_conversation_turn '
                'ON questions(conversation_id, turn_index ASC, created_at ASC, id ASC)'
            )

            # Keep original timestamps, ownership and turn content in questions.
            conn.execute('INSERT OR IGNORE INTO conversations(id) SELECT DISTINCT conversation_id FROM questions')
            conn.execute('''CREATE VIEW IF NOT EXISTS visible_questions AS
                SELECT q.* FROM questions q JOIN conversations c ON q.conversation_id=c.id
                WHERE c.deleted_at IS NULL''')
            conn.execute('''CREATE TRIGGER IF NOT EXISTS clear_qa_recovery
                AFTER UPDATE OF status ON questions WHEN NEW.status != 'processing'
                BEGIN DELETE FROM qa_recovery WHERE run_id=NEW.run_id; END''')
            conn.execute(_LOCATION_SCHEMA)
            conn.execute('PRAGMA user_version=5')

    def manage(self, conversation_id: str, action: str, title: str | None = None):
        with self.connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            row = conn.execute('SELECT * FROM conversations WHERE id=?', (conversation_id,)).fetchone()
            if not row or (row['deleted_at'] and action not in ('restore', 'delete')):
                return None
            if action == 'delete':
                if conn.execute("SELECT 1 FROM questions WHERE conversation_id=? AND status='processing'",
                                (conversation_id,)).fetchone():
                    raise ValueError('processing')
                conn.execute('UPDATE conversations SET deleted_at=coalesce(deleted_at, ?) WHERE id=?',
                             (now(), conversation_id))
            elif action == 'restore':
                conn.execute('UPDATE conversations SET deleted_at=NULL WHERE id=?', (conversation_id,))
            elif action == 'rename':
                conn.execute('UPDATE conversations SET title=? WHERE id=?', (title, conversation_id))
            elif action in ('pin', 'unpin'):
                conn.execute('UPDATE conversations SET pinned_at=? WHERE id=?',
                             (now() if action == 'pin' else None, conversation_id))
            else:
                raise ValueError('invalid_action')
            return dict(conn.execute('SELECT * FROM conversations WHERE id=?', (conversation_id,)).fetchone())

    def metadata(self, conversation_id: str):
        with self.connection() as conn:
            row = conn.execute('SELECT title,pinned_at FROM conversations WHERE id=? AND deleted_at IS NULL',
                               (conversation_id,)).fetchone()
            return dict(row) if row else None

    def recover(self, allow_agent=False):
        """Return at most one durable job. The process lock protects this scan."""
        with self.connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            stopped = [r[0] for r in conn.execute(
                "SELECT run_id FROM qa_recovery WHERE phase='cancelled'"
            ) if re.fullmatch(r'web-[0-9a-f]{32}', r[0] or '')]
            conn.execute("""UPDATE questions SET status='interrupted', reason_code='user_cancelled',
                completed_at=?, pause_digest=NULL WHERE status='processing' AND run_id IN
                (SELECT run_id FROM qa_recovery WHERE phase='cancelled')""", (now(),))
            # A manual resume can lose its API process before the worker starts.
            # Only the worker taking ownership can release this digest.
            conn.execute("""UPDATE questions SET status='interrupted', reason_code='resume_start_failed',
                active_since=NULL WHERE status='processing' AND pause_digest IS NOT NULL
                AND NOT EXISTS (SELECT 1 FROM qa_recovery WHERE run_id=questions.run_id)""")
            row = None
            if allow_agent:
                row = conn.execute("""SELECT q.* FROM visible_questions q
                    JOIN qa_recovery r ON r.run_id=q.run_id WHERE q.status='processing'
                    ORDER BY q.created_at DESC LIMIT 1""").fetchone()
                if row and not re.fullmatch(r'web-[0-9a-f]{32}', row['run_id']):
                    row = None
            conn.execute("""UPDATE questions SET status='interrupted', reason_code='service_restarted',
                completed_at=? WHERE status='processing' AND id!=?""", (now(), row['id'] if row else ''))
            return (dict(row) if row else None), stopped

    def request_cancel(self, run_id):
        # Persist intent before killing the worker, including during process startup.
        with self.connection() as conn:
            conn.execute("""INSERT INTO qa_recovery(run_id,phase,updated)
                VALUES(?, 'cancelled', 0) ON CONFLICT(run_id) DO UPDATE SET phase='cancelled'""", (run_id,))

    def interrupt(self, record_id, reason, elapsed):
        with self.connection() as conn:
            conn.execute("""UPDATE questions SET status='interrupted', reason_code=?, latency_ms=?,
                completed_at=?, active_since=NULL WHERE id=? AND status='processing'""",
                         (reason, elapsed, now(), record_id))

    def recovering(self, record_id, elapsed):
        with self.connection() as conn:
            conn.execute("""UPDATE questions SET reason_code='auto_recovering', latency_ms=?, active_since=?
                WHERE id=? AND status='processing'""", (elapsed, now(), record_id))

    def session(self, token: str | None):
        digest = sha256(token.encode()).hexdigest() if token and len(token) <= 128 else None
        with self.connection() as conn:
            if digest and conn.execute('SELECT 1 FROM sessions WHERE id=?', (digest,)).fetchone():
                return digest, None
            token = secrets.token_urlsafe(32)
            digest = sha256(token.encode()).hexdigest()
            conn.execute('INSERT INTO sessions VALUES (?,?)', (digest, now()))
        return digest, token

    @staticmethod
    def same_submission(existing, question: str, conversation_id: str | None) -> bool:
        # Root records get their own generated conversation ID after submission.
        requested_thread = existing['conversation_id'] if existing['parent_id'] else None
        return existing['question'] == question and requested_thread == conversation_id

    def create(self, owner: str, request_key: str, question: str, configuration: dict, *,
               run_id: str | None = None, conversation_id: str | None = None):
        with self.connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            existing = conn.execute('SELECT * FROM questions WHERE owner_id=? AND request_key=?',
                                    (owner, request_key)).fetchone()
            if existing is not None:
                if not conn.execute('SELECT 1 FROM visible_questions WHERE id=?', (existing['id'],)).fetchone():
                    raise LookupError('conversation_not_found')
                if not self.same_submission(existing, question, conversation_id):
                    raise ValueError('request_key_conflict')
                return self.decode(existing)

            rec_id = uuid4().hex
            if conversation_id:
                last = conn.execute(
                    'SELECT id, turn_index FROM visible_questions WHERE conversation_id=? '
                    'ORDER BY turn_index DESC, created_at DESC, id DESC LIMIT 1',
                    (conversation_id,),
                ).fetchone()
                if last is None:
                    raise LookupError('conversation_not_found')
                conv_id = conversation_id
                turn_index = int(last['turn_index'] or 1) + 1
                parent_id = last['id']
            else:
                conv_id = rec_id
                conn.execute('INSERT INTO conversations(id) VALUES (?)', (conv_id,))
                turn_index = 1
                parent_id = None

            conn.execute(
                'INSERT INTO questions '
                '(id,owner_id,request_key,question,status,created_at,configuration_json,run_id,conversation_id,turn_index,parent_id) '
                'VALUES (?,?,?,?,?,?,?,?,?,?,?)',
                (rec_id, owner, request_key, question, 'processing', now(),
                 json.dumps(configuration, ensure_ascii=False), run_id, conv_id, turn_index, parent_id),
            )
            row = conn.execute('SELECT * FROM questions WHERE id=?', (rec_id,)).fetchone()
            return self.decode(row)

    def get_run_id(self, record_id: str) -> str | None:
        with self.connection() as conn:
            row = conn.execute('SELECT run_id FROM questions WHERE id=?', (record_id,)).fetchone()
            return row['run_id'] if row and row['run_id'] else None

    def conversation_exists(self, conversation_id: str) -> bool:
        with self.connection() as conn:
            row = conn.execute('SELECT 1 FROM visible_questions WHERE conversation_id=? LIMIT 1', (conversation_id,)).fetchone()
            return row is not None

    def conversation_turns(self, conversation_id: str) -> list[dict]:
        with self.connection() as conn:
            rows = conn.execute(
                'SELECT * FROM visible_questions WHERE conversation_id=? '
                'ORDER BY turn_index ASC, created_at ASC, id ASC',
                (conversation_id,),
            ).fetchall()
            turns = []
            for row in rows:
                item = self.decode(row)
                feedback = conn.execute(
                    'SELECT rating,tags_json,note,updated_at FROM feedback WHERE question_id=?',
                    (item['id'],),
                ).fetchone()
                if feedback:
                    item['feedback'] = dict(feedback)
                    item['feedback']['tags'] = json.loads(item['feedback'].pop('tags_json'))
                turns.append(item)
            return turns

    def recent_completed_turns(self, conversation_id: str, *, before_record_id: str | None = None,
                               max_turns: int = DEFAULT_HISTORY_TURNS,
                               max_chars: int = DEFAULT_HISTORY_MAX_CHARS) -> list[dict]:
        """Return up to the last ``max_turns`` completed (answered/refused) turns within ``max_chars``."""
        if max_turns <= 0 or max_chars <= 0:
            return []
        with self.connection() as conn:
            cutoff_turn = None
            if before_record_id:
                current = conn.execute('SELECT turn_index FROM visible_questions WHERE id=?', (before_record_id,)).fetchone()
                if current is not None and current['turn_index'] is not None:
                    cutoff_turn = int(current['turn_index'])
            rows = conn.execute(
                "SELECT id, question, status, result_json, turn_index FROM visible_questions "
                "WHERE conversation_id=? AND status IN ('answered','refused') "
                "ORDER BY turn_index ASC, created_at ASC, id ASC",
                (conversation_id,),
            ).fetchall()

        candidates: list[dict] = []
        for row in rows:
            if before_record_id and row['id'] == before_record_id:
                continue
            turn_no = int(row['turn_index'] or 1)
            if cutoff_turn is not None and turn_no >= cutoff_turn:
                continue
            result_raw = row['result_json']
            if not result_raw:
                continue
            try:
                result = json.loads(result_raw)
            except ValueError:
                continue
            answer_text = sanitize_prior_answer(result.get('answer', ''))
            question_text = (row['question'] or '').strip()
            if not question_text or not answer_text:
                continue
            candidates.append({
                'turn_index': turn_no,
                'status': row['status'],
                'question': question_text,
                'answer': answer_text,
            })

        recent = candidates[-max_turns:]
        if not recent:
            return []

        # Enforce total character cap while prioritizing the most recent turns.
        selected: list[dict] = []
        used = 0
        for turn in reversed(recent):
            q_text = turn['question']
            a_text = turn['answer']
            turn_len = len(q_text) + len(a_text)
            remaining = max_chars - used
            if turn_len <= remaining:
                selected.append(turn)
                used += turn_len
            elif remaining > len(q_text) + 80:
                suffix = '…（前文已截断）'
                budget_for_answer = remaining - len(q_text) - len(suffix)
                trimmed = dict(turn, answer=a_text[:max(40, budget_for_answer)].rstrip() + suffix)
                selected.append(trimmed)
                used = max_chars
                break
            elif not selected and remaining > 80:
                # Even a single oversized turn still fits clipped to budget.
                q_clip = q_text[: min(len(q_text), remaining // 3)].rstrip()
                suffix = '…（前文已截断）'
                a_budget = max(40, remaining - len(q_clip) - len(suffix))
                selected.append(dict(turn, question=q_clip, answer=a_text[:a_budget].rstrip() + suffix))
                break
            else:
                break
        selected.reverse()
        return selected

    def by_key(self, owner: str, key: str):
        with self.connection() as conn:
            row = conn.execute('SELECT * FROM questions WHERE owner_id=? AND request_key=?', (owner, key)).fetchone()
            return self.decode(row) if row else None

    def paused_run(self, record_id):
        with self.connection() as conn:
            row = conn.execute("SELECT run_id, pause_digest FROM visible_questions WHERE id=? "
                               "AND status='interrupted' AND pause_digest IS NOT NULL", (record_id,)).fetchone()
            return tuple(row) if row else None

    def pause(self, record_id, checksum, latency_ms, reason='user_paused'):
        with self.connection() as conn:
            conn.execute("UPDATE questions SET status='interrupted', reason_code=?, latency_ms=?, "
                         "pause_digest=?, active_since=NULL WHERE id=? AND status='processing'",
                         (reason, latency_ms, checksum, record_id))

    def resume(self, record_id, checksum):
        with self.connection() as conn:
            return conn.execute("UPDATE questions SET status='processing', reason_code=NULL, "
                                "active_since=? WHERE id=? AND status='interrupted' "
                                "AND pause_digest=?", (now(), record_id, checksum)).rowcount == 1

    def end_pause(self, record_id):
        with self.connection() as conn:
            conn.execute("UPDATE questions SET reason_code='user_cancelled', completed_at=?, pause_digest=NULL "
                         "WHERE id=? AND status='interrupted' AND pause_digest IS NOT NULL", (now(), record_id))

    def has_paused_turn(self, conversation_id):
        with self.connection() as conn:
            return bool(conn.execute("SELECT 1 FROM questions WHERE conversation_id=? AND status='interrupted' AND pause_digest IS NOT NULL",
                                     (conversation_id,)).fetchone())

    def cancel(self, record_id: str, latency_ms: int):
        # Store the explicit user intent without rebuilding the legacy SQLite CHECK constraint.
        with self.connection() as conn:
            conn.execute("UPDATE questions SET status='interrupted', reason_code='user_cancelled', "
                         "completed_at=?, latency_ms=?, pause_digest=NULL WHERE id=? AND status='processing'",
                         (now(), latency_ms, record_id))

    @staticmethod
    def public_status(row):
        item = dict(row)
        if item.get('status') == 'interrupted' and item.get('reason_code') == 'user_cancelled':
            item['status'] = 'cancelled'
        elif item.get('status') == 'interrupted' and item.get('reason_code') in (
                'user_paused', 'resume_incompatible', 'resume_start_failed', 'recovery_limit'):
            item['status'] = 'paused'
        return item

    def citation_location(self, record_id, reference):
        with self.connection() as conn:
            row = conn.execute("SELECT locations_json FROM qa_citation_locations WHERE question_id=?",
                               (record_id,)).fetchone()
        return json.loads(row[0]).get(reference) if row else None

    _ACTIVE_VERSION_SQL = """
        SELECT 1 FROM questions
        WHERE json_extract(configuration_json, '$.paper_index_version')=?
          AND (status='processing' OR pause_digest IS NOT NULL OR
               (status='interrupted' AND reason_code IN
                ('user_paused','resume_incompatible','resume_start_failed','recovery_limit')))
        LIMIT 1
    """

    def archive_version(self, version, library, *, apply=True):
        """Return false while a job can resume. Include soft-deleted, restorable history."""
        from .citation_reader import capture_locations
        if not self.path.exists():
            return True
        # Read candidate rows and compute citation locations outside any write lock
        # so live Q&A submissions are never blocked by disk or snapshot SQLite I/O.
        with self.connection() as conn:
            if conn.execute(self._ACTIVE_VERSION_SQL, (version,)).fetchone():
                return False
            has_archive = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE name='qa_citation_locations'"
            ).fetchone()
            rows = conn.execute("""
                SELECT id, result_json FROM questions WHERE result_json IS NOT NULL
                AND json_extract(configuration_json, '$.paper_index_version')=?
            """ + (" AND id NOT IN (SELECT question_id FROM qa_citation_locations)" if has_archive else ""),
                (version,)).fetchall()
        archived = []
        for row in rows:
            citations = json.loads(row['result_json']).get('citations', [])
            locations = capture_locations(library, citations)
            if apply:
                archived.append((row['id'], json.dumps(locations, ensure_ascii=False)))
        if not apply:
            return True
        with self.connection() as conn:
            if not has_archive:
                conn.execute(_LOCATION_SCHEMA)
            conn.execute('BEGIN IMMEDIATE')
            if conn.execute(self._ACTIVE_VERSION_SQL, (version,)).fetchone():
                return False
            if archived:
                conn.executemany('INSERT OR IGNORE INTO qa_citation_locations VALUES (?,?)', archived)
            if conn.execute("""
                SELECT 1 FROM questions WHERE result_json IS NOT NULL
                AND json_extract(configuration_json, '$.paper_index_version')=?
                AND id NOT IN (SELECT question_id FROM qa_citation_locations)
                LIMIT 1
            """, (version,)).fetchone():
                return False
        return True

    def complete(self, record_id: str, result: dict, latency_ms: int, locations=None):
        with self.connection() as conn:
            changed = conn.execute("UPDATE questions SET status=?,pause_digest=NULL,result_json=?,configuration_json=?,completed_at=?,latency_ms=?,reason_code=?,error_status=? WHERE id=? AND status='processing'",
                         (result['status'], json.dumps(result, ensure_ascii=False), json.dumps(result.get('configuration', {}), ensure_ascii=False), now(), latency_ms, result.get('reason_code'), result.get('error_status'), record_id))
            if changed.rowcount and locations is not None:
                conn.execute('INSERT INTO qa_citation_locations VALUES (?,?)',
                             (record_id, json.dumps(locations, ensure_ascii=False)))

    def fail(self, record_id: str, reason: str, status: int, latency_ms: int):
        with self.connection() as conn:
            conn.execute("UPDATE questions SET status='failed',pause_digest=NULL,reason_code=?,error_status=?,completed_at=?,latency_ms=? WHERE id=? AND status='processing'",
                         (reason, status, now(), latency_ms, record_id))

    @staticmethod
    def decode(row):
        item = HistoryStore.public_status(row)
        item.pop('owner_id', None)
        item.pop('request_key', None)
        item.pop('run_id', None)
        item.pop('pause_digest', None)
        item['conversation_id'] = item.get('conversation_id') or item['id']
        item['turn_index'] = int(item.get('turn_index') or 1)
        item.setdefault('parent_id', None)
        result_json = item.pop('result_json')
        item['result'] = json.loads(result_json) if result_json else None
        item['configuration'] = json.loads(item.pop('configuration_json'))
        item['feedback'] = None
        return item

    def get(self, owner: str, record_id: str):
        with self.connection() as conn:
            row = conn.execute('SELECT * FROM visible_questions WHERE id=?', (record_id,)).fetchone()
            if not row:
                return None
            item = self.decode(row)
            feedback = conn.execute('SELECT rating,tags_json,note,updated_at FROM feedback WHERE question_id=?', (record_id,)).fetchone()
            if feedback:
                item['feedback'] = dict(feedback)
                item['feedback']['tags'] = json.loads(item['feedback'].pop('tags_json'))
            return item

    def list(self, owner: str, page: int, page_size: int, search: str):
        # Literal substring search: %, _ and SQL-looking strings are ordinary text.
        where = 'instr(lower(question),lower(?))>0'
        with self.connection() as conn:
            total = conn.execute(f'SELECT count(*) FROM visible_questions WHERE {where}', (search,)).fetchone()[0]
            rows = conn.execute(
                f'SELECT id,question,status,created_at,completed_at,latency_ms,reason_code,'
                f'COALESCE(conversation_id,id) AS conversation_id,'
                f'COALESCE(turn_index,1) AS turn_index,'
                f'parent_id,'
                f'(SELECT count(*) FROM visible_questions q2 WHERE COALESCE(q2.conversation_id,q2.id)=COALESCE(visible_questions.conversation_id,visible_questions.id)) AS turn_count '
                f'FROM visible_questions WHERE {where} ORDER BY created_at DESC,id DESC LIMIT ? OFFSET ?',
                (search, page_size, (page - 1) * page_size),
            ).fetchall()
        return {'data': [self.public_status(row) for row in rows], 'pagination': {'page': page, 'page_size': page_size, 'total': total, 'total_pages': (total + page_size - 1) // page_size}}

    def list_conversations(self, owner: str, page: int, page_size: int, search: str, deleted: bool = False):
        # Match on any turn or the custom title, then return the complete group's summary.
        match = '''
            SELECT c.id, c.title, c.pinned_at, c.deleted_at, count(*) AS turn_count,
                   min(q.turn_index) AS first_turn, max(q.turn_index) AS last_turn
            FROM conversations c JOIN questions q ON q.conversation_id=c.id
            WHERE (c.deleted_at IS NOT NULL)=?
            GROUP BY c.id
            HAVING instr(lower(coalesce(c.title,'')),lower(?))>0
                OR max(instr(lower(q.question),lower(?)))>0
        '''
        params = (int(deleted), search, search)
        with self.connection() as conn:
            conn.execute('BEGIN')
            total = conn.execute(f'SELECT count(*) FROM ({match})', params).fetchone()[0]
            # The active conversation may be off the first page when older threads are pinned.
            resume = None
            if not deleted and page == 1 and not search:
                resume = conn.execute("""
                    SELECT conversation_id FROM visible_questions
                    ORDER BY (status='processing') DESC, created_at DESC, id DESC LIMIT 1
                """).fetchone()
            rows = conn.execute(f'''
                WITH conv AS ({match})
                SELECT last_q.id, first_q.question, last_q.question AS latest_question,
                       last_q.status, last_q.created_at, first_q.created_at AS started_at,
                       last_q.completed_at, last_q.latency_ms, last_q.reason_code,
                       c.id AS conversation_id, last_q.turn_index, last_q.parent_id,
                       c.turn_count, c.title, c.pinned_at, c.deleted_at
                FROM conv c
                JOIN questions first_q ON first_q.conversation_id=c.id AND first_q.turn_index=c.first_turn
                JOIN questions last_q ON last_q.conversation_id=c.id AND last_q.turn_index=c.last_turn
                ORDER BY c.deleted_at DESC, c.pinned_at DESC, last_q.created_at DESC, last_q.id DESC
                LIMIT ? OFFSET ?
            ''', (*params, page_size, (page - 1) * page_size)).fetchall()
        return {'data': [self.public_status(row) for row in rows],
                'resume_conversation_id': resume['conversation_id'] if resume else None,
                'pagination': {'page': page, 'page_size': page_size, 'total': total,
                               'total_pages': (total + page_size - 1) // page_size}}

    def feedback(self, owner: str, record_id: str, rating: str, tags: list[str], note: str):
        """Legacy test helper retained for historical feedback compatibility; HTTP feedback API is retired."""
        with self.connection() as conn:
            row = conn.execute('SELECT status FROM questions WHERE id=? AND owner_id=?', (record_id, owner)).fetchone()
            if not row:
                return None
            if row['status'] not in ('answered', 'refused'):
                raise ValueError('unfinished')
            updated = now()
            conn.execute('INSERT INTO feedback VALUES (?,?,?,?,?) ON CONFLICT(question_id) DO UPDATE SET rating=excluded.rating,tags_json=excluded.tags_json,note=excluded.note,updated_at=excluded.updated_at',
                         (record_id, rating, json.dumps(tags), note, updated))
        return {'rating': rating, 'tags': tags, 'note': note, 'updated_at': updated}

    def export(self, owner: str | None = None):
        # A read transaction gives this streamed export a stable snapshot, including feedback.
        with self.connection() as conn:
            conn.execute('BEGIN')
            # The offline exporter also accepts older backups before the API has
            # migrated them. Never mutate a backup or bypass existing tombstones.
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            source = 'visible_questions' if 'conversations' in tables else 'questions'
            where = ' WHERE owner_id=?' if owner else ''
            rows = conn.execute(f'SELECT * FROM {source}{where} ORDER BY created_at,id', (owner,) if owner else ())
            for row in rows:
                item = self.decode(row)
                if 'feedback' in tables:
                    feedback = conn.execute(
                        'SELECT rating,tags_json,note,updated_at FROM feedback WHERE question_id=?',
                        (item['id'],),
                    ).fetchone()
                    if feedback:
                        item['feedback'] = dict(feedback)
                        item['feedback']['tags'] = json.loads(item['feedback'].pop('tags_json'))
                yield json.dumps({'schema_version': 1, **item}, ensure_ascii=False) + '\n'
