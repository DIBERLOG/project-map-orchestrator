"""Durable, local-only audit jobs in the Studio workspace database.

The scheduler supplies the trusted local audit callable. No provider, network
client, or automatic retry is selected here. A second, empty SQLite file acts
only as an OS-released worker mutex: an expired lease must never let a stalled
but still live callback overlap another GPU job.
"""
from contextlib import closing, contextmanager
from datetime import datetime, timezone
import json
from pathlib import Path
from .router import SPECIALIST_ROLES
import re
import sqlite3
import threading
import time
import uuid


MAX_ACTIVE = 32
MAX_RESULT_BYTES = 64 * 1024
MAX_LIST = 50
MAX_ATTEMPTS = 2
LEASE_SECONDS = 60
HEARTBEAT_SECONDS = 10
ROUTE_REASON = 'Локальный Qwen через Ollama. Облачные вызовы и автоповтор отключены.'
INTERRUPTED = 'Исполнитель прерван. Повтор возможен только вручную.'
FAILED = 'Локальный аудит не завершён. Проверьте Ollama, модель и доступ к проекту.'
INVALID_RESULT = 'Локальный аудит вернул неподдерживаемый или слишком большой результат.'
PUBLIC = 'id, folder, query, model, role, state, attempts, result, error, created, updated'


def _stamp(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat(timespec='milliseconds')


def _id(value):
    if type(value) is not int or not 0 < value <= 2**63 - 1:
        raise ValueError('Некорректный идентификатор.')
    return value


def _public(row):
    if row is None:
        raise ValueError('Задание не найдено в этом проекте.')
    item = {key: row[key] for key in PUBLIC.split(', ')}
    item['result'] = json.loads(item['result']) if item['result'] is not None else None
    item['route_reason'] = 'Локальная embeddinggemma. Облачные вызовы отключены.' if item['role']=='semantic_context' else ROUTE_REASON
    return item


class AuditQueue:
    def __init__(self, path):
        self.path = Path(path).resolve()
        self._mutex_path = self.path.with_name(self.path.name + '.audit-worker.lock')
        with self._tx(recover=False) as cx:
            cx.execute("""CREATE TABLE IF NOT EXISTS studio_audit_jobs (
                id INTEGER PRIMARY KEY, folder INTEGER NOT NULL REFERENCES folders(id),
                query TEXT NOT NULL, model TEXT NOT NULL, request_id TEXT NOT NULL,
                state TEXT NOT NULL CHECK(state IN
                    ('queued','running','result_ready','failed','interrupted','cancelled')),
                attempts INTEGER NOT NULL DEFAULT 0 CHECK(attempts BETWEEN 0 AND 2),
                result TEXT, error TEXT, created TEXT NOT NULL, updated TEXT NOT NULL,
                owner TEXT, expires REAL, UNIQUE(folder,request_id))""")
            if 'role' not in {row[1] for row in cx.execute('PRAGMA table_info(studio_audit_jobs)')}:
                cx.execute("ALTER TABLE studio_audit_jobs ADD COLUMN role TEXT NOT NULL DEFAULT 'audit'")
            cx.execute("""CREATE UNIQUE INDEX IF NOT EXISTS studio_audit_one_owner
                       ON studio_audit_jobs ((1)) WHERE owner IS NOT NULL""")
            cx.execute("""CREATE INDEX IF NOT EXISTS studio_audit_state
                       ON studio_audit_jobs (state,id)""")
            self._recover(cx)

    @staticmethod
    def _recover(cx):
        now = time.time()
        cx.execute("""UPDATE studio_audit_jobs
                   SET state=CASE WHEN state='cancelled' THEN state ELSE 'interrupted' END,
                       error=CASE WHEN state='cancelled' THEN NULL ELSE ? END,
                       owner=NULL, expires=NULL, updated=?
                   WHERE owner IS NOT NULL AND expires<=?""", (INTERRUPTED, _stamp(now), now))

    @contextmanager
    def _tx(self, recover=True):
        with closing(sqlite3.connect(self.path, timeout=5)) as cx, cx:
            cx.row_factory = sqlite3.Row
            cx.execute('PRAGMA foreign_keys=ON')
            cx.execute('BEGIN IMMEDIATE')
            if recover:
                self._recover(cx)
            yield cx

    @staticmethod
    def _row(cx, folder, job_id):
        return _public(cx.execute(f'SELECT {PUBLIC} FROM studio_audit_jobs WHERE folder=? AND id=?',
                                  (_id(folder), _id(job_id))).fetchone())

    @staticmethod
    def _capacity(cx):
        n = cx.execute("""SELECT count(*) FROM studio_audit_jobs
                       WHERE state IN ('queued','running') OR owner IS NOT NULL""").fetchone()[0]
        if n >= MAX_ACTIVE:
            raise ValueError('Очередь заполнена. Дождитесь завершения задания.')

    def enqueue(self, folder, query, model, request_id, role='audit'):
        _id(folder)
        if not isinstance(role, str) or role not in ('audit', 'semantic_context','recommendation_ai','evolution', *SPECIALIST_ROLES):
            raise ValueError('Unknown local role.')
        if not isinstance(query, str) or not query.strip() or len(query) > 300:
            raise ValueError('Введите непустую тему аудита длиной до 300 символов.')
        if role=='semantic_context':
            if model!='embeddinggemma:latest':raise ValueError('Нужна локальная embeddinggemma.')
        elif (not isinstance(model, str) or len(model) > 100 or 'cloud' in model
                or not re.fullmatch(r'qwen[a-z0-9._-]*:[a-z0-9._-]+', model)):
            raise ValueError('Нужна локальная модель Qwen.')
        if not isinstance(request_id, str) or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,128}', request_id):
            raise ValueError('Некорректный ключ запроса.')
        with self._tx() as cx:
            row = cx.execute('SELECT * FROM studio_audit_jobs WHERE folder=? AND request_id=?',
                             (folder, request_id)).fetchone()
            if row:
                if (query, model, role) != (row['query'], row['model'], row['role']):
                    raise ValueError('Этот ключ запроса уже использован для другой задачи.')
                return _public(row)
            if not cx.execute('SELECT 1 FROM folders WHERE id=?', (folder,)).fetchone():
                raise ValueError('Сначала выберите проект.')
            self._capacity(cx)
            stamp = _stamp(time.time())
            job_id = cx.execute("""INSERT INTO studio_audit_jobs
                                (folder,query,model,request_id,role,state,created,updated)
                                VALUES (?,?,?,?,?,'queued',?,?)""",
                                (folder, query, model, request_id, role, stamp, stamp)).lastrowid
            return self._row(cx, folder, job_id)

    def list(self, folder):
        with self._tx() as cx:
            return [_public(row) for row in cx.execute(
                f'SELECT {PUBLIC} FROM studio_audit_jobs WHERE folder=? ORDER BY id DESC LIMIT ?',
                (_id(folder), MAX_LIST))]

    def get(self, folder, job_id):
        with self._tx() as cx:
            return self._row(cx, folder, job_id)

    def cancel(self, folder, job_id):
        with self._tx() as cx:
            job = self._row(cx, folder, job_id)
            if job['state'] == 'cancelled':
                return job
            if job['state'] not in ('running', 'queued'):
                raise ValueError('Задание уже завершено.')
            # Keep ownership while a cancelled callback is still unwinding.
            cx.execute("UPDATE studio_audit_jobs SET state='cancelled', updated=? WHERE id=?",
                       (_stamp(time.time()), job_id))
            return self._row(cx, folder, job_id)

    def resume(self, folder, job_id):
        with self._tx() as cx:
            job = self._row(cx, folder, job_id)
            if job['role']=='evolution' or job['state'] not in ('failed', 'interrupted') or job['attempts'] >= MAX_ATTEMPTS:
                raise ValueError('Нельзя повторить задание: проверьте состояние и лимит попыток.')
            self._capacity(cx)
            cx.execute("""UPDATE studio_audit_jobs SET state='queued', error=NULL, updated=?
                       WHERE id=?""", (_stamp(time.time()), job_id))
            return self._row(cx, folder, job_id)

    def _claim(self, owner):
        with self._tx() as cx:
            if cx.execute('SELECT 1 FROM studio_audit_jobs WHERE owner IS NOT NULL').fetchone():
                return None
            row = cx.execute("""SELECT folder,id FROM studio_audit_jobs WHERE state='queued'
                             ORDER BY id LIMIT 1""").fetchone()
            if row is None:
                return None
            now = time.time()
            cx.execute("""UPDATE studio_audit_jobs SET state='running', attempts=attempts+1,
                       owner=?, expires=?, updated=? WHERE id=?""",
                       (owner, now + LEASE_SECONDS, _stamp(now), row['id']))
            return self._row(cx, row['folder'], row['id'])

    def _heartbeat(self, owner, stop):
        while not stop.wait(HEARTBEAT_SECONDS):
            try:
                with self._tx() as cx:
                    now = time.time()
                    if not cx.execute('UPDATE studio_audit_jobs SET expires=? WHERE owner=?',
                                      (now + LEASE_SECONDS, owner)).rowcount:
                        return
            except sqlite3.OperationalError:
                # A contended or unavailable ledger cannot extend ownership.
                # Recovery fences this callback out if it misses its deadline.
                continue

    def _finish(self, job, owner, state, result, error):
        with self._tx() as cx:
            # Fencing token rejects late results, including those from an
            # interrupted attempt which the user has since explicitly resumed.
            cx.execute("""UPDATE studio_audit_jobs
                       SET state=CASE WHEN state='cancelled' THEN state ELSE ? END,
                           result=CASE WHEN state='cancelled' THEN NULL ELSE ? END,
                           error=CASE WHEN state='cancelled' THEN NULL ELSE ? END,
                           updated=?, owner=NULL, expires=NULL WHERE owner=? AND id=?""",
                       (state, result, error, _stamp(time.time()), owner, job['id']))
            return self._row(cx, job['folder'], job['id'])

    def run_next(self, audit, specialist=None):
        """Run at most one queued job with the supplied local-only callback."""
        with closing(sqlite3.connect(self._mutex_path, timeout=0)) as gate:
            try:
                gate.execute('BEGIN IMMEDIATE')
            except sqlite3.OperationalError as exc:
                if getattr(exc, 'sqlite_errorcode', None) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                    return None
                raise
            owner = uuid.uuid4().hex
            job = self._claim(owner)
            if job is None:
                return None
            stop = threading.Event()
            beat = threading.Thread(target=self._heartbeat, args=(owner, stop), daemon=True)
            beat.start()
            try:
                try:
                    if job['role'] == 'audit':
                        value = audit(job['folder'], job['query'], job['model'])
                    elif job['role'] in ('semantic_context','recommendation_ai','evolution', *SPECIALIST_ROLES) and specialist is not None:
                        value = specialist(job['folder'], job['query'], job['model'], job['role'])
                    else:
                        raise ValueError('Unsupported local role.')
                except Exception:
                    # Provider exception text may contain paths, source, or credentials.
                    return self._finish(job, owner, 'failed', None, FAILED)
                try:
                    if not isinstance(value, dict):
                        raise ValueError
                    result = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(',', ':'))
                    if len(result.encode('utf-8')) > MAX_RESULT_BYTES:
                        raise ValueError
                except (ValueError, TypeError, RecursionError, OverflowError):
                    return self._finish(job, owner, 'failed', None, INVALID_RESULT)
                return self._finish(job, owner, 'result_ready', result, None)
            finally:
                stop.set()
                beat.join()
