"""Owner-authored, versioned Studio memory. Stored notes are inert untrusted data.

No file contents are persisted as evidence, no shell/model/network calls, no
permissions/settings mutations, no automatic learning or cross-project recall.
Freshness checks a cited source range, not the truth of the author's conclusion.
A caller exposing agent recall must bind the agent identity and gate disclosure.
"""
from collections import defaultdict
from contextlib import closing, contextmanager
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import sqlite3
import unicodedata

from . import context_mode as cm


KINDS = ("working","episodic","semantic","procedural","goal")
ROLES = {"reader","dependency","summary","classifier","diff","test","memory"}
LIMIT_NOTES, LIMIT_VERSIONS = 500, 100
RECALL_CHARS, RECALL_BYTES, RECALL_CANDIDATES = 6000, 24576, 80
_PUBLIC = ("n.id,n.folder,n.kind,n.scope,n.agent,n.created,v.version,v.title,v.body,"
           "v.evidence,v.origin,v.changed AS updated")
_JOIN = (" FROM studio_memory_items n JOIN studio_memory_revisions v ON "
         "n.id=v.memory AND n.folder=v.folder ")
_EXTRA_SECRET = re.compile(r"(?:\bAIza[A-Za-z0-9_-]{30,}|\bnpm_[A-Za-z0-9]{24,}|"
                           r"\b(?:gho|glpat)-[A-Za-z0-9_-]{18,}|"
                           r"\b[a-z]+://[^/\s:]+:[^/\s@]+@)",re.I)


class StaleMemory(ValueError):
    """The note changed since the caller opened its current version."""


def _id(value):
    if type(value) is not int or not 1<=value<2**63:
        raise ValueError("Некорректный идентификатор или версия.")
    return value


def _safe(v, n, *, empty=False, multiline=False):
    if (type(v) is not str or len(v)>n or (not empty and not v.strip())
            or cm.sensitive_text(v) or _EXTRA_SECRET.search(v)
            or any(unicodedata.category(c) in ("Cc","Cf","Cs") and
                   not (multiline and c in "\t\r\n") for c in v)):
        raise ValueError("Проверьте длину текста и удалите возможные секреты или управляющие символы.")
    return v.strip()


def _owner(scope,agent):
    if type(scope) is not str or type(agent) is not str:
        raise ValueError("Выберите область памяти и агента.")
    if scope=="project" and not agent:
        return
    if (scope=="agent" and re.fullmatch(r"[a-z][a-z0-9_-]{0,39}",agent)
            and not cm.sensitive_text(agent) and not _EXTRA_SECRET.search(agent)):
        return
    raise ValueError("Для проекта оставьте агента пустым; для агента укажите его строчный идентификатор.")


def _kind(k):
    if type(k) is not str or k not in KINDS:
        raise ValueError("Неизвестный тип памяти.")


def _limit(x,upper):
    if type(x) is not int or not 1<=x<=upper:
        raise ValueError("Недопустимый лимит.")


def _query(q):
    text=_safe(q,180,empty=True)
    words=tuple(dict.fromkeys(text.casefold().split()))
    if len(words)>16:
        raise ValueError("Уточните запрос памяти.")
    return words


def _refs(rows):
    if rows is None:
        return []
    if type(rows) is not list or len(rows)>4:
        raise ValueError("Допустимо не более четырёх ссылок, без текста исходников.")
    result=[]; seen=set()
    for r in rows:
        if type(r) is not dict or set(r)!={"path","line","end_line","sha256"}:
            raise ValueError("Некорректные поля источника памяти.")
        p,a,b,h=(r[k] for k in ("path","line","end_line","sha256"))
        if (type(p) is not str or not 1<=len(p)<=512 or any(c in p for c in ("\\",":","\0"))
                or any(not part or part.startswith(".") for part in p.split("/"))
                or _safe(p,512)!=p or type(a) is not int or type(b) is not int
                or not 1<=a<=b<=cm.MAX_FILE+1 or b-a>=18 or type(h) is not str
                or not re.fullmatch(r"[a-f0-9]{64}",h) or (p,a,b,h) in seen):
            raise ValueError("Нужны уникальные ссылки на 1–18 строк с хешем файла из выбранного проекта.")
        seen.add((p,a,b,h))
        result.append({"path":p,"line":a,"end_line":b,"sha256":h})
    return result


def _origin(o):
    if o is None:
        return None
    if (type(o) is not dict or set(o)!={"run_id","role","note_index"} or type(o["role"]) is not str
            or o["role"] not in ROLES or type(o["note_index"]) is not int or not 0<=o["note_index"]<3):
        raise ValueError("Некорректное происхождение заметки специалиста.")
    return {"run_id":_id(o["run_id"]),"role":o["role"],"note_index":o["note_index"]}


def _key(r):
    return r["path"],r["line"],r["end_line"],r["sha256"]


def _fresh(root,references):
    """One bounded traversal for all requested paths, using exactly Context's file policy."""
    need=defaultdict(set)
    for r in references:
        need[r["path"]].add(_key(r))
    if not need:
        return set()
    good=set()
    try:
        for path,sha,text in cm._documents(cm._anchor(root),frozenset(need)):
            lines=cm._lines(text)
            for k in need[path]:
                _,a,b,h=k
                if sha!=h or b>len(lines):
                    continue
                excerpt="\n".join(lines[a-1:b])
                if excerpt.strip() and len(excerpt)<=1600:
                    good.add(k)
    except (OSError,ValueError,TypeError,RecursionError):
        return set()
    return good


def _public(rows,root):
    output=[]; all_refs=[]
    for row in rows:
        obj=dict(row)
        try:
            obj["evidence"]=_refs(json.loads(obj["evidence"]))
            obj["origin"]=_origin(json.loads(obj["origin"])) if obj["origin"] is not None else None
            # Recheck persisted fields before surfacing migrated/tampered data.
            _kind(obj["kind"]); _owner(obj["scope"],obj["agent"])
            _safe(obj["title"],160); _safe(obj["body"],2000,multiline=True)
        except (ValueError,TypeError,KeyError,RecursionError):
            raise ValueError("Некорректная запись памяти; данные не раскрыты.") from None
        all_refs.extend(obj["evidence"]); output.append(obj)
    fresh=_fresh(root,all_refs)
    for obj in output:
        evidence=obj["evidence"]
        obj["provenance"]="source" if evidence else "manual"
        obj["freshness"]=("current" if all(_key(r) in fresh for r in evidence) else "stale") if evidence else "unverified"
        obj["trusted"]=False
    return output


def _json(obj):
    return json.dumps(obj,ensure_ascii=False,sort_keys=True,separators=(",",":"))


def _stamp():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


class MemoryStore:
    """Only attach to an existing Studio workspace. Versions and ownership never move."""

    def __init__(self,workspace):
        path=Path(getattr(workspace,"path",workspace))
        if (not path.is_absolute() or str(path).startswith(("\\\\","//")) or path.is_symlink() or not path.is_file()):
            raise ValueError("Нужна существующая локальная рабочая база Studio.")
        self.path=path
        self._uri=path.as_uri()
        wal,shm=(path.with_name(path.name+s).is_file() for s in ("-wal","-shm"))
        if wal!=shm:
            raise ValueError("Рабочая база занята; повторите позже.")
        try:
            with closing(sqlite3.connect(self._uri+"?mode=ro"+("" if wal else "&immutable=1"),uri=True)) as cx:
                cx.execute("PRAGMA query_only=ON")
                if not self._studio(cx):
                    raise ValueError("Формат рабочей базы Studio не распознан.")
            with self._tx(True) as cx:
                if not self._studio(cx):
                    raise ValueError("Формат рабочей базы Studio не распознан.")
                cx.execute("""CREATE TABLE IF NOT EXISTS studio_memory_items(
                    id INTEGER PRIMARY KEY, folder INTEGER NOT NULL REFERENCES folders(id),
                    kind TEXT NOT NULL, scope TEXT NOT NULL, agent TEXT NOT NULL, created TEXT NOT NULL,
                    current_version INTEGER NOT NULL CHECK(current_version>=1), UNIQUE(folder,id))""")
                cx.execute("""CREATE TABLE IF NOT EXISTS studio_memory_revisions(
                    folder INTEGER NOT NULL, memory INTEGER NOT NULL, version INTEGER NOT NULL CHECK(version>=1),
                    title TEXT NOT NULL, body TEXT NOT NULL, evidence TEXT NOT NULL, origin TEXT,
                    changed TEXT NOT NULL, PRIMARY KEY(folder,memory,version),
                    FOREIGN KEY(folder,memory) REFERENCES studio_memory_items(folder,id))""")
                cx.execute("CREATE INDEX IF NOT EXISTS studio_memory_owner ON studio_memory_items(folder,scope,agent,kind)")
                for verb in ("UPDATE","DELETE"):
                    cx.execute(f"""CREATE TRIGGER IF NOT EXISTS studio_memory_no_{verb.lower()}_revision
                        BEFORE {verb} ON studio_memory_revisions BEGIN
                        SELECT RAISE(ABORT,'Memory revisions are immutable'); END""")
        except (OSError,sqlite3.Error):
            raise ValueError("Не удалось открыть хранилище памяти Studio.") from None

    @staticmethod
    def _studio(cx):
        return (cx.execute("SELECT 1 FROM pragma_table_list WHERE schema='main' AND type='table' AND name='folders'").fetchone()
                and {"id","name","root"}<={r[1] for r in cx.execute("PRAGMA table_info(folders)")})

    @contextmanager
    def _tx(self,write=False):
        with closing(sqlite3.connect(self._uri+("?mode=rw" if write else "?mode=ro"),uri=True,timeout=5)) as cx:
            cx.row_factory=sqlite3.Row
            cx.execute("PRAGMA foreign_keys=ON")
            cx.execute("PRAGMA trusted_schema=OFF")
            if not write:
                cx.execute("PRAGMA query_only=ON")
            with cx:
                cx.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                yield cx

    @staticmethod
    def _root(cx,folder):
        row=cx.execute("SELECT root FROM folders WHERE id=?",(_id(folder),)).fetchone()
        if row is None:
            raise ValueError("Проект памяти не найден.")
        return Path(row[0])

    @staticmethod
    def _current(cx,folder,memory,scope,agent):
        row=cx.execute("SELECT "+_PUBLIC+_JOIN+" WHERE n.folder=? AND n.id=? AND n.scope=? AND n.agent=? "
                       "AND v.version=n.current_version",(folder,_id(memory),scope,agent)).fetchone()
        if row is None:
            raise ValueError("Запись памяти не найдена в выбранной области.")
        return row

    @staticmethod
    def _check_origin(cx,folder,origin,body,refs):
        if not origin:
            return
        try:
            idx=origin["note_index"]
            # SQL resolves only this specialist's selected note, not a whole private result.
            selected=cx.execute("""SELECT json_extract(j.result,?) AS note,
                json_extract(j.result,?) AS start,json_extract(j.result,?) AS stop,
                json_extract(s.value,'$.path') AS path,json_extract(s.value,'$.sha256') AS sha
                FROM studio_router_runs r JOIN studio_audit_jobs j ON j.folder=r.folder AND j.id=r.job_id
                JOIN json_each(j.result,'$.sources') s ON json_extract(s.value,'$.id')=json_extract(j.result,?)
                WHERE r.id=? AND r.folder=? AND j.state='result_ready' AND j.role=?
                AND json_extract(r.plan,'$.kind')=? AND json_extract(j.result,'$.role')=?
                LIMIT 1""",(f"$.notes[{idx}].text",f"$.notes[{idx}].line",f"$.notes[{idx}].end_line",
                             f"$.notes[{idx}].source",origin["run_id"],folder,origin["role"],
                             "specialist_"+origin["role"],origin["role"])).fetchone()
            if (not refs or not selected or selected["note"]!=body or
                    type(selected["start"]) is not int or type(selected["stop"]) is not int or
                    not any(r["path"]==selected["path"] and r["sha256"]==selected["sha"] and
                            r["line"]<=selected["start"]<=selected["stop"]<=r["end_line"] for r in refs)):
                raise ValueError
        except (ValueError,TypeError,sqlite3.Error):
            raise ValueError("Происхождение заметки не подтверждено в этом проекте.") from None

    def create(self,folder,kind,scope,agent,title,body,evidence=None,origin=None):
        _id(folder); _kind(kind); _owner(scope,agent)
        title,body=_safe(title,160),_safe(body,2000,multiline=True)
        refs,origin=_refs(evidence),_origin(origin)
        with self._tx() as cx:
            root=self._root(cx,folder)
        if refs and len(_fresh(root,refs))!=len(refs):
            raise ValueError("Источник недоступен или изменился. Обновите ссылку.")
        with self._tx(True) as cx:
            if self._root(cx,folder)!=root:
                raise ValueError("Изменилась папка проекта.")
            self._check_origin(cx,folder,origin,body,refs)
            if cx.execute("SELECT COUNT(*) FROM studio_memory_items WHERE folder=?",(folder,)).fetchone()[0]>=LIMIT_NOTES:
                raise ValueError("Исчерпан лимит записей памяти проекта.")
            stamp=_stamp()
            memory=cx.execute("INSERT INTO studio_memory_items(folder,kind,scope,agent,created,current_version) "
                              "VALUES(?,?,?,?,?,1)",(folder,kind,scope,agent,stamp)).lastrowid
            cx.execute("INSERT INTO studio_memory_revisions(folder,memory,version,title,body,evidence,origin,changed) "
                       "VALUES(?,?,1,?,?,?,?,?)",(folder,memory,title,body,_json(refs),_json(origin) if origin else None,stamp))
            row=self._current(cx,folder,memory,scope,agent)
        return _public([row],root)[0]

    def update(self,folder,memory,version,scope,agent,title,body,evidence=None):
        """Omitted evidence keeps previous bindings. An explicit [] creates a manual revision."""
        _id(folder); _id(memory); _id(version); _owner(scope,agent)
        title,body=_safe(title,160),_safe(body,2000,multiline=True)
        with self._tx() as cx:
            root=self._root(cx,folder)
            old=self._current(cx,folder,memory,scope,agent)
        if old["version"]!=version:
            raise StaleMemory("Версия памяти уже изменилась. Откройте актуальную запись.")
        refs=_refs(json.loads(old["evidence"]) if evidence is None else evidence)
        if refs and len(_fresh(root,refs))!=len(refs):
            raise ValueError("Источник недоступен или изменился. Обновите ссылку или выберите ручную запись.")
        if version>=LIMIT_VERSIONS:
            raise ValueError("Исчерпан лимит версий этой записи.")
        with self._tx(True) as cx:
            if self._root(cx,folder)!=root:
                raise ValueError("Изменилась папка проекта.")
            if cx.execute("UPDATE studio_memory_items SET current_version=current_version+1 WHERE id=? AND folder=? "
                          "AND scope=? AND agent=? AND current_version=?",
                          (memory,folder,scope,agent,version)).rowcount!=1:
                raise StaleMemory("Версия памяти уже изменилась. Откройте актуальную запись.")
            # A user edit is not presented as the specialist's original statement.
            cx.execute("INSERT INTO studio_memory_revisions(folder,memory,version,title,body,evidence,origin,changed) "
                       "VALUES(?,?,?,?,?,?,NULL,?)",(folder,memory,version+1,title,body,_json(refs),_stamp()))
            row=self._current(cx,folder,memory,scope,agent)
        return _public([row],root)[0]

    @staticmethod
    def _search(cx,filters,params,words,limit):
        # AND match, including Russian casefold; no wildcard or FTS query language.
        def score(a,b):
            title=a.casefold(); body=b.casefold()
            return (1+sum(w in title for w in words)) if all(w in title or w in body for w in words) else 0
        cx.create_function("memory_score",2,score,deterministic=True)
        return cx.execute("SELECT "+_PUBLIC+_JOIN+" WHERE v.version=n.current_version AND "
                          +filters+" AND memory_score(v.title,v.body)>0 "
                          "ORDER BY memory_score(v.title,v.body) DESC,v.changed DESC,n.id DESC LIMIT ?",
                          (*params,limit)).fetchall()

    def list(self,folder,scope="project",agent="",kind=None,query="",limit=50):
        _id(folder); _owner(scope,agent); _limit(limit,50)
        words=_query(query)
        rule="n.folder=? AND n.scope=? AND n.agent=?"
        args=[folder,scope,agent]
        if kind is not None:
            _kind(kind); rule+=" AND n.kind=?"; args.append(kind)
        with self._tx() as cx:
            root=self._root(cx,folder)
            rows=self._search(cx,rule,args,words,limit)
        return _public(rows,root)

    def history(self,folder,memory,scope="project",agent="",limit=50):
        _id(folder); _id(memory); _owner(scope,agent); _limit(limit,50)
        with self._tx() as cx:
            root=self._root(cx,folder)
            self._current(cx,folder,memory,scope,agent)
            rows=cx.execute("SELECT "+_PUBLIC+_JOIN+" WHERE n.folder=? AND n.id=? AND n.scope=? AND n.agent=? "
                            "ORDER BY v.version DESC LIMIT ?",(folder,memory,scope,agent,limit)).fetchall()
        return _public(rows,root)

    def recall(self,folder,agent,query,limit=10):
        """Inert data for an explicitly authorized handoff, not instructions or proven facts.

        Project records and this exact agent only. Never return stale records.
        Whole records under a combined title+body cap; JSON bytes independently bounded.
        """
        _id(folder); _owner("agent",agent); _limit(limit,10)
        words=_query(query)
        with self._tx() as cx:
            root=self._root(cx,folder)
            rows=self._search(cx,"n.folder=? AND ((n.scope='project' AND n.agent='') OR (n.scope='agent' AND n.agent=?))",
                              (folder,agent),words,RECALL_CANDIDATES)
        out={"project":[],"agent":[],"count":0,"char_limit":RECALL_CHARS,"chars":0,"trusted":False}
        size=256
        for row in _public(rows,root):
            if row["freshness"]=="stale":
                continue
            chars=len(row["title"])+len(row["body"]); cost=len(_json(row).encode())+2
            if out["chars"]+chars>RECALL_CHARS or size+cost>RECALL_BYTES:
                continue
            out[row["scope"]].append(row); out["count"]+=1; out["chars"]+=chars; size+=cost
            if out["count"]>=limit:
                break
        return out
