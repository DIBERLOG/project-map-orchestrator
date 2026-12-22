"""Durable local Goal Engine. No executors, network, model calls, writes to projects, or implicit startup.

claim() reserves before dispatch; only its winner may submit a new stable request.
Existing reserved/linked steps must reconcile by request ID, never resubmit or
restart. Time is wall time from initial start (including pauses and downtime).
Counters are plan-wide and immutable allowances cannot be reset. A failed
lookup after an ambiguous dispatch must halt; a new plan is a new human decision.
"""
from contextlib import contextmanager, closing
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import sqlite3
import time
import uuid

from .context_mode import sensitive_text


MODES=("manual","assisted","goal","persistent","audit","economy","local_only")
DETERMINISTIC=("context","architecture","recommendations")
SPECIALISTS=tuple("specialist_"+s for s in ("reader","dependency","summary","classifier","diff","test","memory"))
KINDS=(*DETERMINISTIC,*SPECIALISTS,"recommendation_ai")
AUDIT_KINDS=(*DETERMINISTIC,"recommendation_ai",*("specialist_"+s for s in ("reader","dependency","summary","diff","test")))
TERMINAL={"completed","cancelled","halted"}
FINAL_STEPS={"completed","failed","stale","ambiguous"}
HALT_REASONS={"stale_evidence","route_unavailable","runtime_error","ambiguous","manual_review","failed","unknown_usage"}
MAX_RUNS=200
CAP={"max_steps":(1,24),"max_attempts":(1,24),"max_seconds":(1,86400),"max_tokens":(0,250000)}
_SLUG=re.compile(r"[a-z][a-z0-9_-]{0,39}")
_TAG=re.compile(r"qwen[a-z0-9._-]*:[a-z0-9][a-z0-9._-]*")
_RUN="id,folder,goal,goal_version,mode,auto,budget,state,version,stop_reason,review_key,created,updated,started,deadline"
_STEP="key,kind,query,model,depends,state,request_id,route_id,reserved_tokens,charged_tokens,measured_tokens"


class StaleGoalRun(ValueError):
    pass


def _id(x):
    if type(x) is not int or not 1<=x<2**63:
        raise ValueError("Некорректный идентификатор или версия.")
    return x


def _stamp(t):
    return datetime.fromtimestamp(t,timezone.utc).isoformat(timespec="milliseconds") if t is not None else None


def _limit(x,limit):
    if type(x) is not int or not 1<=x<=limit:
        raise ValueError("Некорректный лимит.")


def reserve_tokens(kind):
    if kind in DETERMINISTIC: return 0
    if kind in SPECIALISTS: return 4646
    if kind=="recommendation_ai": return 4246
    raise ValueError("Этот шаг не поддерживается.")


def _plan(mode,auto,steps,budget):
    if type(mode) is not str or mode not in MODES or type(auto) is not bool or (auto and mode in ("manual","assisted")):
        raise ValueError("Для выбранного режима нужен явный ручной запуск.")
    if type(budget) is not dict or set(budget)!=set(CAP):
        raise ValueError("Укажите общий бюджет шагов, попыток, времени и токенов.")
    for k,(lo,hi) in CAP.items():
        if type(budget[k]) is not int or not lo<=budget[k]<=hi:
            raise ValueError("Недопустимый общий бюджет плана.")
    if type(steps) is not list or not 1<=len(steps)<=24:
        raise ValueError("План должен содержать от 1 до 24 шагов.")
    out=[]; keys=set(); graph={}
    for step in steps:
        if type(step) is not dict or set(step) not in ({"key","kind","query","depends"},
                                                       {"key","kind","query","model","depends"}):
            raise ValueError("Неизвестные поля шага; команды и внешние провайдеры запрещены.")
        k,kind,q,ds,model=(step["key"],step["kind"],step["query"],step["depends"],step.get("model",""))
        if (type(k) is not str or not _SLUG.fullmatch(k) or k in keys or type(kind) is not str or kind not in KINDS
                or (mode=="economy" and kind not in DETERMINISTIC) or (mode=="audit" and kind not in AUDIT_KINDS)):
            raise ValueError("Некорректный или недопустимый в этом режиме шаг.")
        if (type(q) is not str or len(q)>300 or sensitive_text(q) or any(ord(c)<32 for c in q)
                or (kind not in ("architecture","recommendations") and len(q.strip())<2)):
            raise ValueError("Тема шага должна быть безопасной и краткой.")
        if (type(model) is not str or len(model)>120 or (model and (kind in DETERMINISTIC or
                not _TAG.fullmatch(model) or "cloud" in model or sensitive_text(model)))):
            raise ValueError("Недопустимая локальная модель.")
        if (type(ds) is not list or len(ds)>23 or any(type(d) is not str or not _SLUG.fullmatch(d) for d in ds)
                or k in ds or len(set(ds))!=len(ds)):
            raise ValueError("Некорректные зависимости шага.")
        keys.add(k); graph[k]=set(ds)
        out.append({"key":k,"kind":kind,"query":q.strip(),"model":model,"depends":list(ds)})
    if any(not deps<=keys for deps in graph.values()):
        raise ValueError("Шаг ссылается на отсутствующую зависимость.")
    done=set()
    while len(done)<len(keys):
        ready={k for k in keys-done if graph[k]<=done}
        if not ready:
            raise ValueError("Циклический план запрещён.")
        done.update(ready)
    return out


class GoalEngine:
    def __init__(self,workspace):
        self.path=Path(getattr(workspace,"path",workspace))
        if (not self.path.is_absolute() or str(self.path).startswith(("\\\\","//")) or self.path.is_symlink()
                or not self.path.is_file()):
            raise ValueError("Нужна существующая рабочая база Studio.")
        self._uri=self.path.as_uri()
        wal,shm=(self.path.with_name(self.path.name+s).is_file() for s in ("-wal","-shm"))
        if wal!=shm: raise ValueError("Рабочая база занята.")
        try:
            with closing(sqlite3.connect(self._uri+"?mode=ro"+("" if wal else "&immutable=1"),uri=True)) as cx:
                if not self._studio(cx): raise ValueError("База Studio не распознана.")
            with self._tx(True) as cx:
                if not self._studio(cx): raise ValueError("База Studio не распознана.")
                cx.execute("""CREATE TABLE IF NOT EXISTS studio_goal_plans(
                    id INTEGER PRIMARY KEY,folder INTEGER NOT NULL REFERENCES folders(id),goal INTEGER NOT NULL REFERENCES goals(id),
                    goal_version INTEGER NOT NULL,mode TEXT NOT NULL,auto INTEGER NOT NULL,budget TEXT NOT NULL,
                    state TEXT NOT NULL,version INTEGER NOT NULL,stop_reason TEXT NOT NULL DEFAULT '',review_key TEXT,
                    created REAL NOT NULL,updated REAL NOT NULL,started REAL,deadline REAL)""")
                cx.execute("""CREATE TABLE IF NOT EXISTS studio_goal_steps(
                    run INTEGER NOT NULL REFERENCES studio_goal_plans(id),ordinal INTEGER NOT NULL,key TEXT NOT NULL,
                    kind TEXT NOT NULL,query TEXT NOT NULL,model TEXT NOT NULL,depends TEXT NOT NULL,
                    state TEXT NOT NULL DEFAULT 'pending',request_id TEXT UNIQUE,route_id INTEGER UNIQUE,
                    reserved_tokens INTEGER NOT NULL DEFAULT 0,charged_tokens INTEGER,measured_tokens INTEGER,
                    review_ok INTEGER NOT NULL DEFAULT 0,outcome TEXT,PRIMARY KEY(run,key),UNIQUE(run,ordinal))""")
                cx.execute("""CREATE TABLE IF NOT EXISTS studio_goal_events(
                    seq INTEGER PRIMARY KEY,run INTEGER NOT NULL REFERENCES studio_goal_plans(id),
                    event TEXT NOT NULL,step TEXT,state TEXT NOT NULL,created REAL NOT NULL)""")
                cx.execute("CREATE INDEX IF NOT EXISTS studio_goal_events_run ON studio_goal_events(run,seq)")
                cx.execute("CREATE INDEX IF NOT EXISTS studio_goal_plans_folder ON studio_goal_plans(folder,id)")
                for table,cols in (("plans","folder,goal,goal_version,mode,auto,budget,created"),
                                   ("steps","run,ordinal,key,kind,query,model,depends")):
                    cx.execute(f"""CREATE TRIGGER IF NOT EXISTS studio_goal_immutable_{table} BEFORE UPDATE OF {cols}
                               ON studio_goal_{table} BEGIN SELECT RAISE(ABORT,'Immutable goal plan'); END""")
        except (OSError,sqlite3.Error):
            raise ValueError("Не удалось открыть хранилище планов Studio.") from None
        # Starting a second launcher must NOT touch progress in the live owner.
        # Only the bound server explicitly calls recover().

    @staticmethod
    def _studio(cx):
        return all(fields<={r[1] for r in cx.execute("PRAGMA table_info("+name+")")}
                   for name,fields in (("folders",{"id","name","root"}),("goals",{"id","folder","state","version"})))

    @contextmanager
    def _tx(self,write=False):
        with closing(sqlite3.connect(self._uri+("?mode=rw" if write else "?mode=ro"),uri=True,timeout=5)) as cx:
            cx.row_factory=sqlite3.Row; cx.execute("PRAGMA foreign_keys=ON");cx.execute("PRAGMA trusted_schema=OFF")
            if not write: cx.execute("PRAGMA query_only=ON")
            with cx:
                cx.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                yield cx

    @staticmethod
    def _row(cx,folder,run,version=None):
        row=cx.execute("SELECT "+_RUN+" FROM studio_goal_plans WHERE folder=? AND id=?",
                       (_id(folder),_id(run))).fetchone()
        if row is None: raise ValueError("План не найден в выбранном проекте.")
        if version is not None and row["version"]!=_id(version):
            raise StaleGoalRun("Версия плана изменилась. Откройте актуальное состояние.")
        return row

    @staticmethod
    def _steps(cx,run):
        rows=cx.execute("SELECT "+_STEP+" FROM studio_goal_steps WHERE run=? ORDER BY ordinal",(run,)).fetchall()
        return [dict(s)|{"depends":json.loads(s["depends"])} for s in rows]

    @staticmethod
    def _usage(steps,row,now):
        outstanding=[s for s in steps if s["state"] in ("reserved","linked")]
        attempts=sum(s["request_id"] is not None for s in steps)
        return {"steps":attempts,"attempts":attempts,"tokens":sum(s["charged_tokens"] or 0 for s in steps),
                "reserved_tokens":sum(s["reserved_tokens"] for s in outstanding),
                "known_tokens":sum(s["measured_tokens"] or 0 for s in steps),
                "unknown_attempts":sum(s["charged_tokens"] is not None and s["measured_tokens"] is None for s in steps),
                "elapsed_seconds":int(max(0,(row["updated"] if row["state"] in TERMINAL else now)-row["started"]))
                                    if row["started"] is not None else 0}

    def _snapshot(self,cx,row):
        r=dict(row);steps=self._steps(cx,r["id"])
        usage=self._usage(steps,row,time.time())
        r["auto"]=bool(r["auto"]);r["budget"]=json.loads(r["budget"])
        for k in ("created","updated","started","deadline"): r[k]=_stamp(r[k])
        events=cx.execute("""SELECT seq,event,step,state,created FROM (SELECT seq,event,step,state,created
            FROM studio_goal_events WHERE run=? ORDER BY seq DESC LIMIT 100) ORDER BY seq""",(r["id"],))
        return r|{"steps":steps,"usage":usage,
                  "checkpoints":[dict(e)|{"created":_stamp(e["created"])} for e in events]}

    @staticmethod
    def _event(cx,run,state,event,step=None):
        cx.execute("INSERT INTO studio_goal_events(run,event,step,state,created) VALUES(?,?,?,?,?)",
                   (run,event,step,state,time.time()))

    def _change(self,cx,row,state,reason,event,step=None):
        cx.execute("UPDATE studio_goal_plans SET state=?,stop_reason=?,version=version+1,updated=? WHERE id=?",
                   (state,reason,time.time(),row["id"]))
        self._event(cx,row["id"],state,event,step)

    def _due(self,cx,row):
        if row["state"] in TERMINAL: return ""
        g=cx.execute("SELECT version,state FROM goals WHERE folder=? AND id=?",(row["folder"],row["goal"])).fetchone()
        if g is None or g["version"]!=row["goal_version"]: return "goal_changed"
        if g["state"]!="active": return "goal_inactive"
        now=time.time()
        if row["started"] is not None and now<row["started"]-1: return "clock_changed"
        if row["deadline"] is not None and now>=row["deadline"]: return "deadline"
        if row["version"]>=500: return "checkpoint_limit"
        return ""

    def create(self,folder,goal,goal_version,mode,steps,budget,auto=False):
        _id(folder);_id(goal);_id(goal_version)
        steps=_plan(mode,auto,steps,budget)
        encoded=json.dumps(budget,sort_keys=True,separators=(",",":"))
        with self._tx(True) as cx:
            g=cx.execute("SELECT state,version FROM goals WHERE folder=? AND id=?",(folder,goal)).fetchone()
            if g is None or g["version"]!=goal_version or g["state"]=="done":
                raise ValueError("Нужна текущая активная или приостановленная цель этого проекта.")
            if cx.execute("SELECT COUNT(*) FROM studio_goal_plans WHERE folder=?",(folder,)).fetchone()[0]>=MAX_RUNS:
                raise ValueError("Достигнут лимит планов проекта.")
            now=time.time()
            run=cx.execute("""INSERT INTO studio_goal_plans(folder,goal,goal_version,mode,auto,budget,state,version,
                          created,updated) VALUES(?,?,?,?,?,?,'ready',1,?,?)""",
                          (folder,goal,goal_version,mode,int(auto),encoded,now,now)).lastrowid
            cx.executemany("INSERT INTO studio_goal_steps(run,ordinal,key,kind,query,model,depends) VALUES(?,?,?,?,?,?,?)",
                           [(run,i,s["key"],s["kind"],s["query"],s["model"],json.dumps(s["depends"])) for i,s in enumerate(steps)])
            self._event(cx,run,"ready","created")
            return self._snapshot(cx,self._row(cx,folder,run))

    def get(self,folder,run):
        with self._tx() as cx: return self._snapshot(cx,self._row(cx,folder,run))

    def list(self,folder,limit=50):
        _id(folder);_limit(limit,50)
        with self._tx() as cx:
            if not cx.execute("SELECT 1 FROM folders WHERE id=?",(folder,)).fetchone():
                raise ValueError("Проект не найден.")
            return [self._snapshot(cx,r) for r in cx.execute("SELECT "+_RUN+
                    " FROM studio_goal_plans WHERE folder=? ORDER BY id DESC LIMIT ?",(folder,limit)).fetchall()]

    def active(self,limit=50,after=0):
        _limit(limit,50)
        if type(after) is not int or not 0<=after<2**63: raise ValueError("Некорректный курсор.")
        with self._tx() as cx:
            rows=cx.execute("""SELECT p.id,p.folder,p.version,p.mode,p.auto,p.state FROM studio_goal_plans p
                WHERE p.id>? AND ((p.state='active' AND p.auto=1) OR EXISTS(SELECT 1 FROM studio_goal_steps s
                WHERE s.run=p.id AND s.state IN ('reserved','linked'))) ORDER BY p.id LIMIT ?""",(after,limit))
            return [dict(r)|{"auto":bool(r["auto"])} for r in rows]

    def recover(self):
        """Pause all active plans, retaining all prior approvals/steps as inert history.

        Execute only after the actual runtime owns its service; no requests are retried.
        """
        with self._tx(True) as cx:
            active=cx.execute("SELECT "+_RUN+" FROM studio_goal_plans WHERE state='active'").fetchall()
            for row in active: self._change(cx,row,"paused","restart_paused","restart_paused")
            return len(active)

    def check(self,folder,run):
        with self._tx(True) as cx:
            row=self._row(cx,folder,run)
            reason=self._due(cx,row) if row["state"] in ("paused","active") else ""
            if reason:self._change(cx,row,"halted",reason,reason)
            return self._snapshot(cx,self._row(cx,folder,run))

    def halt(self,folder,run,version,reason):
        _id(version)
        if type(reason) is not str or reason not in HALT_REASONS:
            raise ValueError("Неизвестная причина остановки.")
        with self._tx(True) as cx:
            row=self._row(cx,folder,run,version)
            if row["state"] not in TERMINAL:self._change(cx,row,"halted",reason,reason)
            return self._snapshot(cx,self._row(cx,folder,run))

    def control(self,folder,run,version,action):
        _id(version)
        if type(action) is not str or action not in ("start","pause","resume","cancel"):
            raise ValueError("Неизвестное действие с планом.")
        with self._tx(True) as cx:
            row=self._row(cx,folder,run,version); state=row["state"]
            if state in TERMINAL:
                raise ValueError("Завершённый или остановленный план нельзя перезапустить.")
            if action=="cancel":
                self._change(cx,row,"cancelled","user_cancel","cancelled")
            elif action=="pause" and state=="active":
                self._change(cx,row,"paused","user_pause","paused")
            elif (action,state) in (("start","ready"),("resume","paused")):
                reason=self._due(cx,row)
                if reason:
                    self._change(cx,row,"halted",reason,reason)
                else:
                    if state=="ready":
                        now=time.time(); deadline=now+json.loads(row["budget"])["max_seconds"]
                        cx.execute("UPDATE studio_goal_plans SET started=?,deadline=? WHERE id=?",(now,deadline,run))
                    if row["review_key"] and row["stop_reason"]=="milestone_review":
                        cx.execute("UPDATE studio_goal_steps SET review_ok=1 WHERE run=? AND key=?",(run,row["review_key"]))
                        cx.execute("UPDATE studio_goal_plans SET review_key=NULL WHERE id=?",(run,))
                    self._change(cx,row,"active","","started" if state=="ready" else "resumed")
            else:
                raise ValueError("Действие недоступно в текущем состоянии плана.")
            return self._snapshot(cx,self._row(cx,folder,run))

    def claim(self,folder,run,version,manual=False):
        _id(version)
        if type(manual) is not bool: raise ValueError("Некорректный режим запуска.")
        with self._tx(True) as cx:
            row=self._row(cx,folder,run,version)
            if row["state"]!="active":return None
            reason=self._due(cx,row)
            if reason:
                self._change(cx,row,"halted",reason,reason);return None
            if not manual and (not row["auto"] or row["mode"] in ("manual","assisted")):return None
            steps=self._steps(cx,run)
            if any(s["state"] in ("reserved","linked") for s in steps):return None
            done={s["key"] for s in steps if s["state"]=="completed"}
            if len(done)==len(steps):
                self._change(cx,row,"completed","all_steps_completed","completed");return None
            s=next((x for x in steps if x["state"]=="pending" and set(x["depends"])<=done),None)
            if not s:
                self._change(cx,row,"halted","no_ready_step","no_ready_step");return None
            budget=json.loads(row["budget"]); cost=reserve_tokens(s["kind"]); used=self._usage(steps,row,time.time())
            reason=("max_steps" if used["steps"]>=budget["max_steps"] else
                    "max_attempts" if used["attempts"]>=budget["max_attempts"] else
                    "max_tokens" if used["tokens"]+used["reserved_tokens"]+cost>budget["max_tokens"] else "")
            if reason:
                self._change(cx,row,"halted",reason,reason,s["key"]);return None
            # Goal mode asks for review at a fan-in. Persistent runs continue
            # across a proven join; both pause on service restart.
            if row["mode"]=="goal" and not manual and len(s["depends"])>1:
                ok=cx.execute("SELECT review_ok FROM studio_goal_steps WHERE run=? AND key=?",(run,s["key"])).fetchone()[0]
                if not ok:
                    cx.execute("UPDATE studio_goal_plans SET review_key=? WHERE id=?",(s["key"],run))
                    self._change(cx,row,"paused","milestone_review","milestone_review",s["key"]);return None
            req="goal-"+uuid.uuid4().hex+"-"+s["key"]
            changed=cx.execute("UPDATE studio_goal_steps SET state='reserved',request_id=?,reserved_tokens=? "
                               "WHERE run=? AND key=? AND state='pending' AND request_id IS NULL",(req,cost,run,s["key"]))
            if changed.rowcount!=1:return None
            self._change(cx,row,"active","","reserved",s["key"])
            return s|{"state":"reserved","request_id":req,"reserved_tokens":cost}

    @staticmethod
    def _step(cx,run,key,request):
        if (type(key) is not str or not _SLUG.fullmatch(key) or type(request) is not str or
                not re.fullmatch(r"goal-[a-f0-9]{32}-[a-z][a-z0-9_-]{0,39}",request)):
            raise ValueError("Недействительная резервация шага.")
        step=cx.execute("SELECT * FROM studio_goal_steps WHERE run=? AND key=? AND request_id=?",(run,key,request)).fetchone()
        if step is None:raise ValueError("Недействительная резервация шага.")
        return step

    def link(self,folder,run,key,request_id,route_id):
        _id(route_id)
        with self._tx(True) as cx:
            row=self._row(cx,folder,run); s=self._step(cx,run,key,request_id)
            if s["route_id"]==route_id:return self._snapshot(cx,row)
            if s["state"]!="reserved" or s["route_id"] is not None:
                raise ValueError("Шаг нельзя привязать к другому запуску.")
            if cx.execute("SELECT 1 FROM sqlite_schema WHERE name='studio_router_runs' AND type='table'").fetchone():
                if not cx.execute("SELECT 1 FROM studio_router_runs WHERE id=? AND folder=? AND request_id=?",
                                  (route_id,folder,request_id)).fetchone():
                    raise ValueError("Маршрут не соответствует проекту и запросу шага.")
            if cx.execute("SELECT 1 FROM studio_goal_steps WHERE route_id=?",(route_id,)).fetchone():
                raise ValueError("Маршрут уже привязан.")
            cx.execute("UPDATE studio_goal_steps SET state='linked',route_id=? WHERE run=? AND key=?",(route_id,run,key))
            self._change(cx,row,row["state"],row["stop_reason"],"linked",key)
            return self._snapshot(cx,self._row(cx,folder,run))

    def finish(self,folder,run,key,request_id,outcome,tokens=None):
        if type(outcome) is not str or outcome not in FINAL_STEPS:
            raise ValueError("Некорректный итог шага.")
        if tokens is not None and (type(tokens) is not int or not 0<=tokens<=2**53-1):
            raise ValueError("Некорректное измерение использования.")
        with self._tx(True) as cx:
            row=self._row(cx,folder,run);s=self._step(cx,run,key,request_id)
            cap=s["reserved_tokens"];actual=0 if tokens is None and cap==0 else tokens
            if s["state"] in FINAL_STEPS:
                if s["outcome"]!=outcome or s["measured_tokens"]!=actual:
                    raise ValueError("Зафиксированный итог шага нельзя заменить.")
                return self._snapshot(cx,row)
            if s["state"] not in ("reserved","linked") or (outcome=="completed" and not s["route_id"]):
                raise ValueError("Нет подтверждённого маршрута для завершения шага.")
            cost=cap if actual is None else actual
            reason=self._due(cx,row)
            result=outcome
            if reason:
                if outcome=="completed":result="stale" if reason.startswith("goal_") else "ambiguous"
            elif cost>cap:
                reason="token_overrun";result="ambiguous"
            elif actual is None:
                reason="unknown_usage";result="ambiguous" if outcome=="completed" else outcome
            elif outcome!="completed":
                reason={"stale":"stale_evidence","failed":"failed","ambiguous":"ambiguous"}[outcome]
            cx.execute("UPDATE studio_goal_steps SET state=?,outcome=?,charged_tokens=?,measured_tokens=? "
                       "WHERE run=? AND key=?",(result,outcome,cost,actual,run,key))
            outstanding=cx.execute("SELECT COUNT(*) FROM studio_goal_steps WHERE run=? AND state!='completed'",(run,)).fetchone()[0]
            if row["state"] in TERMINAL:
                state,why=row["state"],row["stop_reason"]
            elif reason:
                state,why="halted",reason
            elif outstanding==0:
                state,why="completed","all_steps_completed"
            elif row["state"]=="paused":
                state,why="paused",row["stop_reason"]
            elif row["mode"]=="assisted":
                state,why="paused","awaiting_approval"
            else:
                state,why="active",""
            self._change(cx,row,state,why,result,key)
            return self._snapshot(cx,self._row(cx,folder,run))
