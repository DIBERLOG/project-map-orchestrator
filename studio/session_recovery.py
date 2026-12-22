"""Versioned, metadata-only Studio session bookmarks. Never resume or execute work.

No query, title, source/result, error, route plan, claim token, consent or key is
read into session storage. Restoring chooses the current goal by ID (if present)
and records a fresh view. Previous evidence and approvals are NOT transferable.
"""
from contextlib import closing, contextmanager
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
import time

MAX_ITEMS, MAX_HISTORY, MAX_BYTES = 32, 50, 48 * 1024
GROUPS = ('goals', 'runs', 'jobs')
GOAL_STATES = {'active','paused','done'}
RUN_STATES = {'planned','running','queued','result_ready','failed','interrupted','handoff_ready','blocked','cancelled'}
JOB_STATES = {'queued','running','result_ready','failed','interrupted','cancelled'}
EVENTS = {'start','checkpoint','restore'}
HEAD = 'id,folder,version,created,updated,event,checkpoint_version,goal_id'


class SessionConflict(ValueError):
    """The owner is looking at an older version; mutations must not overwrite it."""


def _positive_id(x):
    if type(x) is not int or not 1 <= x < 2**63:
        raise ValueError('Некорректный идентификатор или версия.')
    return x


def _number(x):
    return type(x) is int and 0 <= x < 2**63


def _state(x, allowed):
    return x if type(x) is str and x in allowed else 'unknown'


def _utc():
    return datetime.now(timezone.utc).isoformat(timespec='milliseconds')


def _payload(view):
    raw = json.dumps(view, sort_keys=True, separators=(',', ':'), allow_nan=False).encode('ascii')
    if len(raw) > MAX_BYTES:
        raise ValueError('Срез сессии превышает допустимый размер.')
    return raw, hashlib.sha256(raw).hexdigest()


def _goal_view(row):
    if row is None:
        return None
    cp = row['checkpoint_version']
    return dict(id=_positive_id(row['id']), version=_positive_id(row['version']),
                state=_state(row['state'], GOAL_STATES), checkpoint_version=_positive_id(cp) if cp is not None else None)


def _require_folder(db, folder):
    if not db.execute('SELECT 1 FROM folders WHERE id=?', (_positive_id(folder),)).fetchone():
        raise ValueError('Выберите зарегистрированную папку Studio.')


def _snapshot(db, folder, focus_id):
    _require_folder(db, folder)
    now = time.time()
    available = {r[0] for r in db.execute("""SELECT name FROM sqlite_schema WHERE type='table' AND
                 name IN ('studio_router_runs','studio_audit_jobs')""")}
    has_runs, has_jobs = 'studio_router_runs' in available, 'studio_audit_jobs' in available
    # Deliberately do not instantiate RouterRuns/AuditQueue or call recovery methods:
    # some of their public reads reconcile expired leases by writing to the ledger.
    pick = """SELECT g.id,g.version,g.state,c.version AS checkpoint_version FROM goals AS g
              LEFT JOIN checkpoints AS c ON c.goal=g.id AND c.version=g.version WHERE g.folder=?"""
    goals = [_goal_view(r) for r in db.execute(pick+' ORDER BY g.id DESC LIMIT ?', (folder, MAX_ITEMS))]
    focus = _goal_view(db.execute(pick+' AND g.id=?', (folder, _positive_id(focus_id))).fetchone()) if focus_id is not None else None
    jobs, runs = [], []
    if has_jobs:
        for j in db.execute("""SELECT id,state,attempts,(state='running' AND owner IS NOT NULL AND
                            expires IS NOT NULL AND expires<=?) AS expired FROM studio_audit_jobs
                            WHERE folder=? ORDER BY id DESC LIMIT ?""", (now, folder, MAX_ITEMS)):
            state = _state(j['state'], JOB_STATES)
            if not _number(j['attempts']):
                raise ValueError('Повреждены метаданные локальной задачи.')
            jobs.append(dict(id=_positive_id(j['id']), state='interrupted' if j['expired'] else state,
                             stored_state=state, lease_expired=bool(j['expired']), attempts=j['attempts']))
    if has_runs:
        linked = ("""LEFT JOIN studio_audit_jobs AS j ON j.id=r.job_id AND j.folder=r.folder""" if has_jobs else '')
        jcols = ("""j.id AS matched,j.state AS job_state,(j.state='running' AND j.owner IS NOT NULL AND
                   j.expires IS NOT NULL AND j.expires<=?) AS job_expired""" if has_jobs else
                 'NULL AS matched,NULL AS job_state,0 AS job_expired')
        args = (now, now, folder, MAX_ITEMS) if has_jobs else (now, folder, MAX_ITEMS)
        for r in db.execute(f"""SELECT r.id,r.state,(r.job_id IS NOT NULL) AS has_link,
                            (r.job_id IS NULL AND r.state='running' AND r.expires IS NOT NULL AND
                             r.expires<=?) AS route_expired, {jcols}
                            FROM studio_router_runs AS r {linked} WHERE r.folder=? ORDER BY r.id DESC LIMIT ?""", args):
            persisted = _state(r['state'], RUN_STATES)
            state = _state(r['job_state'], JOB_STATES) if r['has_link'] else persisted
            expired = bool(r['job_expired'] or r['route_expired'])
            runs.append(dict(id=_positive_id(r['id']), state='interrupted' if expired else state,
                             stored_state=persisted, lease_expired=expired,
                             job_id=_positive_id(r['matched']) if r['matched'] is not None else None))
    counts = {key: db.execute(f'SELECT count(*) FROM {table} WHERE folder=?',(folder,)).fetchone()[0] if exists else 0
              for key,table,exists in (('goals','goals',True),('runs','studio_router_runs',has_runs),
                                       ('jobs','studio_audit_jobs',has_jobs))}
    return dict(goals=goals, runs=runs, jobs=jobs, counts=counts, focus=focus,
                truncated={k:counts[k] > MAX_ITEMS for k in GROUPS})


def _unpack(row):
    raw = row['snapshot']
    if (type(raw) is not bytes or len(raw)>MAX_BYTES or hashlib.sha256(raw).hexdigest()!=row['snapshot_hash']):
        raise ValueError('Повреждён срез сессии.')
    try:
        s = json.loads(raw)
        if set(s) != {'goals','runs','jobs','counts','truncated','focus'}:
            raise ValueError
        if set(s['counts']) != set(GROUPS) or set(s['truncated']) != set(GROUPS):
            raise ValueError
        for group in GROUPS:
            rows = s[group]
            if (type(rows) is not list or len(rows) > MAX_ITEMS or not _number(s['counts'][group])
                    or s['counts'][group] < len(rows) or type(s['truncated'][group]) is not bool):
                raise ValueError
            checked = rows + ([s['focus']] if group == 'goals' and s['focus'] is not None else [])
            for item in checked:
                _positive_id(item['id'])
                allowed = GOAL_STATES if group == 'goals' else RUN_STATES if group == 'runs' else JOB_STATES
                if type(item['state']) is not str or item['state'] not in allowed | {'unknown'}:
                    raise ValueError
                if group == 'goals':
                    if set(item) != {'id','version','state','checkpoint_version'}:
                        raise ValueError
                    _positive_id(item['version'])
                    if item['checkpoint_version'] is not None:
                        _positive_id(item['checkpoint_version'])
                else:
                    extra = 'job_id' if group == 'runs' else 'attempts'
                    if (set(item) != {'id','state','stored_state','lease_expired',extra}
                            or item['stored_state'] not in allowed | {'unknown'}
                            or type(item['lease_expired']) is not bool):
                        raise ValueError
                    if group == 'jobs' and not _number(item['attempts']):
                        raise ValueError
                    if group == 'runs' and item['job_id'] is not None:
                        _positive_id(item['job_id'])
        return s
    except (TypeError, KeyError, ValueError, RecursionError):
        raise ValueError('Некорректные поля среза сессии.') from None


def _differences(version, before, current):
    changes = {}
    for k in GROUPS:
        a, b = ({row['id']:row for row in src[k]} for src in (before,current))
        changes[k] = {'entered_view':sorted(b.keys()-a.keys()), 'left_view':sorted(a.keys()-b.keys()),
                      'changed':sorted(i for i in a.keys() & b.keys() if a[i] != b[i])}
    old, new = before['focus'], current['focus']
    status = ('none' if old is None else 'missing' if new is None else
              'changed' if new != old else 'unchanged')
    return {'source_version':version, 'changes':changes, 'review_required':True, 'evidence_reused':False,
            'permissions_restored':False, 'replayed':0,
            'focus':{'status':status, 'saved_goal_id':old['id'] if old else None,
                     'saved_version':old['version'] if old else None,
                     'current_goal_id':new['id'] if new else None, 'current_version':new['version'] if new else None},
            'interrupted':{k:[r['id'] for r in current[k] if r['state']=='interrupted'] for k in ('runs','jobs')}}

class SessionRecovery:
    """Explicit, folder-scoped, optimistic-concurrency session bookmarks."""
    def __init__(self, workspace):
        self._uri = Path(getattr(workspace, 'path', workspace)).resolve().as_uri()
        with closing(sqlite3.connect(self._uri+'?mode=ro&immutable=1', uri=True)) as probe:
            self._studio(probe)
        with self._db(write=True) as db:
            self._studio(db)
            db.execute("""CREATE TABLE IF NOT EXISTS studio_recovery_sessions(
                id INTEGER PRIMARY KEY, folder INTEGER NOT NULL REFERENCES folders(id),
                version INTEGER NOT NULL, created TEXT NOT NULL, updated TEXT NOT NULL,
                event TEXT NOT NULL CHECK(event IN ('start','checkpoint','restore')),
                checkpoint_version INTEGER NOT NULL, goal_id INTEGER, UNIQUE(folder,id))""")
            db.execute("""CREATE INDEX IF NOT EXISTS studio_recovery_recent ON
                       studio_recovery_sessions(folder, updated DESC, id DESC)""")
            db.execute("""CREATE TABLE IF NOT EXISTS studio_recovery_events(
                session_id INTEGER NOT NULL, folder INTEGER NOT NULL, version INTEGER NOT NULL,
                created TEXT NOT NULL, event TEXT NOT NULL CHECK(event IN ('start','checkpoint','restore')),
                checkpoint_version INTEGER NOT NULL, goal_id INTEGER, snapshot BLOB NOT NULL,
                snapshot_hash TEXT NOT NULL, PRIMARY KEY(session_id,version),
                FOREIGN KEY(folder,session_id) REFERENCES studio_recovery_sessions(folder,id))""")

    @staticmethod
    def _studio(db):
        for table, wanted in (('folders',{'id','root','name'}),('goals',{'id','folder','version','state'}),
                              ('checkpoints',{'goal','version'})):
            if not wanted <= {r[1] for r in db.execute(f'PRAGMA table_info({table})')}:
                raise ValueError('Нужна рабочая база Studio с целями и историей.')

    @contextmanager
    def _db(self, write=False):
        with closing(sqlite3.connect(self._uri+('?mode=rw' if write else '?mode=ro'), uri=True, timeout=5)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute('PRAGMA foreign_keys=ON')
            if not write:
                db.execute('PRAGMA query_only=ON')
            db.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
            yield db

    @staticmethod
    def _head(db, folder, sid, expected=None):
        row = db.execute(f'SELECT {HEAD} FROM studio_recovery_sessions WHERE folder=? AND id=?',
                         (_positive_id(folder), _positive_id(sid))).fetchone()
        if not row:
            raise ValueError('Эта сессия не найдена в выбранной папке.')
        if expected is not None and row['version'] != _positive_id(expected):
            raise SessionConflict('Сессия уже изменилась. Обновите просмотр перед сохранением.')
        return dict(row)

    @staticmethod
    def _event(db, folder, sid, version):
        row = db.execute("""SELECT version,event,checkpoint_version,goal_id,created,snapshot,snapshot_hash
                         FROM studio_recovery_events WHERE folder=? AND session_id=? AND version=?""",
                         (_positive_id(folder),_positive_id(sid),_positive_id(version))).fetchone()
        if not row:
            raise ValueError('Точка восстановления не найдена в этой сессии.')
        return row

    def _source(self, db, folder, sid, version):
        if version is None:
            row = db.execute("""SELECT max(version) FROM studio_recovery_events WHERE folder=? AND
                             session_id=? AND event IN ('start','checkpoint')""",(folder,sid)).fetchone()
            version = row[0]
        record = self._event(db, folder, sid, version)
        if record['event'] not in ('start','checkpoint'):
            raise ValueError('Выберите исходную точку start/checkpoint, а не событие восстановления.')
        return record, _unpack(record)

    @staticmethod
    def _insert_event(db, folder, sid, version, event, source, stamp, view):
        raw, sig = _payload(view)
        goal_id = view['focus']['id'] if view['focus'] else None
        db.execute("""INSERT INTO studio_recovery_events
                   (session_id,folder,version,created,event,checkpoint_version,goal_id,snapshot,snapshot_hash)
                   VALUES(?,?,?,?,?,?,?,?,?)""",(sid,folder,version,stamp,event,source,goal_id,raw,sig))

    def _current(self, db, folder, sid):
        head = self._head(db, folder, sid)
        saved = self._event(db,folder,sid,head['version'])
        view = _unpack(saved)
        info = None
        if head['event'] == 'restore':
            src, old = self._source(db,folder,sid,head['checkpoint_version'])
            info = _differences(src['version'], old, view)
        return {**head, 'snapshot':view, 'restore':info}

    def start(self, folder, goal_id=None):
        if goal_id is not None:
            _positive_id(goal_id)
        with self._db(write=True) as db:
            view = _snapshot(db,folder,goal_id)
            if goal_id is not None and not view['focus']:
                raise ValueError('Выбранная цель не найдена в этой папке.')
            stamp = _utc()
            sid = db.execute("""INSERT INTO studio_recovery_sessions
                            (folder,version,created,updated,event,checkpoint_version,goal_id)
                            VALUES(?,1,?,?,'start',1,?)""",(folder,stamp,stamp,goal_id)).lastrowid
            self._insert_event(db,folder,sid,1,'start',1,stamp,view)
            return self._current(db,folder,sid)

    def _append(self, db, head, event, source, view):
        version, stamp = head['version'] + 1, _utc()
        sid, folder = head['id'], head['folder']
        goal_id = view['focus']['id'] if view['focus'] else None
        changed = db.execute("""UPDATE studio_recovery_sessions SET version=?,updated=?,event=?,
                             checkpoint_version=?,goal_id=? WHERE folder=? AND id=? AND version=?""",
                             (version,stamp,event,source,goal_id,folder,sid,head['version']))
        if changed.rowcount != 1:
            raise SessionConflict('Сессия уже изменилась.')
        self._insert_event(db,folder,sid,version,event,source,stamp,view)
        return self._current(db,folder,sid)

    def checkpoint(self, folder, session_id, expected_version, goal_id=None):
        _positive_id(expected_version)
        if goal_id is not None:
            _positive_id(goal_id)
        with self._db(write=True) as db:
            head = self._head(db,folder,session_id,expected_version)
            view = _snapshot(db,folder,head['goal_id'] if goal_id is None else goal_id)
            if goal_id is not None and view['focus'] is None:
                raise ValueError('Выбранная цель не найдена в этой папке.')
            return self._append(db,head,'checkpoint',head['version']+1,view)

    def preview(self, folder, session_id, checkpoint_version=None):
        with self._db() as db:
            head = self._head(db,folder,session_id)
            src, old = self._source(db,folder,session_id,checkpoint_version)
            view = _snapshot(db,folder,src['goal_id'])
            return {**head, 'event':'preview','previewed':_utc(),'checkpoint_version':src['version'],
                    'goal_id':view['focus']['id'] if view['focus'] else None, 'snapshot':view,
                    'restore':_differences(src['version'],old,view)}

    def restore(self, folder, session_id, expected_version, checkpoint_version=None):
        _positive_id(expected_version)
        with self._db(write=True) as db:
            head = self._head(db,folder,session_id,expected_version)
            src, _ = self._source(db,folder,session_id,checkpoint_version)
            # Do NOT reinsert the historical snapshot, restore goal text, hydrate
            # old results, reconnect providers, enqueue tasks or renew approvals.
            view = _snapshot(db,folder,src['goal_id'])
            return self._append(db,head,'restore',src['version'],view)

    def get(self, folder, session_id):
        with self._db() as db:
            return self._current(db,folder,session_id)

    def list(self, folder):
        with self._db() as db:
            _require_folder(db,folder)
            return [dict(row) for row in db.execute(f"""SELECT {HEAD} FROM studio_recovery_sessions
                WHERE folder=? ORDER BY updated DESC,id DESC LIMIT ?""",(folder,MAX_HISTORY))]

    def timeline(self, folder, session_id):
        with self._db() as db:
            self._head(db,folder,session_id)
            return [dict(row) for row in db.execute("""SELECT session_id,version,event,checkpoint_version,
                goal_id,created FROM studio_recovery_events WHERE folder=? AND session_id=?
                ORDER BY version DESC LIMIT ?""",(folder,session_id,MAX_HISTORY))]
