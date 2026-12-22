"""Studio's own ledger. No PMAP database or hook integration."""
from contextlib import contextmanager, closing
from datetime import datetime, timezone
from pathlib import Path
import json
import sqlite3


def clean(text, limit, required=True):
    if not isinstance(text, str) or len(text) > limit or (required and not text.strip()):
        raise ValueError(f'Проверьте текст поля. Допустимо до {limit} символов.')
    return text.strip()


class StaleGoal(ValueError):
    pass


class Workspace:
    def __init__(self, path):
        self.path = Path(path).absolute()
        if str(self.path).startswith(('\\\\','//')) or self.path.is_symlink() or getattr(self.path,'is_junction',lambda:False)():
            raise ValueError('Укажите локальный файл базы Studio без перенаправления.')
        if self.path.exists():
            manifest=self.path.parent/'manifest.json'
            if self.path.name=='studio.sqlite3' and manifest.is_file() and not manifest.is_symlink() and manifest.stat().st_size<=65536:
                try:record=json.loads(manifest.read_text(encoding='utf-8'))
                except (OSError,ValueError,UnicodeError):record=None
                if isinstance(record,dict) and record.get('format')=='studio-backup-1':
                    raise ValueError('Это запечатанная резервная копия. Сначала выполните restore в новую папку.')
            if not self.path.is_file() or self.path.lstat().st_nlink!=1:
                raise ValueError('Небезопасный файл базы Studio.')
            if self.path.stat().st_size:
                # Refuse legacy PMAP or unrelated SQLite before any schema write.
                wal=self.path.with_name(self.path.name+'-wal')
                journal=self.path.with_name(self.path.name+'-journal')
                uri=self.path.as_uri()+'?mode=ro'+('' if wal.exists() or journal.exists() else '&immutable=1')
                try:
                    with closing(sqlite3.connect(uri,uri=True,timeout=5)) as cx:
                        cx.execute('PRAGMA query_only=ON')
                        cx.execute('PRAGMA trusted_schema=OFF')
                        tables={x[0] for x in cx.execute("SELECT name FROM sqlite_schema WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
                        required={'folders':{'id','root','name'},'goals':{'id','folder','title','state','step','criteria','version','changed'},'checkpoints':{'goal','version','title','state','step','criteria','changed'}}
                        if (not set(required)<=tables or any(t not in required and not t.startswith('studio_') for t in tables)
                                or not all(cols<={r[1] for r in cx.execute('PRAGMA table_info('+name+')')} for name,cols in required.items())):
                            raise ValueError('Это не база Studio. Старую PMAP подключайте только в режиме чтения.')
                except sqlite3.Error as exc:
                    raise ValueError('Не удалось подтвердить формат существующей базы Studio.') from exc
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.transaction() as cx:
            cx.executescript("""
                CREATE TABLE IF NOT EXISTS folders(
                    id INTEGER PRIMARY KEY, root TEXT NOT NULL UNIQUE, name TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS goals(
                    id INTEGER PRIMARY KEY, folder INTEGER NOT NULL REFERENCES folders,
                    title TEXT NOT NULL, state TEXT NOT NULL, step TEXT NOT NULL,
                    criteria TEXT NOT NULL, version INTEGER NOT NULL, changed TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS checkpoints(
                    goal INTEGER NOT NULL REFERENCES goals, version INTEGER NOT NULL,
                    title TEXT NOT NULL, state TEXT NOT NULL, step TEXT NOT NULL,
                    criteria TEXT NOT NULL, changed TEXT NOT NULL, PRIMARY KEY(goal,version));
            """)

    @contextmanager
    def transaction(self):
        cx = sqlite3.connect(self.path, timeout=5)
        cx.row_factory = sqlite3.Row
        cx.execute('PRAGMA foreign_keys=ON')
        cx.execute('PRAGMA trusted_schema=OFF')
        try:
            with cx:
                yield cx
        finally:
            cx.close()

    def add(self, path):
        raw = clean(path, 2048).strip('"')
        if raw.startswith(('\\\\', '//')) or not Path(raw).is_absolute():
            raise ValueError('Укажите полный путь к локальной папке.')
        root = Path(raw).resolve()
        if not root.is_dir() or root.parent == root or root == Path.home():
            raise ValueError('Выберите существующую папку проекта.')
        with self.transaction() as cx:
            cx.execute('INSERT OR IGNORE INTO folders(root,name) VALUES (?,?)', (str(root), root.name))
            return dict(cx.execute('SELECT * FROM folders WHERE root=?', (str(root),)).fetchone())

    def folders(self):
        with self.transaction() as cx:
            return [dict(r) for r in cx.execute('SELECT * FROM folders ORDER BY id')]

    def root(self, folder):
        with self.transaction() as cx:
            row = cx.execute('SELECT root FROM folders WHERE id=?', (folder,)).fetchone()
        if not row:
            raise ValueError('Сначала подключите проект.')
        return Path(row[0])

    def goals(self, folder):
        with self.transaction() as cx:
            rows = cx.execute("""SELECT * FROM goals WHERE folder=?
                ORDER BY CASE state WHEN 'active' THEN 0 WHEN 'paused' THEN 1 ELSE 2 END,
                changed DESC, id DESC""", (folder,))
            return [dict(row) for row in rows]

    def history(self, folder, goal):
        with self.transaction() as cx:
            return [dict(r) for r in cx.execute("""SELECT c.* FROM checkpoints c
                JOIN goals g ON g.id=c.goal WHERE g.folder=? AND g.id=? ORDER BY c.version DESC""",
                                                (folder, goal))]

    def save(self, folder, title, step, criteria='', state='active', goal=None, version=None):
        title = clean(title, 180)
        step = clean(step, 3000)
        criteria = clean(criteria, 3000, False)
        if state not in ('active', 'paused', 'done'):
            raise ValueError('Недопустимый статус цели.')
        self.root(folder)
        stamp = datetime.now(timezone.utc).isoformat(timespec='milliseconds')
        fields = (title, state, step, criteria, stamp)
        with self.transaction() as cx:
            if goal is None:
                if version is not None:
                    raise ValueError('Новая цель не имеет версии.')
                goal = cx.execute("""INSERT INTO goals(folder,title,state,step,criteria,changed,version)
                    VALUES(?,?,?,?,?,?,1)""", (folder, *fields)).lastrowid
            else:
                changed = cx.execute("""UPDATE goals SET title=?,state=?,step=?,criteria=?,changed=?,
                    version=version+1 WHERE id=? AND folder=? AND version=?""", (*fields, goal, folder, version))
                if not changed.rowcount:
                    raise StaleGoal('Цель изменилась в другой вкладке. Скопируйте черновик и откройте последнюю версию.')
            cx.execute("""INSERT INTO checkpoints SELECT id,version,title,state,step,criteria,changed
                          FROM goals WHERE id=?""", (goal,))
            return dict(cx.execute('SELECT * FROM goals WHERE id=?', (goal,)).fetchone())
