"""Bounded read-only view over an existing local PMAP ledger; never initializes PMAP.

Active WAL databases use SQLite's normal read locks and a real read transaction.
A closed WAL database takes the guarded immutable path so that a simple read
does not create -wal/-shm files. Never ignore a live WAL. No file traversal,
model calls, legacy hooks, runner configuration, raw logs or event payloads.
"""
from contextlib import contextmanager, closing
import json
import os
from pathlib import Path
import sqlite3

MAX_BYTES = 2_000_000
MAX_PROJECTS = 400
LIMITS = {"nodes": 300, "edges": 600, "events": 300, "runs": 50}
_PROJECT = "id,name,path,created"
# Each query projects an explicit allowlist. Resolve foreign references only
# against nodes of this project, even in a legacy DB with broken relationships.
_PARTS = {
    "nodes": ("n.id,n.kind,n.title,n.body,n.criteria,n.evidence,n.status,"
              "CASE WHEN p.id IS NULL THEN NULL ELSE n.parent END AS parent,"
              "n.scope,n.owner,n.version,n.created,n.updated",
              "nodes n LEFT JOIN nodes p ON p.project=n.project AND p.id=n.parent "
              "WHERE n.project=?", "n.created,n.id"),
    "edges": ("e.source,e.target",
              "edges e JOIN nodes a ON a.id=e.source AND a.project=e.project "
              "JOIN nodes b ON b.id=e.target AND b.project=e.project WHERE e.project=?",
              "e.source,e.target"),
    "events": ("e.seq,CASE WHEN n.id IS NULL THEN NULL ELSE e.node END AS node,e.kind,e.created",
               "events e LEFT JOIN nodes n ON n.id=e.node AND n.project=e.project WHERE e.project=?",
               "e.seq DESC"),
    "runs": ("r.id,r.node,r.status,r.code,r.fingerprint,r.created,r.finished",
             "runs r JOIN nodes n ON n.id=r.node AND n.project=r.project WHERE r.project=?",
             "r.created DESC,r.id"),
}


def _root_key(value):
    try:
        raw = os.fspath(value)
    except TypeError:
        raw = None
    if (type(raw) is not str or not raw or len(raw) > 32767 or "\0" in raw
            or raw.startswith(("\\\\", "//")) or not os.path.isabs(raw)):
        raise ValueError("Invalid local PMAP project root.")
    # Both registries store resolved paths. Exact whole-path comparison, not
    # a prefix comparison; do not touch folders supplied by an unrelated row.
    return os.path.normcase(os.path.normpath(raw))


def _size(obj):
    try:
        return len(json.dumps(obj, ensure_ascii=False, allow_nan=False).encode("utf-8"))
    except (TypeError, ValueError, UnicodeError):
        raise ValueError("Invalid data in PMAP snapshot.") from None


def _stamp(path):
    stat = path.stat()
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


@contextmanager
def _pin(path, share):
    """Windows: deny deletion/replacement; optionally deny writers. No file creation."""
    resource = None
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        create = kernel.CreateFileW
        create.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                           wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
        create.restype = wintypes.HANDLE
        close = kernel.CloseHandle
        close.argtypes = [wintypes.HANDLE]
        close.restype = wintypes.BOOL
        # GENERIC_READ, supplied sharing policy, OPEN_EXISTING.
        resource = create(str(path), 0x80000000, share, None, 3, 0x80, None)
        if resource == wintypes.HANDLE(-1).value:
            raise ValueError("PMAP is busy; retry when its writer is idle.")
    try:
        yield
    finally:
        if resource is not None:
            close(resource)


@contextmanager
def _guard_closed(path):
    """Deny writers on Windows; also reject concurrent file/journal changes."""
    with _pin(path, 1):
        stamp = _stamp(path)
        journals = [path.with_name(path.name + s) for s in ("-wal", "-shm", "-journal")]
        if any(p.exists() for p in journals):
            raise ValueError("PMAP journal state changed; retry.")
        yield
        if _stamp(path) != stamp or any(p.exists() for p in journals):
            raise ValueError("PMAP changed during the read; retry.")


class PmapAdapter:
    def __init__(self, path):
        # The server supplies this path; the MCP/UI must not accept one from a request.
        self.path = Path(path).absolute()

    @contextmanager
    def _open(self):
        path = self.path
        try:
            if str(path).startswith(("\\\\", "//")) or path.is_symlink() or not path.is_file():
                raise ValueError("Local PMAP database is unavailable.")
            wal, shm, journal = (path.with_name(path.name + s) for s in ("-wal", "-shm", "-journal"))
            if journal.exists() or wal.exists() != shm.exists():
                raise ValueError("PMAP journal is busy or incomplete; retry.")
            if wal.exists():
                if not all(p.is_file() and not p.is_symlink() for p in (wal, shm)):
                    raise ValueError("Invalid PMAP journal files.")
                # Pin both sidecars against deletion during handoff to SQLite on
                # Windows. If the last writer removed one, never recreate it.
                with _pin(wal, 3), _pin(shm, 3), self._transaction(path, immutable=False) as db:
                    yield db
            else:
                with _guard_closed(path), self._transaction(path, immutable=True) as db:
                    yield db
        except (sqlite3.Error, OSError):
            raise ValueError("Local PMAP database is unavailable or incompatible.") from None

    @staticmethod
    @contextmanager
    def _transaction(path, immutable):
        uri = path.as_uri() + "?mode=ro" + ("&immutable=1" if immutable else "")
        with closing(sqlite3.connect(uri, uri=True, timeout=1, isolation_level=None)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA query_only=ON")
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("PRAGMA temp_store=MEMORY")
            db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, MAX_BYTES)
            db.execute("BEGIN")
            names = {r[0] for r in db.execute(
                "SELECT name FROM pragma_table_list WHERE schema='main' AND type='table' "
                "AND name IN ('projects','nodes','edges','events','runs')")}
            if names != {"projects", *_PARTS}:
                raise ValueError("Unsupported PMAP database schema.")
            yield db
            # Closing the connection ends the transaction. No commit, migration or checkpoint.

    def projects(self):
        with self._open() as db:
            result = []
            size = 2
            for row in db.execute(f"SELECT {_PROJECT} FROM projects ORDER BY created,id LIMIT ?",
                                  (MAX_PROJECTS + 1,)):
                item = dict(row)
                size += _size(item) + (2 if result else 0)
                if len(result) >= MAX_PROJECTS or size > MAX_BYTES:
                    raise ValueError("PMAP project list exceeds the local view limit.")
                result.append(item)
            return result

    def snapshot(self, project_id, root):
        if type(project_id) is not str or not 1 <= len(project_id) <= 128:
            raise ValueError("Invalid PMAP project ID.")
        root_key = _root_key(root)
        with self._open() as db:
            project = db.execute(f"SELECT {_PROJECT} FROM projects WHERE id=?", (project_id,)).fetchone()
            if project is None or _root_key(project["path"]) != root_key:
                raise ValueError("PMAP project does not match the registered Studio folder.")
            counts = {k: db.execute("SELECT COUNT(*) FROM " + parts[1], (project_id,)).fetchone()[0]
                      for k, parts in _PARTS.items()}
            out = {"project": dict(project), **{k: [] for k in _PARTS}, "counts": counts,
                   "truncated": {k: False for k in _PARTS}}
            size = _size(out)
            if size > MAX_BYTES:
                raise ValueError("PMAP project metadata exceeds the local view limit.")
            for key, (fields, scope, order) in _PARTS.items():
                dest = out[key]
                for row in db.execute(f"SELECT {fields} FROM {scope} ORDER BY {order} LIMIT ?",
                                      (project_id, LIMITS[key])):
                    data = dict(row)
                    cost = _size(data) + (2 if dest else 0)
                    if size + cost > MAX_BYTES:
                        break
                    dest.append(data)
                    size += cost
                out["truncated"][key] = len(dest) < counts[key]
            return out
