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
                CREATE TABLE IF NOT EXISTS feedback (
                    question_id TEXT PRIMARY KEY REFERENCES questions(id),
                    rating TEXT NOT NULL CHECK(rating IN ('helpful','inaccurate')),
                    tags_json TEXT NOT NULL, note TEXT NOT NULL, updated_at TEXT NOT NULL
                );
                PRAGMA user_version=2;
            ''')
            columns = {row['name'] for row in conn.execute('PRAGMA table_info(questions)')}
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

    def recover(self):
        with self.connection() as conn:
            conn.execute("UPDATE questions SET status='interrupted', reason_code='service_restarted', completed_at=? WHERE status='processing'", (now(),))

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
            existing = conn.execute('SELECT * FROM questions WHERE owner_id=? AND request_key=?',
                                    (owner, request_key)).fetchone()
            if existing is not None:
                if not self.same_submission(existing, question, conversation_id):
                    raise ValueError('request_key_conflict')
                return self.decode(existing)

            rec_id = uuid4().hex
            if conversation_id:
                last = conn.execute(
                    'SELECT id, turn_index FROM questions WHERE conversation_id=? '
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
            row = conn.execute('SELECT 1 FROM questions WHERE conversation_id=? LIMIT 1', (conversation_id,)).fetchone()
            return row is not None

    def conversation_turns(self, conversation_id: str) -> list[dict]:
        with self.connection() as conn:
            rows = conn.execute(
                'SELECT * FROM questions WHERE conversation_id=? '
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
                current = conn.execute('SELECT turn_index FROM questions WHERE id=?', (before_record_id,)).fetchone()
                if current is not None and current['turn_index'] is not None:
                    cutoff_turn = int(current['turn_index'])
            rows = conn.execute(
                "SELECT id, question, status, result_json, turn_index FROM questions "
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

    def complete(self, record_id: str, result: dict, latency_ms: int):
        with self.connection() as conn:
            conn.execute("UPDATE questions SET status=?,result_json=?,configuration_json=?,completed_at=?,latency_ms=?,reason_code=?,error_status=? WHERE id=? AND status='processing'",
                         (result['status'], json.dumps(result, ensure_ascii=False), json.dumps(result.get('configuration', {}), ensure_ascii=False), now(), latency_ms, result.get('reason_code'), result.get('error_status'), record_id))

    def fail(self, record_id: str, reason: str, status: int, latency_ms: int):
        with self.connection() as conn:
            conn.execute("UPDATE questions SET status='failed',reason_code=?,error_status=?,completed_at=?,latency_ms=? WHERE id=? AND status='processing'",
                         (reason, status, now(), latency_ms, record_id))

    @staticmethod
    def decode(row):
        item = dict(row)
        item.pop('owner_id', None)
        item.pop('request_key', None)
        item.pop('run_id', None)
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
            row = conn.execute('SELECT * FROM questions WHERE id=?', (record_id,)).fetchone()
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
            total = conn.execute(f'SELECT count(*) FROM questions WHERE {where}', (search,)).fetchone()[0]
            rows = conn.execute(
                f'SELECT id,question,status,created_at,completed_at,latency_ms,reason_code,'
                f'COALESCE(conversation_id,id) AS conversation_id,'
                f'COALESCE(turn_index,1) AS turn_index,'
                f'parent_id,'
                f'(SELECT count(*) FROM questions q2 WHERE COALESCE(q2.conversation_id,q2.id)=COALESCE(questions.conversation_id,questions.id)) AS turn_count '
                f'FROM questions WHERE {where} ORDER BY created_at DESC,id DESC LIMIT ? OFFSET ?',
                (search, page_size, (page - 1) * page_size),
            ).fetchall()
        return {'data': [dict(row) for row in rows], 'pagination': {'page': page, 'page_size': page_size, 'total': total, 'total_pages': (total + page_size - 1) // page_size}}

    def list_conversations(self, owner: str, page: int, page_size: int, search: str):
        """List distinct conversations ordered by most recent turn activity, matching search across any turn."""
        with self.connection() as conn:
            total = conn.execute(
                '''
                SELECT count(*) FROM (
                    SELECT COALESCE(conversation_id, id) AS conv_id
                    FROM questions
                    GROUP BY COALESCE(conversation_id, id)
                    HAVING max(CASE WHEN instr(lower(question), lower(?)) > 0 THEN 1 ELSE 0 END) = 1
                )
                ''',
                (search,),
            ).fetchone()[0]
            rows = conn.execute(
                '''
                WITH conv AS (
                    SELECT
                        COALESCE(conversation_id, id) AS conv_id,
                        count(*) AS turn_count
                    FROM questions
                    GROUP BY COALESCE(conversation_id, id)
                    HAVING max(CASE WHEN instr(lower(question), lower(?)) > 0 THEN 1 ELSE 0 END) = 1
                ),
                ranked AS (
                    SELECT
                        q.id, q.question, q.status, q.created_at, q.completed_at,
                        q.latency_ms, q.reason_code, q.turn_index, q.parent_id,
                        COALESCE(q.conversation_id, q.id) AS conv_id,
                        ROW_NUMBER() OVER (
                            PARTITION BY COALESCE(q.conversation_id, q.id)
                            ORDER BY COALESCE(q.turn_index, 1) ASC, q.created_at ASC, q.id ASC
                        ) AS rn_first,
                        ROW_NUMBER() OVER (
                            PARTITION BY COALESCE(q.conversation_id, q.id)
                            ORDER BY COALESCE(q.turn_index, 1) DESC, q.created_at DESC, q.id DESC
                        ) AS rn_last
                    FROM questions q
                    JOIN conv c ON c.conv_id = COALESCE(q.conversation_id, q.id)
                )
                SELECT
                    last_q.id AS id,
                    first_q.question AS question,
                    last_q.question AS latest_question,
                    last_q.status AS status,
                    last_q.created_at AS created_at,
                    first_q.created_at AS started_at,
                    last_q.completed_at AS completed_at,
                    last_q.latency_ms AS latency_ms,
                    last_q.reason_code AS reason_code,
                    c.conv_id AS conversation_id,
                    COALESCE(last_q.turn_index, 1) AS turn_index,
                    last_q.parent_id AS parent_id,
                    c.turn_count AS turn_count
                FROM conv c
                JOIN ranked first_q ON first_q.conv_id = c.conv_id AND first_q.rn_first = 1
                JOIN ranked last_q ON last_q.conv_id = c.conv_id AND last_q.rn_last = 1
                ORDER BY last_q.created_at DESC, last_q.id DESC
                LIMIT ? OFFSET ?
                ''',
                (search, page_size, (page - 1) * page_size),
            ).fetchall()
        return {'data': [dict(row) for row in rows], 'pagination': {'page': page, 'page_size': page_size, 'total': total, 'total_pages': (total + page_size - 1) // page_size}}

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
            rows = conn.execute('SELECT * FROM questions' + (' WHERE owner_id=?' if owner else '') + ' ORDER BY created_at,id', (owner,) if owner else ())
            for row in rows:
                item = self.decode(row)
                feedback = conn.execute('SELECT rating,tags_json,note,updated_at FROM feedback WHERE question_id=?', (item['id'],)).fetchone()
                if feedback:
                    item['feedback'] = dict(feedback)
                    item['feedback']['tags'] = json.loads(item['feedback'].pop('tags_json'))
                yield json.dumps({'schema_version': 1, **item}, ensure_ascii=False) + '\n'
