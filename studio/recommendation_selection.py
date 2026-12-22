"""An owner's explicit selection creates ONE paused Studio goal, never a code action.

The server resolves card IDs against a freshly verified local report. This ledger
rechecks the exact stored Router/job report and card inside the same transaction
that inserts the goal, its v1 checkpoint and the provenance link. It does not
read source files, generate proposals, schedule jobs or save raw source excerpts.
"""
from contextlib import closing, contextmanager
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path, PureWindowsPath
import re
import sqlite3

FIELDS = set('id category kind rule title issue proposal benefit complexity risk affected_files check evidence'.split())
META = ('id,folder,card_id,run_id,report_hash,goal_id,goal_version,created,category,kind,rule,title,'
        'risk,complexity,affected_files,evidence')
MAX_HISTORY = 50
MAX_REPORT_BYTES = 256 * 1024
MAX_CARDS = 128
DEVICES = {'con','prn','aux','nul','conin$','conout$'} | {
    p + str(n) for p in ('com','lpt') for n in range(1,10)}


def _int(n):
    return type(n) is int and 1 <= n < 2**63


def _hex(s):
    return type(s) is str and re.fullmatch(r'[0-9a-f]{64}', s) is not None


def _text(s, limit):
    return (type(s) is str and 0 < len(s) <= limit and s == s.strip()
            and all(ord(c) >= 32 and ord(c) != 127 for c in s))


def _path(s):
    if (not _text(s, 1024) or PureWindowsPath(s).drive or any(c in s for c in '\\:<>"|?*')
            or any(not part or part in ('.','..') or part.casefold() == '.git' or part.endswith((' ','.'))
                   or part.split('.')[0].casefold() in DEVICES for part in s.split('/'))):
        raise ValueError('Некорректный относительный путь в рекомендации.')
    return s


def _json(obj):
    try:
        return json.dumps(obj, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(',', ':'))
    except (ValueError, TypeError, RecursionError, OverflowError):
        raise ValueError('Некорректные данные рекомендации.') from None


def _check_card(card):
    if type(card) is not dict or set(card) != FIELDS or not _hex(card['id']):
        raise ValueError('Некорректные поля или ID карточки.')
    for field, choices in (('category',('change','addition','improvement')), ('kind',('observed','suggestion')),
                           ('complexity',('low','medium','high')), ('risk',('low','medium','high'))):
        if type(card[field]) is not str or card[field] not in choices:
            raise ValueError('Некорректная классификация карточки.')
    if (not _text(card['title'],180) or not _text(card['rule'],128)
            or not re.fullmatch(r'[A-Za-z0-9_.:-]+', card['rule'])
            or not all(_text(card[f],1000) for f in ('issue','proposal','benefit','check'))):
        raise ValueError('Некорректное описание, проверка или правило рекомендации.')
    paths, proofs = card['affected_files'], card['evidence']
    if (type(paths) is not list or not 1 <= len(paths) <= 8 or type(proofs) is not list
            or not 1 <= len(proofs) <= 16):
        raise ValueError('Нужны ограниченные списки файлов и исходных доказательств.')
    if len({_path(p) for p in paths}) != len(paths):
        raise ValueError('Повторяющийся путь в карточке.')
    seen = set()
    for item in proofs:
        if type(item) is not dict or set(item) != {'path','line','end_line','sha256'}:
            raise ValueError('Ожидались только адрес строк и SHA-256 исходного файла.')
        path = _path(item['path'])
        if (not _int(item['line']) or not _int(item['end_line']) or item['end_line'] < item['line']
                or not _hex(item['sha256'])):
            raise ValueError('Некорректные строки или отпечаток исходника.')
        ident = (path,item['line'],item['end_line'],item['sha256'])
        if ident in seen:
            raise ValueError('Повторяющаяся ссылка на исходник.')
        seen.add(ident)
    canonical = _json({k:v for k,v in card.items() if k != 'id'}).encode('utf-8')
    if hashlib.sha256(canonical).hexdigest() != card['id']:
        raise ValueError('Карточка изменилась: ID не соответствует её содержимому.')
    return json.loads(_json(card))  # detach before we use any strings for the goal


def _meta(row):
    return {k:(json.loads(row[k]) if k in ('affected_files','evidence') else row[k]) for k in META.split(',')}


class RecommendationSelections:
    def __init__(self, workspace):
        path = Path(getattr(workspace, 'path', workspace)).resolve()
        uri = path.as_uri()
        with closing(sqlite3.connect(uri+'?mode=ro&immutable=1', uri=True)) as probe:
            self._studio(probe)
        self._uri = uri + '?mode=rw'
        with self._db(write=True) as db:
            self._studio(db)
            db.execute("""CREATE TABLE IF NOT EXISTS studio_recommendation_selections (
                id INTEGER PRIMARY KEY, folder INTEGER NOT NULL REFERENCES folders(id),
                card_id TEXT NOT NULL, run_id INTEGER NOT NULL REFERENCES studio_router_runs(id),
                report_hash TEXT NOT NULL, goal_id INTEGER NOT NULL UNIQUE REFERENCES goals(id),
                goal_version INTEGER NOT NULL CHECK(goal_version=1), created TEXT NOT NULL,
                category TEXT NOT NULL, kind TEXT NOT NULL, rule TEXT NOT NULL, title TEXT NOT NULL,
                risk TEXT NOT NULL, complexity TEXT NOT NULL, affected_files TEXT NOT NULL, evidence TEXT NOT NULL,
                UNIQUE(folder,card_id), FOREIGN KEY(goal_id,goal_version) REFERENCES checkpoints(goal,version))""")
            db.execute("""CREATE INDEX IF NOT EXISTS studio_selection_history
                       ON studio_recommendation_selections(folder,id DESC)""")

    @staticmethod
    def _studio(db):
        for table, wanted in (('folders',{'id','root','name'}),('goals',{'id','folder','title','state','step',
                               'criteria','version','changed'}),('checkpoints',{'goal','version','title','state',
                               'step','criteria','changed'})):
            if not wanted <= {r[1] for r in db.execute(f'PRAGMA table_info({table})')}:
                raise ValueError('Нужна существующая рабочая база Studio с целями и историей.')

    @contextmanager
    def _db(self, write=False):
        with closing(sqlite3.connect(self._uri, uri=True, timeout=5)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute('PRAGMA foreign_keys=ON')
            if write:
                db.execute('BEGIN IMMEDIATE')
            yield db

    @staticmethod
    def _prove(db, folder, run_id, report_hash, card):
        if not db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='studio_router_runs'").fetchone():
            raise ValueError('В Studio ещё нет сохранённых результатов маршрутов.')
        route = db.execute("""SELECT job_id,state,CASE WHEN json_valid(plan) THEN json_extract(plan,'$.kind') END kind,
                            CASE WHEN json_valid(plan) THEN json_extract(plan,'$.provider') END provider
                            FROM studio_router_runs WHERE id=? AND folder=?""", (run_id,folder)).fetchone()
        if route is None or route['state'] != 'result_ready':
            raise ValueError('Нет завершённого запуска рекомендаций в выбранной папке.')
        if route['kind'] == 'recommendations' and route['provider'] == 'deterministic' and route['job_id'] is None:
            table, owner, method = 'studio_router_runs', run_id, 'deterministic_rules'
        elif route['kind'] == 'recommendation_ai' and route['provider'] == 'qwen' and _int(route['job_id']):
            if 'role' not in {r[1] for r in db.execute('PRAGMA table_info(studio_audit_jobs)')}:
                raise ValueError('Не найдена совместимая связанная задача локального Qwen.')
            table, owner, method = 'studio_audit_jobs', route['job_id'], 'local_qwen_anchors'
            if card['kind'] != 'suggestion' or card['rule'] != method:
                raise ValueError('Локальный Qwen предлагает гипотезы, а не установленные дефекты.')
            if not db.execute("""SELECT 1 FROM studio_audit_jobs WHERE id=? AND folder=?
                              AND state='result_ready' AND role='recommendation_ai'""", (owner,folder)).fetchone():
                raise ValueError('Нет готового локального отчёта нужной роли в этой папке.')
        else:
            raise ValueError('Этот маршрут не создаёт отчёт рекомендаций.')
        # Only the report envelope and exact selected card cross the SQL boundary:
        # no raw prompt, complete report, or other card enters the selection ledger.
        params = (owner,folder)
        size = db.execute(f'SELECT length(CAST(result AS BLOB)) FROM {table} WHERE id=? AND folder=?', params).fetchone()
        if not size or type(size[0]) is not int or not 1 <= size[0] <= MAX_REPORT_BYTES:
            raise ValueError('Нет доступного отчёта допустимого размера.')
        meta = db.execute(f"""SELECT json_extract(result,'$.report_hash'), json_type(result,'$.cards'),
                          json_array_length(result,'$.cards'), json_extract(result,'$.version'),
                          json_extract(result,'$.method') FROM {table} WHERE id=? AND folder=? AND json_valid(result)""",
                          params).fetchone()
        if (not meta or meta[0] != report_hash or meta[1] != 'array' or not _int(meta[2])
                or meta[2] > MAX_CARDS or meta[3] != 'studio-recommendations-1' or meta[4] != method):
            raise ValueError('Отчёт устарел, пуст или не соответствует выбранному запуску.')
        matches = db.execute(f"""SELECT card.value FROM {table} AS src, json_each(src.result,'$.cards') AS card
                             WHERE src.id=? AND src.folder=? AND card.type='object'
                             AND CASE WHEN card.type='object' THEN json_extract(card.value,'$.id') END=? LIMIT 2""", (*params,card['id'])).fetchall()
        if len(matches) != 1 or _json(json.loads(matches[0][0])) != _json(card):
            raise ValueError('Точная карточка не найдена в подтверждённом отчёте.')

    def select(self, folder, run_id, report_hash, card):
        """Create a paused, unexecuted goal once. Caller's freshness check is mandatory."""
        if not _int(folder) or not _int(run_id) or not _hex(report_hash):
            raise ValueError('Некорректный проект, запуск или отпечаток отчёта.')
        c = _check_card(card)
        with self._db(write=True) as db:
            self._prove(db, folder, run_id, report_hash, c)
            def existing():
                return db.execute(f"""SELECT {META} FROM studio_recommendation_selections
                                    WHERE folder=? AND card_id=?""", (folder,c['id'])).fetchone()
            row = existing()
            created = row is None
            if created:
                stamp = datetime.now(timezone.utc).isoformat(timespec='milliseconds')
                # Workspace.save() owns a separate transaction: use the same schema
                # directly so its goal+checkpoint cannot outlive a failed link.
                goal_id = db.execute("""INSERT INTO goals(folder,title,state,step,criteria,version,changed)
                                     VALUES(?,?,'paused',?,?,1,?)""",
                                     (folder,c['title'],c['proposal'],c['check'],stamp)).lastrowid
                db.execute("""INSERT INTO checkpoints(goal,version,title,state,step,criteria,changed)
                           SELECT id,version,title,state,step,criteria,changed FROM goals WHERE id=? AND folder=?""",
                           (goal_id,folder))
                db.execute("""INSERT INTO studio_recommendation_selections
                    (folder,card_id,run_id,report_hash,goal_id,goal_version,created,category,kind,
                    rule,title,risk,complexity,affected_files,evidence) VALUES(?,?,?,?,?,1,?,?,?,?,?,?,?,?,?)""",
                           (folder,c['id'],run_id,report_hash,goal_id,stamp,c['category'],c['kind'],c['rule'],
                            c['title'],c['risk'],c['complexity'],_json(c['affected_files']),_json(c['evidence'])))
                row = existing()
            goal = db.execute('SELECT * FROM goals WHERE id=? AND folder=?', (row['goal_id'],folder)).fetchone()
            if goal is None:
                raise ValueError('Не найдена цель, связанная с выбранной рекомендацией.')
            # Repeated selection preserves the FIRST link and current goal edits.
            return {'goal':dict(goal), 'selection':_meta(row), 'created':created}

    def list(self, folder):
        if not _int(folder):
            raise ValueError('Некорректный проект.')
        with self._db() as db:
            return [_meta(r) for r in db.execute(f"""SELECT {META} FROM studio_recommendation_selections
                                                 WHERE folder=? ORDER BY id DESC LIMIT ?""", (folder,MAX_HISTORY))]
