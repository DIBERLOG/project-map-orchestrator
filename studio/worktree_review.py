"""Human-gated local patch promotion. No project commands, hooks, staging or commits.

Only the newest review can be approved. A short in-memory capability expires
on process restart. Review storage is metadata only; the diff is reconstructed
and checked again before each transition. Git's normal worktree-only apply
checks hunks but is not a filesystem transaction vs unrelated external editors.
An uncertain write is never retried, rolled back, or overwritten by Studio.
"""
import ast
from contextlib import closing, contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import stat
import threading
import time

from . import context_mode
from .architecture_graph import _parser as _trusted_parser
from .worktree_store import WorktreeStore, git_bytes, scope_path

MAX_PATCH = 256 * 1024
MAX_TEXT = 256 * 1024
MAX_INPUT = 2 * 1024 * 1024
MAX_FILES = 10000
MAX_FILE = 16 * 1024 * 1024
MAX_TREE = 256 * 1024 * 1024
APPROVAL_SECONDS = 300
MAX_REVIEWS = 128
_TABLE = "studio_worktree_reviews"
_INVALID = "Нужна новая проверка: изменились база, рабочая копия или одобренный патч."
_UNSAFE = "Разрешены только изменения выбранных обычных текстовых файлов без секретов и смены режима."
_UNCERTAIN = "Результат переноса не подтверждён. Повтор и автоматический откат запрещены; проверьте рабочую папку вручную."


def _id(n):
    if type(n) is not int or not 1 <= n < 2**63:
        raise ValueError("Некорректный идентификатор.")
    return n


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _json(obj):
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False, sort_keys=True, allow_nan=False)


def _records(raw):
    if raw and not raw.endswith(b"\x00"):
        raise ValueError(_UNSAFE)
    return raw.split(b"\x00")[:-1]


def _git(root, *args, data=None, limit=2*1024*1024):
    return git_bytes(root, list(args), data=data, max_bytes=limit)


def _link(st):
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & 0x400)


def _file(root, rel, cap, text=False):
    """No links, Windows reparse points, or multiple links to a writable file."""
    if (not rel or rel.startswith("/") or "\\" in rel or ":" in rel
            or any(p in (".", "..", "") or p.casefold()==".git" for p in rel.split("/"))):
        raise ValueError(_UNSAFE)
    p = root
    for part in rel.split("/")[:-1]:
        p = p / part
        s = p.lstat()
        if _link(s) or not stat.S_ISDIR(s.st_mode):
            raise ValueError(_UNSAFE)
    p = root / rel
    s = p.lstat()
    if _link(s) or not stat.S_ISREG(s.st_mode) or s.st_nlink!=1 or s.st_size>cap:
        raise ValueError(_UNSAFE)
    key = lambda t: (t.st_dev, t.st_ino, t.st_size, t.st_mtime_ns, t.st_nlink, t.st_mode)
    with p.open("rb") as f:
        opened = os.fstat(f.fileno())
        if key(opened)!=key(s):
            raise ValueError(_INVALID)
        raw = f.read(cap + 1)
        if key(os.fstat(f.fileno()))!=key(opened):
            raise ValueError(_INVALID)
    if len(raw)!=s.st_size or key(p.lstat())!=key(s):
        raise ValueError(_INVALID)
    if text:
        try:
            decoded = raw.decode("utf-8-sig")
        except UnicodeError:
            raise ValueError(_UNSAFE) from None
        if (context_mode.sensitive_text(decoded)
                or any(not c.isprintable() and c not in "\r\n\t" for c in decoded)):
            raise ValueError(_UNSAFE)
    return raw


def _inventory(root):
    data = _records(_git(root, "ls-files", "-v", "--stage", "-z", "--"))
    if not 1 <= len(data) <= MAX_FILES:
        raise ValueError(_UNSAFE)
    rows = {}
    for entry in data:
        try:
            meta, name = entry.split(b"\t", 1)
            flag, mode, oid, stage = meta.decode("ascii").split(" ")
            name = name.decode("utf-8")
        except (UnicodeError, ValueError):
            raise ValueError(_UNSAFE) from None
        if (flag != "H" or mode not in ("100644", "100755") or stage!="0"
                or not re.fullmatch(r"[a-f0-9]{40}(?:[a-f0-9]{24})?", oid) or name in rows):
            raise ValueError(_UNSAFE)
        rows[name] = (mode, oid)
    return rows


def _blob(raw, n):
    h = hashlib.sha1() if n==40 else hashlib.sha256()
    h.update(b"blob "+str(len(raw)).encode("ascii")+b"\x00"+raw)
    return h.hexdigest()


def _syntax(det):
    checks = ["git_apply_check", "scope_and_exact_bytes"]
    for name in det["files"]:
        raw = det["_new"][name]
        ext = Path(name).suffix.casefold()
        if ext in (".py", ".pyi"):
            try:
                # Decode explicitly: an in-file encoding directive cannot load a codec.
                ast.parse(raw.decode("utf-8-sig"), filename="<review>", mode="exec")
            except (SyntaxError, ValueError, RecursionError, UnicodeError):
                raise ValueError("Проверка синтаксиса Python не прошла; код не запускался.") from None
            checks.append("python_ast")
        elif ext in (".js", ".jsx", ".cjs", ".mjs", ".ts", ".tsx"):
            parser = _trusted_parser(det["_tree"], ext if ext in (".ts", ".tsx") else ".js")
            if parser is None:
                raise ValueError("Локальный проверенный JS/TS-парсер недоступен. Перенос заблокирован.")
            if parser.parse(raw).root_node.has_error:
                raise ValueError("Проверка синтаксиса JS/TS не прошла; код не запускался.")
            checks.append("js_ts_syntax")
        else:
            checks.append("patch_only_no_language_check")
    return list(dict.fromkeys(checks))


_FLAGS = ("--no-ext-diff", "--no-textconv", "--no-renames", "--no-color")


def _detail(store, folder, tree_id):
    """Exhaustive bounded raw-byte comparison catches ignored and EOL-only edits."""
    info = store.validate(folder, tree_id, require_current=True)
    root, tree = Path(info["root"]), Path(info["path"])
    scope = sorted(scope_path(p) for p in info["scope"])
    head = info["base_head"]
    if info["state"]!="ready" or root==tree or not scope or len(set(scope))!=len(scope):
        raise ValueError(_INVALID)
    source = _inventory(root)
    baseline = store.baseline(folder,tree_id)
    if (source!=_inventory(tree) or not set(scope)<=source.keys()
            or type(baseline) is not dict or set(baseline)!=set(source)):
        raise ValueError(_INVALID)
    for base in (root, tree):
        if (_git(base, "rev-parse", "--verify", "HEAD").decode("ascii").strip()!=head
                or _git(base, "diff", "--cached", *_FLAGS, "--name-only", "-z", "HEAD", "--")):
            raise ValueError(_INVALID)
    if _git(tree, "ls-files", "--others", "-z", "--"):
        # No additions, including ignored build artifacts in the disposable checkout.
        raise ValueError(_UNSAFE)
    if _git(root, "diff", *_FLAGS, "--name-only", "-z", "HEAD", "--"):
        raise ValueError(_INVALID)
    names = _records(_git(tree, "diff", *_FLAGS, "--name-status", "-z", "HEAD", "--"))
    if (not names or len(names)%2 or any(s!=b"M" for s in names[::2])):
        raise ValueError(_UNSAFE)
    files = sorted(n.decode("utf-8") for n in names[1::2])
    if len(files)!=len(set(files)) or not set(files)<=set(scope):
        raise ValueError(_UNSAFE)
    old, new, touched = {}, {}, {}
    total = scope_total = 0
    for name in sorted(source):
        changed = name in files
        cap = min(MAX_TEXT if changed else MAX_FILE, MAX_TREE-total)
        if cap < 0:
            raise ValueError(_UNSAFE)
        b = _file(tree, name, cap, changed)
        if not changed:
            # Checkout EOL conversions may differ from the primary root. Compare
            # this checkout to its own pinned, raw-byte creation manifest.
            total += len(b)
            if _sha(b)!=baseline[name]:
                raise ValueError(_UNSAFE)
            continue
        a = _file(root, name, cap, True)
        total += max(len(a),len(b))
        scope_total += len(a)+len(b)
        mode, oid = source[name]
        if (a==b or _sha(b)==baseline[name] or scope_total>MAX_INPUT or _blob(a, len(oid))!=oid):
            # Filters/checkout normalization may diverge from the HEAD bytes.
            # Do not silently reinterpret such a file or normalize its endings.
            raise ValueError(_UNSAFE)
        old[name], new[name] = a, b
        touched[name] = (_sha(a), _sha(b))
    patch = _git(tree, "diff", *_FLAGS, "--full-index", "--unified=3", "--src-prefix=a/",
                 "--dst-prefix=b/", "HEAD", "--", *files, limit=MAX_PATCH)
    # Native Git produced the patch; prove it encodes the exact raw blob pairs
    # (not a filtered/normalized postimage) and targets precisely these paths.
    pairs = re.findall(rb"^index ([a-f0-9]{40,64})\.\.([a-f0-9]{40,64}) (100(?:644|755))$", patch, re.M)
    expected = [(source[n][1].encode(), _blob(new[n], len(source[n][1])).encode(), source[n][0].encode()) for n in files]
    if not patch or sorted(pairs)!=sorted(expected):
        raise ValueError(_UNSAFE)
    statrows = _records(_git(root, "apply", "--numstat", "-z", "-", data=patch))
    names = []
    for r in statrows:
        adds, dels, name = r.split(b"\t",2)
        if not adds.isdigit() or not dels.isdigit():
            raise ValueError(_UNSAFE)
        names.append(name.decode("utf-8"))
    if sorted(names)!=files:
        raise ValueError(_UNSAFE)
    patch.decode("utf-8")
    binding = {"base_head":head,"fingerprint":info["fingerprint"],"scope":scope,"files":files,
               "index_hash":_sha(_json(source).encode()),"images":touched,"diff_hash":_sha(patch)}
    return {**binding, "_root":root,"_tree":tree,"_patch":patch,"_new":new}


def _binding(det):
    return {k:v for k,v in det.items() if not k.startswith("_")}

class WorktreeReview:
    """One local Studio service object. A new review supersedes previous permission."""
    def __init__(self, workspace_or_path, store=None):
        self.store = store if store is not None else WorktreeStore(workspace_or_path)
        p = Path(getattr(workspace_or_path, "path", workspace_or_path)).resolve()
        self._uri = p.as_uri()
        self._mutex = p.with_name(p.name + ".studio-apply.lock")
        self._caps = {}
        self._epoch = secrets.token_hex(16)
        self._lock = threading.RLock()
        with closing(sqlite3.connect(self._uri+"?mode=ro&immutable=1", uri=True)) as probe:
            if not {"id","name","root"} <= {r[1] for r in probe.execute("PRAGMA table_info(folders)")}:
                raise ValueError("Нужна рабочая база Studio.")
        with self._tx(True) as cx:
            cx.execute("""CREATE TABLE IF NOT EXISTS studio_worktree_reviews (
                    id INTEGER PRIMARY KEY,folder INTEGER NOT NULL REFERENCES folders(id),
                    worktree INTEGER NOT NULL,version INTEGER NOT NULL,digest TEXT NOT NULL UNIQUE,
                    binding TEXT NOT NULL,state TEXT NOT NULL,checks TEXT NOT NULL,
                    created REAL NOT NULL,updated REAL NOT NULL,writer TEXT,
                    UNIQUE(folder,worktree,version))""")

    @contextmanager
    def _tx(self, write=False):
        with closing(sqlite3.connect(self._uri+("?mode=rw" if write else "?mode=ro"), uri=True, timeout=5)) as cx:
            cx.row_factory = sqlite3.Row
            cx.execute("PRAGMA foreign_keys=ON")
            if not write:
                cx.execute("PRAGMA query_only=ON")
            with cx:
                cx.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                yield cx

    @contextmanager
    def _gate(self):
        """One OS-released writer across all Studio processes sharing this DB."""
        try:
            fd = os.open(self._mutex, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(fd)
        st = self._mutex.lstat()
        if (_link(st) or not stat.S_ISREG(st.st_mode) or st.st_nlink!=1
                or self._mutex.resolve()!=self._mutex):
            raise ValueError("Недопустимый путь локальной блокировки.")
        with closing(sqlite3.connect(self._mutex.as_uri()+"?mode=rw", uri=True, timeout=0)) as gate:
            try:
                gate.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError as exc:
                if getattr(exc,"sqlite_errorcode",None) in (sqlite3.SQLITE_BUSY,sqlite3.SQLITE_LOCKED):
                    yield False
                    return
                raise ValueError("Локальная блокировка переноса недоступна.") from None
            try:
                yield True
            finally:
                gate.rollback()

    @staticmethod
    def _record(cx, folder, tree, review_id):
        row = cx.execute(f"SELECT * FROM {_TABLE} WHERE folder=? AND worktree=? AND id=?",
                         (_id(folder),_id(tree),_id(review_id))).fetchone()
        if row is None:
            raise ValueError("Проверка не найдена в этом проекте.")
        return row

    def _public(self, row):
        bind = json.loads(row["binding"])
        response = {k:row[k] for k in ("id","folder","worktree","version","digest","state","created","updated")}
        # Metadata only: no persisted plaintext patch, local path, capability or raw output.
        return response | {k:bind[k] for k in ("base_head","diff_hash","scope","files")} | {"checks":json.loads(row["checks"])}

    def recover(self):
        """Call only after primary server bind. No patch inspection, disk write to repos or replay."""
        with self._lock, self._gate() as acquired:
            if not acquired:
                return 0  # Another live Studio is still applying; do not interrupt it.
            self._caps.clear()
            with self._tx(True) as cx:
                return cx.execute(f"UPDATE {_TABLE} SET state='interrupted',updated=? WHERE state='applying'",
                                  (time.time(),)).rowcount

    def get(self, folder, worktree, review_id):
        with self._tx() as cx:
            return self._public(self._record(cx,folder,worktree,review_id))

    def list(self, folder, worktree):
        self.store.get(_id(folder),_id(worktree))
        with self._tx() as cx:
            return [self._public(r) for r in cx.execute(
                f"SELECT * FROM {_TABLE} WHERE folder=? AND worktree=? ORDER BY version DESC LIMIT 50",
                (folder,worktree))]

    def _snapshot(self, folder, tree):
        try:
            return _detail(self.store, _id(folder), _id(tree))
        except (OSError, UnicodeError, KeyError, TypeError):
            raise ValueError(_INVALID) from None

    def review(self, folder, worktree):
        with self._lock:
            det = self._snapshot(folder,worktree)
            binding = _json(_binding(det))
            with self._tx(True) as cx:
                prev = cx.execute(f"SELECT version,state FROM {_TABLE} WHERE folder=? AND worktree=? ORDER BY version DESC LIMIT 1",
                                  (folder,worktree)).fetchone()
                if prev and prev["state"] in ("applying","interrupted"):
                    raise ValueError(_UNCERTAIN)
                ver = 1 if prev is None else prev["version"]+1
                if ver>MAX_REVIEWS:
                    raise ValueError("Исчерпан лимит проверок этой рабочей копии.")
                digest = _sha(_json([folder,worktree,ver,binding,secrets.token_hex(16)]).encode())
                stamp = time.time()
                rid = cx.execute(f"""INSERT INTO {_TABLE} (folder,worktree,version,digest,binding,state,checks,created,updated)
                         VALUES(?,?,?,?,?,'reviewed','[]',?,?)""",
                         (folder,worktree,ver,digest,binding,stamp,stamp)).lastrowid
                row = self._record(cx,folder,worktree,rid)
            self._caps.pop((folder,worktree),None)
            return self._public(row) | {"diff":det["_patch"].decode("utf-8")}

    def _bound(self, cx, folder, tree, rid, digest):
        row = self._record(cx,folder,tree,rid)
        newest = cx.execute(f"SELECT MAX(version) FROM {_TABLE} WHERE folder=? AND worktree=?",
                            (folder,tree)).fetchone()[0]
        if (type(digest) is not str or len(digest)!=64 or row["digest"]!=digest or row["version"]!=newest):
            raise ValueError(_INVALID)
        return row

    def _require_state(self, row, *states):
        if row["state"] not in states:
            raise ValueError(_UNCERTAIN if row["state"] in ("applying","interrupted") else
                             "Сначала выполните проверку и отдельное явное подтверждение.")

    def _fresh(self, row):
        det = self._snapshot(row["folder"],row["worktree"])
        if _json(_binding(det))!=row["binding"]:
            raise ValueError(_INVALID)
        return det

    def _update(self, cx, row, state, checks=None):
        cx.execute(f"UPDATE {_TABLE} SET state=?,checks=?,updated=?,writer=? WHERE id=?",
                   (state,row["checks"] if checks is None else _json(checks),time.time(),
                    self._epoch if state=="applying" else None,row["id"]))
        return self._public(self._record(cx,row["folder"],row["worktree"],row["id"]))

    def verify(self, folder, worktree, review_id, digest):
        with self._lock:
            with self._tx() as cx:
                row = self._bound(cx,folder,worktree,review_id,digest)
                self._require_state(row,"reviewed","verified")
            try:
                det = self._fresh(row)
                _git(det["_root"],"apply","--check","--whitespace=nowarn","-",data=det["_patch"])
                checks = _syntax(det)
            except ValueError:
                with self._tx(True) as cx:
                    row = self._bound(cx,folder,worktree,review_id,digest)
                    self._require_state(row,"reviewed","verified")
                    self._update(cx,row,"failed")
                raise
            with self._tx(True) as cx:
                row = self._bound(cx,folder,worktree,review_id,digest)
                self._require_state(row,"reviewed","verified")
                return self._update(cx,row,"verified",checks)

    def approve(self, folder, worktree, review_id, digest, confirmed=False):
        if confirmed is not True:
            raise ValueError("Нужно отдельное явное подтверждение точного патча.")
        with self._lock:
            with self._tx() as cx:
                row = self._bound(cx,folder,worktree,review_id,digest)
                self._require_state(row,"verified","approved")
            try:
                self._fresh(row)
            except ValueError:
                self._caps.pop((folder,worktree),None)
                with self._tx(True) as cx:
                    row=self._bound(cx,folder,worktree,review_id,digest)
                    self._require_state(row,"verified","approved")
                    self._update(cx,row,"failed")
                raise
            with self._tx(True) as cx:
                row = self._bound(cx,folder,worktree,review_id,digest)
                self._require_state(row,"verified","approved")
                if row["state"]=="approved":
                    self._cap(folder,worktree,review_id,digest)
                    return self._public(row)
                result = self._update(cx,row,"approved")
            self._caps[(folder,worktree)] = (review_id,digest,time.monotonic()+APPROVAL_SECONDS)
            return result

    def _cap(self, folder, tree, rid, digest):
        cap = self._caps.get((folder,tree))
        if not cap or cap[:2]!=(rid,digest) or time.monotonic()>=cap[2]:
            raise ValueError("Срок подтверждения истёк или Studio перезапущена. Откройте новую проверку.")

    def apply(self, folder, worktree, review_id, digest, confirmed=False):
        if confirmed is not True:
            raise ValueError("Перенос в основную папку требует отдельного подтверждения.")
        with self._lock, self._gate() as acquired:
            if not acquired:
                raise ValueError("Другой экземпляр Studio уже переносит правки; ничего не применено.")
            with self._tx() as cx:
                row = self._bound(cx,folder,worktree,review_id,digest)
                if row["state"]=="applied":
                    return self._public(row)  # acknowledgement, not another write
                self._require_state(row,"approved")
            self._cap(folder,worktree,review_id,digest)
            try:
                det = self._fresh(row)
                _git(det["_root"],"apply","--check","--whitespace=nowarn","-",data=det["_patch"])
                if _syntax(det)!=json.loads(row["checks"]):
                    raise ValueError(_INVALID)
            except ValueError:
                # A stale diff cannot be reverted to the old bytes to revive consent.
                self._caps.pop((folder,worktree),None)
                with self._tx(True) as cx:
                    row=self._bound(cx,folder,worktree,review_id,digest)
                    self._require_state(row,"approved")
                    self._update(cx,row,"failed")
                raise
            with self._tx(True) as cx:
                row = self._bound(cx,folder,worktree,review_id,digest)
                self._require_state(row,"approved")
                self._cap(folder,worktree,review_id,digest)
                self._update(cx,row,"applying")
            self._caps.pop((folder,worktree),None)
            try:
                # Revalidate AFTER durable one-shot claim. Git performs its own final
                # hunk check on write; no --index, --cached, --3way, --reject or force.
                det = self._fresh(row)
                root = det["_root"]
                _git(root,"apply","--whitespace=nowarn","-",data=det["_patch"])
                if (any(_file(root,n,MAX_TEXT)!=det["_new"][n] for n in det["files"])
                        or _git(root,"rev-parse","--verify","HEAD").decode("ascii").strip()!=det["base_head"]
                        or _sha(_json(_inventory(root)).encode())!=det["index_hash"]
                        or set(_records(_git(root,"diff",*_FLAGS,"--name-only","-z","HEAD","--")))
                        !={n.encode() for n in det["files"]}):
                    raise ValueError(_UNCERTAIN)
                end = "applied"
            except (ValueError, OSError, TypeError, KeyError, sqlite3.Error):
                end = "interrupted"
            with self._tx(True) as cx:
                row = self._bound(cx,folder,worktree,review_id,digest)
                self._require_state(row,"applying")
                answer = self._update(cx,row,end)
            if end=="interrupted":
                raise ValueError(_UNCERTAIN)
            return answer
