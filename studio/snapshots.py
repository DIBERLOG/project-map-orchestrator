"""Source identity for Studio snapshots. Never import or execute project code.

Git: hash working-tree bytes for tracked + repository-nonignored untracked
paths in the registered folder. Include tracked deletions and HEAD; exclude
Git configuration/metadata, ignored untracked outputs, index-only changes and
external/global ignore configuration. Submodules and links fail closed.
Non-Git: hash regular source/config/docs in the explicit extension/name set
below, excluding hidden paths and generated/vendor directories. Neither mode
is a backup of the source tree. No source bytes or names enter a fingerprint.
"""
from contextlib import closing, contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import shutil
import sqlite3
import stat
import subprocess
import threading

MAX_FILES = 10000
MAX_FILE_BYTES = 16 * 1024 * 1024
MAX_TOTAL_BYTES = 256 * 1024 * 1024
MAX_LISTING_BYTES = 2 * 1024 * 1024
MAX_VISITED = 25000
MAX_PAYLOAD = 2 * 1024 * 1024
MAX_HISTORY = 50
EXT = frozenset('.py .pyi .js .mjs .cjs .jsx .ts .tsx .css .scss .html .htm .md .rst .txt '
                '.go .rs .java .kt .kts .cs .swift .c .cc .cpp .h .hpp .sh .ps1 .bat .cmd '
                '.sql .toml .json .xml .yaml .yml .ini .cfg .svelte .vue'.split())
NAMES = {'dockerfile', 'makefile', 'license', 'readme', 'cmakelists.txt'}
SKIP = {'node_modules', 'target', 'dist', 'build', 'vendor', 'coverage', '__pycache__',
        'data', 'outputs', 'venv', 'env', 'secrets', 'out', 'bin', 'obj'}
LIMIT_ERROR = 'Проект превышает пределы снимка. Выберите меньшую папку.'
PATH_ERROR = 'Нельзя безопасно прочитать путь проекта (ссылка, недоступный или специальный файл).'
CHANGE_ERROR = 'Проект изменился во время чтения. Повторите создание снимка.'


def _link(st):
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, 'st_file_attributes', 0) &
                                            getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0x400))


def _directory(path):
    entry = path.lstat()
    if _link(entry) or not stat.S_ISDIR(entry.st_mode):
        raise ValueError(PATH_ERROR)


def _root(path):
    path = Path(path)
    if not path.is_absolute() or '..' in path.parts or str(path).startswith(('\\\\', '//')):
        raise ValueError(PATH_ERROR)
    for parent in (*reversed(path.parents), path):
        _directory(parent)
    return path


def _git_binary(root):
    # Resolve before changing directories, and never run an executable from the project.
    search = os.pathsep.join(p for p in os.get_exec_path() if Path(p).is_absolute())
    name = shutil.which('git', path=search)
    if not name or Path(name).resolve().is_relative_to(root):
        raise ValueError('Не найден доверенный исполняемый файл Git.')
    return str(Path(name).resolve())


def _git(root, executable, *args, allow_missing=False, limit=MAX_LISTING_BYTES):
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith('GIT_')}
    env.update(GIT_OPTIONAL_LOCKS='0', GIT_TERMINAL_PROMPT='0', GIT_NO_LAZY_FETCH='1',
               GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull, GIT_PAGER='cat',
               GIT_ALLOW_PROTOCOL='')
    cmd = [executable, '--no-pager', '--no-optional-locks', '--literal-pathspecs',
           '-c', 'core.fsmonitor=false', '-c', f'core.hooksPath={os.devnull}',
           '-c', 'core.untrackedCache=false', '-c', f'core.excludesFile={os.devnull}',
           '-C', os.fspath(root), *args]
    with subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, env=env, shell=False) as proc:
        timer = threading.Timer(15, proc.kill)
        timer.daemon = True
        timer.start()
        try:
            output = proc.stdout.read(limit + 1)
            if len(output) > limit:
                proc.kill()
                raise ValueError(LIMIT_ERROR)
            rc = proc.wait()
        finally:
            timer.cancel()
            timer.join()
        if rc and not (allow_missing and rc == 1 and not output):
            raise ValueError('Git не смог безопасно прочитать рабочую копию.')
        return output if rc == 0 else None


def _git_head(root, exe):
    raw = _git(root, exe, 'rev-parse', '--verify', '--quiet', 'HEAD', allow_missing=True, limit=128)
    if raw is None:
        return None  # An unborn worktree.
    head = raw.strip().decode('ascii')
    if not re.fullmatch(r'(?:[0-9a-f]{40}|[0-9a-f]{64})', head):
        raise ValueError('Неизвестный формат Git HEAD.')
    return head


def _git_paths(root, exe):
    data = _git(root, exe, 'ls-files', '-z', '--cached', '--others', '--exclude-standard', '--', '.')
    if data and not data.endswith(b'\0'):
        raise ValueError('Неполный список файлов Git.')
    paths = set()
    for raw in data.split(b'\0')[:-1]:
        rel = os.fsdecode(raw)
        parts = rel.split('/')
        if (not rel or '\\' in rel or PurePosixPath(rel).is_absolute() or PureWindowsPath(rel).drive
                or any(p in ('.', '..', '') or p.casefold() == '.git' or ':' in p for p in parts)):
            raise ValueError(PATH_ERROR)
        paths.add(rel)
        if len(paths) > MAX_FILES:
            raise ValueError(LIMIT_ERROR)
    return sorted(paths)


def _directory_paths(root):
    todo, paths, visited = [root], [], 0
    while todo:
        base = todo.pop()
        _directory(base)
        with os.scandir(base) as scan:
            for entry in scan:
                visited += 1
                if visited > MAX_VISITED:
                    raise ValueError(LIMIT_ERROR)
                name, path = entry.name.casefold(), Path(entry.path)
                if name.startswith('.') or name in SKIP:
                    continue
                info = entry.stat(follow_symlinks=False)
                if _link(info):
                    raise ValueError(PATH_ERROR)
                if stat.S_ISDIR(info.st_mode):
                    todo.append(path)
                elif name in NAMES or path.suffix.casefold() in EXT:
                    if not stat.S_ISREG(info.st_mode):
                        raise ValueError(PATH_ERROR)
                    paths.append(path.relative_to(root).as_posix())
                    if len(paths) > MAX_FILES:
                        raise ValueError(LIMIT_ERROR)
    return sorted(paths)


def _identity(st):
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_mode


def _file(root, rel, remaining, git):
    path = root / rel
    try:
        # lstat every component; do not resolve a link to read its target.
        parent = root
        for part in path.relative_to(root).parts[:-1]:
            parent = parent / part
            _directory(parent)
        before = path.lstat()
    except FileNotFoundError:
        if git:
            return b'D', 0, None
        raise ValueError(CHANGE_ERROR) from None
    if _link(before) or not stat.S_ISREG(before.st_mode):
        raise ValueError(PATH_ERROR)
    size = before.st_size
    if size > min(remaining, MAX_FILE_BYTES):
        raise ValueError(LIMIT_ERROR)
    digest = hashlib.sha256()
    flags = os.O_RDONLY | getattr(os, 'O_BINARY', 0) | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
    with os.fdopen(os.open(path, flags), 'rb') as read:
        if _identity(os.fstat(read.fileno())) != _identity(before):
            raise ValueError(CHANGE_ERROR)
        count = 0
        while chunk := read.read(min(128 * 1024, size - count + 1)):
            count += len(chunk)
            if count > size:
                raise ValueError(CHANGE_ERROR)
            digest.update(chunk)
        if count != size or _identity(os.fstat(read.fileno())) != _identity(before):
            raise ValueError(CHANGE_ERROR)
    if _identity(path.lstat()) != _identity(before):
        raise ValueError(CHANGE_ERROR)
    return b'F' + digest.digest(), size, _identity(before)


def capture_fingerprint(root: Path) -> dict:
    try:
        root = _root(root)
        marker = None
        for ancestor in (root, *root.parents):
            try:
                info = (ancestor / '.git').lstat()
            except FileNotFoundError:
                continue
            if _link(info) or not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
                raise ValueError(PATH_ERROR)
            marker = ancestor
            break
        if marker is not None:
            exe = _git_binary(root)
            top = os.fsdecode(_git(root, exe, 'rev-parse', '--show-toplevel', limit=32768)).rstrip('\r\n')
            if not top or Path(top).resolve() != marker or not root.is_relative_to(marker):
                raise ValueError(PATH_ERROR)
            kind, head, paths = 'git', _git_head(root, exe), _git_paths(root, exe)
        else:
            kind, head, paths = 'directory', None, _directory_paths(root)
        total = 0
        stream = hashlib.sha256(('studio-worktree-v1:' + kind).encode())
        observed = {}
        for rel in paths:
            token, size, observed[rel] = _file(root, rel, MAX_TOTAL_BYTES-total, kind == 'git')
            name = os.fsencode(rel)
            stream.update(len(name).to_bytes(4, 'big') + name + token)
            total += size
        # Reject changes in the set/HEAD during enumeration; this is a working
        # tree scan, not an atomic filesystem snapshot under concurrent writers.
        if kind == 'git':
            if head != _git_head(root, exe) or paths != _git_paths(root, exe):
                raise ValueError(CHANGE_ERROR)
        elif paths != _directory_paths(root):
            raise ValueError(CHANGE_ERROR)
        for rel, expected in observed.items():
            try:
                current = _identity((root / rel).lstat())
            except FileNotFoundError:
                current = None
            if current != expected:
                raise ValueError(CHANGE_ERROR)
        return {'head': head, 'digest': stream.hexdigest(), 'file_count': len(paths), 'kind': kind}
    except (OSError, UnicodeError):
        raise ValueError(PATH_ERROR) from None

def _number(n):
    if type(n) is not int or not 1 <= n < 2**63:
        raise ValueError('Некорректный идентификатор.')
    return n


def _project(s):
    if not isinstance(s, str) or not re.fullmatch(r'[A-Za-z0-9._:-]{1,128}', s):
        raise ValueError('Некорректный идентификатор проекта.')
    return s


def _fingerprint(value):
    if (not isinstance(value, dict) or set(value) != {'head', 'digest', 'file_count', 'kind'}
            or value['kind'] not in ('git', 'directory')
            or type(value['file_count']) is not int or not 0 <= value['file_count'] <= MAX_FILES
            or not isinstance(value['digest'], str) or not re.fullmatch(r'[0-9a-f]{64}', value['digest'])
            or (value['head'] is not None and
                (value['kind'] != 'git' or not isinstance(value['head'], str)
                 or not re.fullmatch(r'(?:[0-9a-f]{40}|[0-9a-f]{64})', value['head'])))):
        raise ValueError('Некорректный отпечаток папки.')
    return json.dumps(value, sort_keys=True, separators=(',', ':'))


def _payload(value):
    if not isinstance(value, dict):
        raise ValueError('Снимок PMAP должен быть объектом JSON.')
    out = bytearray()
    try:
        encoder = json.JSONEncoder(sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(',', ':'))
        for chunk in encoder.iterencode(value):
            if len(chunk) > MAX_PAYLOAD - len(out):
                raise ValueError
            out.extend(chunk.encode('utf-8'))
            if len(out) > MAX_PAYLOAD:
                raise ValueError
    except (TypeError, ValueError, RecursionError, OverflowError):
        raise ValueError('Некорректный JSON или снимок PMAP превышает 2 МиБ.') from None
    return bytes(out), hashlib.sha256(out).hexdigest()


META = 'id,folder,project_id,created,fingerprint,payload_hash,payload_bytes'


def _metadata(row):
    if row is None:
        raise ValueError('Нет такого снимка в выбранной папке.')
    return {k: (json.loads(row[k]) if k == 'fingerprint' else row[k]) for k in META.split(',')}


class SnapshotStore:
    """Immutable imported snapshots, separate from PMAP; existing Studio folders only."""
    def __init__(self, path):
        self.path = Path(path)
        with self._db() as cx:
            cx.execute("""CREATE TABLE IF NOT EXISTS studio_pmap_snapshots (
                id INTEGER PRIMARY KEY, folder INTEGER NOT NULL REFERENCES folders(id),
                project_id TEXT NOT NULL, created TEXT NOT NULL, fingerprint TEXT NOT NULL,
                payload_hash TEXT NOT NULL, payload_bytes INTEGER NOT NULL, payload BLOB NOT NULL,
                UNIQUE(folder,project_id,fingerprint,payload_hash))""")
            cx.execute("""CREATE INDEX IF NOT EXISTS studio_pmap_snapshot_history
                       ON studio_pmap_snapshots(folder,project_id,id DESC)""")

    @contextmanager
    def _db(self):
        with closing(sqlite3.connect(self.path, timeout=5)) as cx, cx:
            cx.row_factory = sqlite3.Row
            cx.execute('PRAGMA foreign_keys=ON')
            yield cx

    @staticmethod
    def _full(row):
        item = _metadata(row)
        data = row['payload']
        if len(data) != item['payload_bytes'] or hashlib.sha256(data).hexdigest() != item['payload_hash']:
            raise ValueError('Данные снимка повреждены.')
        return {**item, 'payload': json.loads(data)}

    def save(self, folder, project_id, fingerprint, payload):
        folder, project_id, fp = _number(folder), _project(project_id), _fingerprint(fingerprint)
        data, digest = _payload(payload)
        with self._db() as cx:
            cx.execute('BEGIN IMMEDIATE')
            if not cx.execute('SELECT 1 FROM folders WHERE id=?', (folder,)).fetchone():
                raise ValueError('Сначала зарегистрируйте папку в Studio.')
            cx.execute("""INSERT INTO studio_pmap_snapshots
                (folder,project_id,created,fingerprint,payload_hash,payload_bytes,payload) VALUES(?,?,?,?,?,?,?)
                ON CONFLICT(folder,project_id,fingerprint,payload_hash) DO NOTHING""",
                       (folder, project_id, datetime.now(timezone.utc).isoformat(timespec='milliseconds'),
                        fp, digest, len(data), data))
            row = cx.execute(f"""SELECT {META},payload FROM studio_pmap_snapshots
                             WHERE folder=? AND project_id=? AND fingerprint=? AND payload_hash=?""",
                             (folder, project_id, fp, digest)).fetchone()
            return self._full(row)

    def get(self, folder, id):
        with self._db() as cx:
            return self._full(cx.execute(f'SELECT {META},payload FROM studio_pmap_snapshots WHERE folder=? AND id=?',
                                         (_number(folder), _number(id))).fetchone())

    def list(self, folder, project_id):
        with self._db() as cx:
            return [_metadata(row) for row in cx.execute(
                f'SELECT {META} FROM studio_pmap_snapshots WHERE folder=? AND project_id=? ORDER BY id DESC LIMIT ?',
                (_number(folder), _project(project_id), MAX_HISTORY))]

    def check(self, folder, id, fresh_fingerprint, fresh_payload):
        with self._db() as cx:
            item = _metadata(cx.execute(f'SELECT {META} FROM studio_pmap_snapshots WHERE folder=? AND id=?',
                                        (_number(folder), _number(id))).fetchone())
        source_fresh = _fingerprint(item['fingerprint']) == _fingerprint(fresh_fingerprint)
        payload_fresh = _payload(fresh_payload)[1] == item['payload_hash']
        return {'id': id, 'folder': folder, 'project_id': item['project_id'],
                'fresh': source_fresh and payload_fresh, 'source_fresh': source_fresh,
                'payload_fresh': payload_fresh}
