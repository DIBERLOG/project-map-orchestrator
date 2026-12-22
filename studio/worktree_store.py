"""Local detached Git worktrees. Never runs repository programs, custom Git drivers or hooks.

Only a regular primary working tree on a local disk is supported. Worktree creation
necessarily writes a linked checkout and administrative entries in .git/worktrees,
but never edits the original tracked files, branch/HEAD, or index. Failed creations
are retained for inspection; there is no force/remove/prune, commit or push here.
This is not OS isolation from another process running as the same user.
"""
from contextlib import contextmanager
from functools import wraps
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import sqlite3
import stat
import subprocess
import threading
import unicodedata

from . import context_mode as cm


MAX_FILES, MAX_ENTRIES, MAX_FILE, MAX_TREE = 4096, 40000, 8_000_000, 128_000_000
MAX_SCOPE, MAX_SCOPED_BYTES = 32, 500000
HEX = re.compile(r"[0-9a-f]{40}\Z")
RESERVED = re.compile(r"^(?:con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\.|$)",re.I)
BLOCK = re.compile(r"(?:^|[_. -])(?:ci|cd|config(?:uration)?|settings?|hooks?|credentials?|secrets?|tokens?|passwords?|certificates?|keys?|workflows?)(?:[_. -]|$)",re.I)
SUFFIXES = frozenset(".py .js .jsx .cjs .mjs .ts .tsx .css .rs .go .java .kt .html .md .txt .c .h .cpp .hpp .cs .swift .rb .php .sql".split())
BAD = frozenset("dockerfile makefile jenkinsfile vagrantfile procfile gemfile rakefile package.json cargo.toml pyproject.toml setup.py conftest.py tox.ini".split())
HOOKS = {"pre-commit","post-commit","pre-push","post-checkout","post-merge","pre-receive","post-receive","update","reference-transaction"}


def _error(msg):
    raise ValueError(msg)


def _path(v):
    if (type(v) is not str or not 1<=len(v)<=480 or v!=unicodedata.normalize("NFC",v)
            or any(unicodedata.category(c) in {"Cf","Cc","Cs"} or c in '\\:*?"<>|[]' for c in v)):
        _error("Unsupported relative file path.")
    for p in v.split("/"):
        if (not p or p in {".",".."} or p.endswith((" ",".")) or p.startswith("-")
                or "~" in p or RESERVED.search(p) or p.casefold()==".git"):
            _error("Unsafe repository path.")
    return v


def scope_path(path):
    _path(path)
    if (any(part.startswith(".") or part.casefold() in cm.SKIP|BAD|HOOKS or BLOCK.search(part)
            or cm.PRIVATE_NAME.search(part) for part in path.split("/"))
            or Path(path).suffix.casefold() not in SUFFIXES or cm.sensitive_text(path)):
        _error("Scope must consist of ordinary existing source or documentation files.")
    return path


def _id(x):
    if type(x) is not int or not 1<=x<2**63: _error("Invalid ID.")
    return x


def _io_errors(fn):
    @wraps(fn)
    def wrapped(*args,**kwargs):
        try:return fn(*args,**kwargs)
        except OSError as exc:raise ValueError("A required local path is unavailable or changed.") from exc
    return wrapped


def _stamp():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _git_exe():
    if os.name=="nt":
        pf=Path(os.environ.get("ProgramFiles",r"C:\Program Files"))
        located=shutil.which("git.exe")
        paths=[pf/"Git/cmd/git.exe"]+([Path(located)] if located else [])
        for p in paths:
            if p.is_file() and p.resolve().is_relative_to(pf.resolve()):
                return str(p.resolve())
    else:
        for p in (Path("/usr/bin/git"),Path("/usr/local/bin/git")):
            if p.is_file(): return str(p.resolve())
    _error("A system-installed Git executable is required.")


def git_bytes(cwd, args, *, data=None, max_bytes=4194304):
    """Internal transport for trusted fixed argument vectors only. Not a command API."""
    if type(args) not in (tuple,list) or not args or args[0] not in {
            "config","rev-parse","ls-tree","ls-files","hash-object","status","cat-file",
            "worktree","diff","diff-index","diff-files","apply","check-attr","symbolic-ref"}:
        _error("Unsupported internal Git operation.")
    if (type(max_bytes) is not int or not 1<=max_bytes<=16_000_000 or
        data is not None and (type(data) is not bytes or len(data)>8_000_000)):
        _error("Git transport limit.")
    exe=_git_exe()
    env={k:os.environ[k] for k in ("SystemRoot","WINDIR","SystemDrive") if k in os.environ}
    env.update({"PATH":os.pathsep.join([str(Path(exe).parent)]+
                ([str(Path(env["SystemRoot"])/"System32")] if os.name=="nt" else ["/usr/bin","/bin"])),
        "GIT_CONFIG_NOSYSTEM":"1","GIT_CONFIG_GLOBAL":os.devnull,"GIT_ATTR_NOSYSTEM":"1",
        "GIT_TERMINAL_PROMPT":"0","GIT_OPTIONAL_LOCKS":"0","GIT_NO_LAZY_FETCH":"1",
        "GIT_NO_REPLACE_OBJECTS":"1","GIT_LFS_SKIP_SMUDGE":"1","GIT_PROTOCOL_FROM_USER":"0",
        "GIT_ALLOW_PROTOCOL":"","GIT_PAGER":"","LC_ALL":"C","LANG":"C"})
    opts=["core.hooksPath="+os.devnull,"core.fsmonitor=false","core.untrackedCache=false",
          "core.attributesFile="+os.devnull,"core.excludesFile="+os.devnull,"core.sparseCheckout=false",
          "core.autocrlf=input","core.quotePath=false","submodule.recurse=false","protocol.allow=never",
          "credential.helper=","gc.auto=0","maintenance.auto=false","fetch.writeCommitGraph=false",
          "core.protectNTFS=true","core.protectHFS=true","checkout.workers=1"]
    argv=[exe,"--no-pager","--literal-pathspecs",*(s for op in opts for s in ("-c",op)),*args]
    try:
        proc=subprocess.Popen(argv,cwd=cwd,env=env,stdin=subprocess.PIPE if data is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,shell=False,
            creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
    except OSError as exc: raise ValueError("Git unavailable.") from exc
    buf=bytearray(); errors=[]
    def read():
        try:
            with proc.stdout as pipe:
                while True:
                    block=pipe.read(65536)
                    if not block: break
                    if len(buf)+len(block)>max_bytes:
                        errors.append("limit");proc.kill();break
                    buf.extend(block)
        except OSError: errors.append("read")
    def write():
        try:
            with proc.stdin as pipe: pipe.write(data)
        except OSError: errors.append("write")
    threads=[threading.Thread(target=read,daemon=True)]
    if data is not None: threads.append(threading.Thread(target=write,daemon=True))
    for t in threads:t.start()
    try: rc=proc.wait(timeout=35)
    except subprocess.TimeoutExpired:
        proc.kill();proc.wait();rc=-1
    for t in threads:t.join(timeout=3)
    if rc!=0 or errors or any(t.is_alive() for t in threads):
        _error("Git refused the operation or exceeded a safety limit.")
    return bytes(buf)


def _plain(root,p,limit):
    return cm._read(root,p,limit,control=True)


def _same(a,b):
    return os.path.normcase(os.path.normpath(a))==os.path.normcase(os.path.normpath(b))


def _check_anchor(root):
    try:return cm._anchor(Path(root))
    except (OSError,ValueError) as exc:raise ValueError("Path or filesystem identity is unsafe.") from exc


def _control_attrs(raw):
    try:s=raw.decode("utf-8-sig")
    except UnicodeError: _error("Unsupported .gitattributes text.")
    for line in s.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):continue
        parts=line.split()
        if (len(parts)<2 or len(parts)>8 or len(line)>512 or parts[0].startswith(("[","!","-"))
                or any(x not in {"text","-text","text=auto","eol=lf","eol=crlf","binary"} for x in parts[1:])):
            _error("Custom Git attributes/drivers are not supported.")


def _walk(root, *, admin=False):
    count=0; pending=[root]
    while pending:
        parent=pending.pop()
        with os.scandir(parent) as entries:
            for ent in entries:
                count+=1
                if count>MAX_ENTRIES: _error("Too many filesystem entries.")
                p=Path(ent.path); n=ent.name.casefold()
                st=p.lstat() if admin else ent.stat(follow_symlinks=False)
                if cm._is_link(st):_error("Symlinks and filesystem reparse points are not supported.")
                if not admin and parent==root and n==".git":continue
                if not admin and n in (".git",".gitmodules"): _error("Nested Git repositories/submodules are not supported.")
                if stat.S_ISDIR(st.st_mode):pending.append(p)
                elif not stat.S_ISREG(st.st_mode):_error("Unsupported filesystem entry.")
                elif not admin and n==".gitattributes":_control_attrs(_plain(root,p,65536))
                elif admin and st.st_nlink!=1 and p.relative_to(root).parts[0]!="objects":
                    _error("Linked Git metadata is unsafe.")


def _policy(root):
    _check_anchor(root);g=root/".git"
    if not g.is_dir() or not cm._inside(root,g):_error("Select the primary Git worktree root.")
    _walk(g,admin=True)
    for name in ("commondir","config.worktree","info/sparse-checkout","objects/info/alternates",
                 "objects/info/http-alternates","info/grafts","shallow","index.lock","MERGE_HEAD",
                 "CHERRY_PICK_HEAD","REVERT_HEAD","rebase-merge","rebase-apply","BISECT_LOG"):
        if os.path.lexists(g/name):_error("Unsupported or changing Git repository metadata.")
    if any((g/"objects/pack").glob("*.promisor")): _error("Partial clones are not supported.")
    if (g/"info/attributes").exists():_control_attrs(_plain(g,g/"info/attributes",65536))
    file=g/"config"
    if not file.is_file() or file.stat().st_size>131072: _error("Unavailable Git configuration.")
    names=git_bytes(root,["config","--no-includes","--file",str(file),"--null","--name-only","--list"],max_bytes=131072)
    # Fetch and upstream references are inert metadata; these commands never fetch.
    for raw in names.rstrip(b"\0").split(b"\0"):
        key=raw.decode("utf-8","strict").casefold()
        if not (key in {"core.repositoryformatversion","core.filemode","core.bare","core.logallrefupdates",
                    "core.symlinks","core.ignorecase","core.autocrlf","core.eol","core.safecrlf",
                    "user.name","user.email","init.defaultbranch"}
                or re.fullmatch(r"remote\.[\w./-]+\.(?:url|fetch|pushurl|tagopt)",key)
                or re.fullmatch(r"branch\.[\w./-]+\.(?:remote|merge|pushremote|description)",key)):
            _error("This repository has unsupported Git configuration (includes/drivers are not run).")
    _walk(root)
    root_result=git_bytes(root,["rev-parse","--show-toplevel"]).decode().rstrip("\r\n")
    if not _same(root_result,str(root)) or git_bytes(root,["rev-parse","--is-bare-repository"]).strip()!=b"false":
        _error("Select the exact checked-out repository root.")
    return g


def _list0(b):
    if not b:return []
    if not b.endswith(b"\0"):_error("Invalid Git response.")
    return b[:-1].split(b"\0")


def _tree(root,base):
    files={};total=0;names={}
    for row in _list0(git_bytes(root,["ls-tree","-r","-l","-z","--full-tree",base])):
        meta,path=row.split(b"\t",1);mode,typ,oid,length=meta.split()
        p=_path(path.decode("utf-8"))
        if (typ!=b"blob" or mode not in (b"100644",b"100755") or not HEX.fullmatch(oid.decode())
                or not length.isdigit() or int(length)>MAX_FILE or p.casefold() in names
                or any(x.casefold()==".gitmodules" for x in p.split("/"))):
            _error("Unsupported, duplicate, or oversized tracked file (symlinks/submodules are refused).")
        if any(x.casefold() in {"secrets","credentials","certificates","private","keys"} or cm.PRIVATE_NAME.search(x)
               or x.casefold()==".env" or x.casefold().startswith(".env.") for x in p.split("/")):
            _error("A private-looking tracked path cannot be copied to a worktree.")
        names[p.casefold()]=p; files[p]=(mode,oid); total+=int(length)
        if len(files)>MAX_FILES or total>MAX_TREE:_error("Repository exceeds worktree size limits.")
        if p.split("/")[-1].casefold()==".gitattributes":
            if int(length)>65536:_error("Git attributes file is too large.")
            _control_attrs(git_bytes(root,["cat-file","blob",oid.decode()],max_bytes=65536))
    if not files:_error("An existing nonempty Git commit is required.")
    return files


def _index(root,files):
    index={}
    for row in _list0(git_bytes(root,["ls-files","--stage","-z"])):
        meta,p=row.split(b"\t",1);mode,oid,stage=meta.split()
        if stage!=b"0":_error("The index contains a conflict.")
        index[p.decode()]=(mode,oid)
    flags=_list0(git_bytes(root,["ls-files","-v","-z"]))
    if files!=index or len(flags)!=len(index) or any(not item.startswith(b"H ") for item in flags):
        _error("Staging, sparse paths and assume-unchanged flags are not supported.")


def _head(root):
    h=git_bytes(root,["rev-parse","--verify","HEAD^{commit}"],max_bytes=100).decode().strip()
    if not HEX.fullmatch(h):_error("A SHA-1-format local Git commit is required.")
    return h


def _digest(obj):
    return hashlib.sha256(json.dumps(obj,ensure_ascii=False,sort_keys=True,separators=(",",":")).encode()).hexdigest()


def _base(root,scope):
    head=_head(root); files=_tree(root,head);_index(root,files)
    if set(scope)-set(files):_error("Scope includes a file not tracked in the current commit.")
    if git_bytes(root,["status","--porcelain=v1","-z","--untracked-files=all","--ignore-submodules=none","--no-renames"]):
        _error("Original checkout must be clean (including untracked files).")
    # Compare every tracked working file to the actual blob, including files Git's stat cache thinks clean.
    paths=sorted(files);readset=[];total=0
    for p in paths:
        raw=_plain(root,root/p,MAX_FILE);total+=len(raw)
        if total>MAX_TREE:_error("Working files exceed the worktree limit.")
        readset.append((p,files[p][0].decode(),files[p][1].decode(),hashlib.sha256(raw).hexdigest()))
    computed=git_bytes(root,["hash-object","--stdin-paths"],data=("\n".join(paths)+"\n").encode()).splitlines()
    if computed!=[files[p][1] for p in paths]:_error("A working file does not match the base commit.")
    for p in scope:
        rules=[]; base=root
        exclude=root/".git/info/exclude"
        if exclude.exists():rules.extend(cm._control(root,exclude,""))
        for part in p.split("/"):
            rel=base.relative_to(root).as_posix() if base!=root else ""
            for name in (".gitignore",".ignore",".studioignore"):
                if (base/name).exists():rules.extend(cm._control(root,base/name,rel))
            base=base/part
            if len(rules)>1000 or cm._excluded(base.relative_to(root).as_posix(),part,rules):
                _error("A scoped file is ignored or private.")
        data=_plain(root,base,MAX_SCOPED_BYTES)
        if cm.sensitive_text(data.decode("utf-8-sig")): _error("Scoped files must be nonsecret UTF-8 text.")
    return head,_digest([head,readset]),files


def _ident(p):
    s=p.lstat()
    if not s.st_ino or cm._is_link(s) or not stat.S_ISDIR(s.st_mode):_error("Unsafe directory identity.")
    return str(s.st_dev)+":"+str(s.st_ino)


def _pointer(root,path):
    data=_plain(root,path,4096).decode("utf-8")
    if len(data.splitlines())!=1:_error("Invalid linked checkout metadata.")
    return data.rstrip("\r\n")


def _linked(root,dest,base,files):
    _check_anchor(dest);_walk(dest)
    w=root/".git"/"worktrees"/dest.name
    if not w.is_dir() or not cm._inside(root,w):_error("Missing managed worktree metadata.")
    p=_pointer(dest,dest/".git")
    if (not p.startswith("gitdir: ") or not Path(p[8:]).is_absolute() or not _same(p[8:],str(w))
            or not _same(_pointer(root,w/"gitdir"),str(dest/".git"))
            or _pointer(root,w/"commondir").replace("\\","/")!="../.."
            or _pointer(root,w/"HEAD")!=base or _head(dest)!=base
            or not _same(git_bytes(dest,["rev-parse","--show-toplevel"]).decode().rstrip("\r\n"),str(dest))):
        _error("Linked path, repository, or detached HEAD differs from the original registration.")
    if any((w/name).exists() for name in ("config.worktree","info/sparse-checkout","index.lock","MERGE_HEAD",
                                           "rebase-merge","rebase-apply","CHERRY_PICK_HEAD")):
        _error("Unsupported linked worktree state.")
    _index(dest,files)


class WorktreeStore:
    """Registered-folder ledger with immutable checkout identity. No deletion API."""
    def __init__(self,workspace):
        self.db=Path(getattr(workspace,"path",workspace)).absolute()
        _check_anchor(self.db.parent)
        if self.db.is_symlink() or not self.db.is_file():_error("An existing Studio database is required.")
        self.managed_dir=self.db.parent/"worktrees"
        with self._tx() as cx:
            cx.execute("SELECT id,root FROM folders LIMIT 0")
            cx.executescript("""
            CREATE TABLE IF NOT EXISTS studio_worktrees(
                id INTEGER PRIMARY KEY,folder INTEGER NOT NULL REFERENCES folders, state TEXT NOT NULL,
                root TEXT NOT NULL,path TEXT NOT NULL UNIQUE,base_head TEXT NOT NULL,fingerprint TEXT NOT NULL,
                scope TEXT NOT NULL,root_identity TEXT NOT NULL,linked_identity TEXT NOT NULL DEFAULT '',
                baseline TEXT NOT NULL DEFAULT '{}',created TEXT NOT NULL,updated TEXT NOT NULL);
            CREATE TRIGGER IF NOT EXISTS studio_wt_config_immutable BEFORE UPDATE OF
              folder,root,path,base_head,fingerprint,scope,root_identity,created ON studio_worktrees
              BEGIN SELECT RAISE(ABORT,'immutable worktree registration'); END;
            CREATE TRIGGER IF NOT EXISTS studio_wt_finish_immutable BEFORE UPDATE OF
              state,linked_identity,baseline ON studio_worktrees WHEN OLD.state!='creating'
              OR NEW.state NOT IN ('ready','failed')
              BEGIN SELECT RAISE(ABORT,'immutable worktree receipt'); END;
            """)

    @contextmanager
    def _tx(self,write=False):
        cx=sqlite3.connect(self.db,timeout=10)
        cx.row_factory=sqlite3.Row
        try:
            cx.execute("PRAGMA foreign_keys=ON")
            if write:cx.execute("BEGIN IMMEDIATE")
            with cx:yield cx
        finally:cx.close()

    def _root(self,cx,folder):
        row=cx.execute("SELECT root FROM folders WHERE id=?",(_id(folder),)).fetchone()
        if not row:_error("Unknown registered folder.")
        root=_check_anchor(Path(row[0]))
        if root.is_relative_to(self.managed_dir) or self.managed_dir.is_relative_to(root):
            _error("The managed directory must be outside the source repository.")
        return root

    def _row(self,cx,folder,worktree):
        row=cx.execute("SELECT * FROM studio_worktrees WHERE folder=? AND id=?",(_id(folder),_id(worktree))).fetchone()
        if not row:_error("Unknown worktree in the selected folder.")
        return row

    @staticmethod
    def _public(row):
        out={k:row[k] for k in ("id","folder","state","root","path","base_head","fingerprint","created","updated")}
        out["scope"]=json.loads(row["scope"])
        return out

    def get(self,folder,worktree):
        with self._tx() as cx:return self._public(self._row(cx,folder,worktree))

    def list(self,folder,limit=50):
        if type(limit) is not int or not 1<=limit<=100:_error("Invalid list limit.")
        with self._tx() as cx:
            self._root(cx,folder)
            return [self._public(r) for r in cx.execute("SELECT * FROM studio_worktrees WHERE folder=? ORDER BY id DESC LIMIT ?",(folder,limit))]

    def _place(self,root,dest):
        if (dest.parent!=self.managed_dir or not re.fullmatch("wt-[a-f0-9]{32}",dest.name)
                or dest.is_relative_to(root) or root.is_relative_to(dest)):
            _error("Invalid managed worktree path.")
        _check_anchor(self.managed_dir)

    @contextmanager
    def _guard(self):
        # Separate SQLite OS lock; never hold the Studio dashboard database while running Git.
        # OS releases this after process death. A second instance cannot recover an active creator.
        p=self.db.with_name(self.db.name+".worktree-create.lock")
        for candidate in (p,*(Path(str(p)+ext) for ext in ("-journal","-shm","-wal"))):
            if os.path.lexists(candidate):
                st=candidate.lstat()
                if cm._is_link(st) or st.st_nlink!=1 or not stat.S_ISREG(st.st_mode):
                    _error("Unsafe worktree lock metadata.")
        cx=sqlite3.connect(p,timeout=0)
        try:
            try:cx.execute("BEGIN EXCLUSIVE")
            except sqlite3.OperationalError as exc:
                if getattr(exc,"sqlite_errorcode",None) in (sqlite3.SQLITE_BUSY,sqlite3.SQLITE_LOCKED):
                    yield False
                    return
                raise
            yield True
        finally:cx.close()

    @_io_errors
    def create(self,folder,scope):
        with self._tx() as cx:self._root(cx,folder)
        with self._guard() as owned:
            if not owned:_error("A worktree creation/recovery is already in progress.")
            return self._create(folder,scope)

    def _create(self,folder,scope):
        if type(scope) is not list or not 1<=len(scope)<=MAX_SCOPE:_error("Provide 1 to 32 exact source paths.")
        scope=sorted(scope_path(x) for x in scope)
        if len(set(p.casefold() for p in scope))!=len(scope):_error("Duplicate scope path.")
        with self._tx() as cx:root=self._root(cx,folder)
        _policy(root);base,fp,files=_base(root,scope)
        self.managed_dir.mkdir(mode=0o700,parents=False,exist_ok=True)
        dest=self.managed_dir/("wt-"+secrets.token_hex(16));self._place(root,dest)
        if os.path.lexists(dest) or os.path.lexists(root/".git"/"worktrees"/dest.name):_error("Worktree path collision.")
        ident=_ident(root)+"|"+_ident(root/".git");now=_stamp()
        with self._tx(True) as cx:
            if self._root(cx,folder)!=root or cx.execute("SELECT COUNT(*) FROM studio_worktrees").fetchone()[0]>=256:
                _error("Changed workspace or worktree registration limit.")
            i=cx.execute("""INSERT INTO studio_worktrees(folder,state,root,path,base_head,fingerprint,scope,
                          root_identity,created,updated) VALUES(?,'creating',?,?,?,?,?,?,?,?)""",
                         (folder,str(root),str(dest),base,fp,json.dumps(scope,ensure_ascii=False),ident,now,now)).lastrowid
        try:
            # Direct fixed invocation at pinned object, not at a branch name; hooks are disabled.
            git_bytes(root,["worktree","add","--detach","--",str(dest),base])
            _policy(root);_linked(root,dest,base,files)
            if _ident(root)+"|"+_ident(root/".git")!=ident or _base(root,scope)[:2]!=(base,fp):
                _error("The source changed while creating the worktree.")
            baseline={p:hashlib.sha256(_plain(dest,dest/p,MAX_FILE)).hexdigest() for p in sorted(files)}
            if git_bytes(dest,["status","--porcelain=v1","-z","--untracked-files=all","--ignore-submodules=none","--no-renames"]):
                _error("The new linked checkout is not clean.")
            with self._tx(True) as cx:
                cx.execute("UPDATE studio_worktrees SET state='ready',linked_identity=?,baseline=?,updated=? WHERE id=? AND state='creating'",
                    (_ident(dest)+"|"+_ident(root/".git/worktrees"/dest.name),json.dumps(baseline,ensure_ascii=False),_stamp(),i))
        except BaseException:
            with self._tx(True) as cx:
                cx.execute("UPDATE studio_worktrees SET state='failed',updated=? WHERE id=? AND state='creating'",(_stamp(),i))
            raise
        return self.get(folder,i)

    def recover(self):
        """Called only after binding the Studio server: never remove or retry interrupted creation."""
        with self._tx() as cx:
            if cx.execute("SELECT 1 FROM studio_worktrees WHERE state='creating' LIMIT 1").fetchone() is None:return 0
        with self._guard() as owned:
            if not owned:return 0
            with self._tx(True) as cx:
                return cx.execute("UPDATE studio_worktrees SET state='failed',updated=? WHERE state='creating'",(_stamp(),)).rowcount

    def baseline(self,folder,worktree):
        """For the internal reviewer only: initial raw SHA256 per managed tracked path, not contents."""
        with self._tx() as cx:
            row=self._row(cx,folder,worktree)
            if row["state"]!="ready":_error("Worktree was not provisioned.")
            return json.loads(row["baseline"])

    @_io_errors
    def validate(self,folder,worktree,*,require_current=True):
        if type(require_current) is not bool:_error("Invalid validation setting.")
        with self._tx() as cx:
            root=self._root(cx,folder);row=self._row(cx,folder,worktree)
        if row["state"]!="ready" or str(root)!=row["root"] or _ident(root)+"|"+_ident(root/".git")!=row["root_identity"]:
            _error("Worktree or original registration is no longer valid.")
        dest=Path(row["path"]);self._place(root,dest)
        if _ident(dest)+"|"+_ident(root/".git/worktrees"/dest.name)!=row["linked_identity"]:_error("Managed checkout identity changed.")
        _policy(root)
        if require_current:
            head,fp,files=_base(root,json.loads(row["scope"]))
            if (head,fp)!=(row["base_head"],row["fingerprint"]):_error("The original HEAD/index/working bytes changed.")
        else:files=_tree(root,row["base_head"])
        _linked(root,dest,row["base_head"],files)
        return self._public(row)
