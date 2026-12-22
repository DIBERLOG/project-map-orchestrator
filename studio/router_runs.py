"""Private Studio execution journal. No input-text column and no provider calls.

Only the thread which won begin() can finish or link an unexpired claim. An
unlinked ambiguous attempt is terminal on expiry, not a reason to retry a paid
call. Local audit jobs keep their own lifecycle, result and explicit retry gate.
A false begin() means DO NOT dispatch, even if an earlier worker has vanished.
"""
from contextlib import closing, contextmanager
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import sqlite3
import threading
import time
import uuid


LEASE_SECONDS = 180
MAX_RESULT = 256 * 1024
MAX_PLAN = 16 * 1024
MAX_LIST = 50
PLAN = frozenset('kind mode preference provider action state reason code model requires_approval external_calls alternatives'.split())
ALT = frozenset('provider action state reason code'.split())
USAGE = frozenset('input_tokens output_tokens total_tokens external_calls elapsed_ms'.split())
AUDIT_STATES = {'queued', 'running', 'cancelled', 'failed', 'interrupted', 'result_ready'}
TERMINALS = {'result_ready', 'failed', 'interrupted', 'handoff_ready', 'blocked'}
ERRORS = {
    'failed': 'Не удалось завершить маршрут; автоматический повтор выключен.',
    'interrupted': 'Результат попытки не подтверждён; автоматического повтора не будет.',
    'blocked': 'Выполнение остановлено правилами маршрута.',
}
META = 'id,folder,request_id,plan,payload_hash,state,job_id,error,usage,created,updated'
PRIVATE_KEYS = re.compile(r'(?i)^(?:api[_-]?key|token|password|authorization|access[_-]?token|'
                          r'refresh[_-]?token|private[_-]?key|credentials?|raw[_-]?input|raw[_-]?request)$')
SECRET = re.compile(r'(?i)\bsk-[a-z0-9_-]{16,}|-----BEGIN [^-\r\n]*PRIVATE KEY-----|'
                    r'\bbearer\s+[a-z0-9._~+/-]{12,}|\b(?:api[_-]?key|password|access[_-]?token)\s*[:=]\s*[^\s,;}]+')
REDACTED = '[скрыто]'


def _id(n):
    if type(n) is not int or not 1 <= n < 2**63:
        raise ValueError('Некорректный идентификатор.')
    return n


def _stamp(t):
    return datetime.fromtimestamp(t, timezone.utc).isoformat(timespec='milliseconds')


def _json(obj, limit):
    if type(obj) is not dict:
        raise ValueError('Ожидался объект JSON.')
    out = bytearray()
    try:
        encoder = json.JSONEncoder(sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(',', ':'))
        for chunk in encoder.iterencode(obj):
            if len(chunk) > limit - len(out):
                raise ValueError
            out.extend(chunk.encode('utf-8'))
            if len(out) > limit:
                raise ValueError
        return out.decode('utf-8')
    except (ValueError, TypeError, RecursionError, OverflowError):
        raise ValueError('Некорректный или слишком большой JSON.') from None


def _plan(value):
    # Textual reasons are produced by server policy, never supplied by a user
    # or by an LLM. No raw text, kwargs, or arbitrary nested metadata accepted.
    if type(value) is not dict or set(value) != PLAN:
        raise ValueError('Некорректные поля плана.')
    options = value['alternatives']
    if (type(options) is not list or len(options) > 16 or type(value['requires_approval']) is not bool
            or type(value['external_calls']) is not int or not 0 <= value['external_calls'] <= 1024):
        raise ValueError('Некорректный план.')
    for entry, fields in [(value, PLAN)] + [(item, ALT) for item in options]:
        if type(entry) is not dict or set(entry) != fields:
            raise ValueError('Некорректные поля маршрута.')
        for key in fields - {'alternatives', 'requires_approval', 'external_calls'}:
            v = entry[key]
            if v is None and key in ('model', 'provider', 'action'):
                continue
            if type(v) is not str or len(v) > (1000 if key == 'reason' else 160) or SECRET.search(v):
                raise ValueError('Некорректные метаданные маршрута.')
    return _json(value, MAX_PLAN)


def _usage(value):
    if value is None:
        return '{}'
    if (type(value) is not dict or not value.keys() <= USAGE
            or any(v is not None and (type(v) is not int or not 0 <= v <= 2**53 - 1) for v in value.values())):
        raise ValueError('Некорректные показатели использования.')
    return _json(value, 1024)


def _result(value):
    if value is None:
        return None
    budget = MAX_RESULT

    def safe(v, depth):
        nonlocal budget
        budget -= 1
        if budget < 0 or depth > 64:
            raise ValueError('Слишком большой или вложенный результат.')
        if type(v) is str:
            budget -= len(v)
            if budget < 0:
                raise ValueError('Слишком большой результат.')
            return REDACTED if SECRET.search(v) else v
        if type(v) is list:
            return [safe(child, depth + 1) for child in v]
        if type(v) is dict:
            out = {}
            for k, item in v.items():
                if type(k) is not str or len(k) > 4096 or SECRET.search(k):
                    raise ValueError('Некорректное поле результата.')
                budget -= len(k)
                if budget < 0:
                    raise ValueError('Слишком большой результат.')
                out[k] = REDACTED if PRIVATE_KEYS.fullmatch(k) else safe(item, depth + 1)
            return out
        if v is None or type(v) in (bool, float) or (type(v) is int and v.bit_length() <= 128):
            return v
        raise ValueError('Некорректный результат.')

    return _json(safe(value, 0), MAX_RESULT)


def _row(record):
    if record is None:
        raise ValueError('Запуск не найден в выбранной папке.')
    return {k: (json.loads(record[k]) if k in ('plan', 'usage', 'result') and record[k] is not None
                else record[k]) for k in record.keys()}


class RouterRuns:
    def __init__(self, path):
        self.path = Path(path).resolve()
        self._local = threading.local()
        # Open mode=rw: a typo must not create another DB / initialize legacy storage.
        uri = self.path.as_uri()
        with closing(sqlite3.connect(uri + '?mode=ro&immutable=1', uri=True)) as probe:
            # Reject a legacy database before acquiring even a reserved write
            # lock or asking SQLite to create/truncate any WAL sidecars there.
            if not {'id', 'root', 'name'} <= {r[1] for r in probe.execute('PRAGMA table_info(folders)')}:
                raise ValueError('Нужна существующая рабочая база Studio, а не PMAP.')
        self._uri = uri + '?mode=rw'
        with self._tx(recover=False) as cx:
            columns = {r[1] for r in cx.execute('PRAGMA table_info(folders)')}
            if not {'id', 'root', 'name'} <= columns:
                raise ValueError('Нужна существующая рабочая база Studio, а не PMAP.')
            cx.execute("""CREATE TABLE IF NOT EXISTS studio_router_runs (
                id INTEGER PRIMARY KEY, folder INTEGER NOT NULL REFERENCES folders(id),
                request_id TEXT NOT NULL, plan TEXT NOT NULL, payload_hash TEXT NOT NULL,
                state TEXT NOT NULL CHECK(state IN ('planned','running','queued','result_ready','failed',
                    'interrupted','handoff_ready','blocked','cancelled')),
                job_id INTEGER UNIQUE, result TEXT, error TEXT, usage TEXT NOT NULL DEFAULT '{}',
                created TEXT NOT NULL, updated TEXT NOT NULL, claim TEXT, expires REAL,
                UNIQUE(folder,request_id))""")
            cx.execute("""CREATE INDEX IF NOT EXISTS studio_run_history ON studio_router_runs(folder,id DESC)""")
            cx.execute("""CREATE INDEX IF NOT EXISTS studio_run_expiry ON studio_router_runs(expires)
                       WHERE expires IS NOT NULL""")
            self._recover(cx)

    @staticmethod
    def _recover(cx):
        now = time.time()
        cx.execute("""UPDATE studio_router_runs SET state='interrupted', error=?, claim=NULL, expires=NULL, updated=?
                   WHERE expires IS NOT NULL AND expires<=? AND state='running' AND job_id IS NULL""",
                   (ERRORS['interrupted'], _stamp(now), now))

    @contextmanager
    def _tx(self, recover=True):
        with closing(sqlite3.connect(self._uri, uri=True, timeout=5)) as cx, cx:
            cx.row_factory = sqlite3.Row
            cx.execute('PRAGMA foreign_keys=ON')
            cx.execute('BEGIN IMMEDIATE')
            if recover:
                self._recover(cx)
            yield cx

    @staticmethod
    def _get(cx, folder, run_id):
        return _row(cx.execute(f'SELECT {META},result FROM studio_router_runs WHERE folder=? AND id=?',
                               (_id(folder), _id(run_id))).fetchone())

    def _claims(self):
        if not hasattr(self._local, 'claims'):
            self._local.claims = {}
        return self._local.claims

    def create(self, folder, request_id, plan, payload_hash):
        _id(folder)
        if (not isinstance(request_id, str) or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,128}', request_id)
                or SECRET.search(request_id)):
            raise ValueError('Некорректный ключ запроса.')
        if not isinstance(payload_hash, str) or not re.fullmatch(r'[0-9a-f]{64}', payload_hash):
            raise ValueError('Некорректный отпечаток запроса.')
        encoded = _plan(plan)
        with self._tx() as cx:
            if not cx.execute('SELECT 1 FROM folders WHERE id=?', (folder,)).fetchone():
                raise ValueError('Сначала зарегистрируйте папку в Studio.')
            row = cx.execute('SELECT id,plan,payload_hash FROM studio_router_runs WHERE folder=? AND request_id=?',
                             (folder, request_id)).fetchone()
            if row:
                if encoded != row['plan'] or payload_hash != row['payload_hash']:
                    raise ValueError('Этот ключ запроса уже принадлежит другому маршруту.')
                return self._get(cx, folder, row['id'])
            stamp = _stamp(time.time())
            run_id = cx.execute("""INSERT INTO studio_router_runs
                    (folder,request_id,plan,payload_hash,state,created,updated) VALUES(?,?,?,?,'planned',?,?)""",
                                (folder, request_id, encoded, payload_hash, stamp, stamp)).lastrowid
            return self._get(cx, folder, run_id)

    def get(self, folder, id):
        with self._tx() as cx:
            return self._get(cx, folder, id)

    def list(self, folder):
        with self._tx() as cx:
            return [_row(r) for r in cx.execute(
                f'SELECT {META} FROM studio_router_runs WHERE folder=? ORDER BY id DESC LIMIT ?',
                (_id(folder), MAX_LIST))]

    def begin(self, folder, id):
        folder, id = _id(folder), _id(id)
        token = uuid.uuid4().hex
        with self._tx() as cx:
            now = time.time()
            updated = cx.execute("""UPDATE studio_router_runs SET state='running', claim=?, expires=?, updated=?
                                WHERE folder=? AND id=? AND state='planned' AND job_id IS NULL""",
                                (token, now + LEASE_SECONDS, _stamp(now), folder, id)).rowcount
            if not updated:
                self._get(cx, folder, id)  # foreign / nonexistent is not a valid duplicate
                return False
        self._claims()[folder, id] = token
        return True

    def _owner(self, cx, folder, id):
        token = self._claims().get((folder, id))
        row = cx.execute('SELECT state,claim FROM studio_router_runs WHERE folder=? AND id=?',
                         (_id(folder), _id(id))).fetchone()
        if token is not None and row and row['state'] == 'interrupted' and row['claim'] is None:
            # The original worker came back after its lease. It can observe
            # the terminal interruption but must never store a late result.
            return False
        if not (token is not None and row and row['state'] == 'running' and row['claim'] == token):
            raise ValueError('У этого исполнителя нет действующего права завершить запуск.')
        return True

    def finish(self, folder, id, state, result=None, error=None, usage=None):
        if not isinstance(state, str) or state not in TERMINALS:
            raise ValueError('Некорректное конечное состояние.')
        # Never persist arbitrary error text (or the repr of a provider exception).
        # The safe reason is predetermined by the state, not by caller strings.
        with self._tx() as cx:
            if self._owner(cx, folder, id):
                encoded = _result(result) if state in ('result_ready', 'handoff_ready') else None
                cx.execute("""UPDATE studio_router_runs SET state=?, result=?, error=?, usage=?, claim=NULL,
                           expires=NULL, updated=? WHERE folder=? AND id=?""",
                           (state, encoded, ERRORS.get(state), _usage(usage), _stamp(time.time()), folder, id))
            record = self._get(cx, folder, id)
        self._claims().pop((folder, id), None)
        return record

    def link_audit(self, folder, id, job_id):
        job_id = _id(job_id)
        with self._tx() as cx:
            if self._owner(cx, folder, id):
                if not cx.execute("SELECT 1 FROM sqlite_schema WHERE name='studio_audit_jobs' AND type='table'").fetchone():
                    raise ValueError('Локальная очередь не настроена.')
                if not cx.execute('SELECT 1 FROM studio_audit_jobs WHERE id=? AND folder=?',
                                  (job_id, folder)).fetchone():
                    raise ValueError('Задача аудита не найдена в этом проекте.')
                try:
                    cx.execute("""UPDATE studio_router_runs SET state='queued', job_id=?, claim=NULL,
                               expires=NULL, updated=? WHERE folder=? AND id=?""",
                               (job_id, _stamp(time.time()), folder, id))
                except sqlite3.IntegrityError:
                    raise ValueError('Задача аудита уже связана с другим маршрутом.') from None
            record = self._get(cx, folder, id)
        self._claims().pop((folder, id), None)
        return record

    def sync_audit(self, folder, id, state, usage=None, error=None):
        if not isinstance(state, str) or state not in AUDIT_STATES:
            raise ValueError('Некорректное состояние локального аудита.')
        with self._tx() as cx:
            old = self._get(cx, folder, id)
            if old['job_id'] is None:
                raise ValueError('Маршрут не связан с локальным заданием.')
            actual = cx.execute("""SELECT job.state AS state FROM studio_router_runs AS run
                                JOIN studio_audit_jobs AS job ON job.id=run.job_id AND job.folder=run.folder
                                WHERE run.folder=? AND run.id=?""", (_id(folder), _id(id))).fetchone()
            if actual is None or actual['state'] not in AUDIT_STATES:
                raise ValueError('У маршрута нет доступного связанного локального задания.')
            current = actual['state']
            # The authoritative queue can explicitly resume failed/interrupted
            # jobs. A stale poll cannot rewind it, or copy usage from an old attempt.
            stats = (_usage(usage) if state == current and usage is not None else
                     _usage(old['usage']) if old['state'] == current else '{}')
            if current != 'result_ready':
                stats = '{}'
            error_text = ERRORS.get(current)
            if (old['state'], old['usage'], old['error']) != (current, json.loads(stats), error_text):
                cx.execute("""UPDATE studio_router_runs SET state=?, error=?, usage=?, updated=?
                           WHERE folder=? AND id=?""",
                           (current, error_text, stats, _stamp(time.time()), folder, id))
            return self._get(cx, folder, id)
