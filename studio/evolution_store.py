"""Human-governed, folder-scoped Studio evolution ledger. No model calls, code or training.

Feedback attests what a human thought of one exact fresh report; it is not proof.
HTTP checks freshness at submission. Here the local linked immutable job identity
and exact result fingerprint are checked again. No query/source/note is stored.
The benchmark worker is the existing local AuditQueue, not a second GPU worker.
"""
from contextlib import closing,contextmanager
from datetime import datetime,timezone
import hashlib
import json
from pathlib import Path
import re
import sqlite3

ROLES=("reader","dependency","summary","classifier","diff","test","memory")
RATINGS=("useful","incorrect","needs_review")
SUPPORTED=("reader","dependency","summary")
LIMITS={"baseline":{"max_sources":3,"max_chars":3000},"compact":{"max_sources":2,"max_chars":2000}}
HEX=re.compile(r"[a-f0-9]{64}\Z")
TAG=re.compile(r"qwen[a-z0-9._-]*:[a-z0-9][a-z0-9._-]{0,80}\Z")
REASONS={"eligible","invalid_evidence","incomplete_metering","quality_floor","quality_regression",
         "no_live_measurement","cost_regression","no_strict_gain"}
SUMMARY={"version","report_hash","role","model","model_digest","policy_digest","baseline_variant","candidate_variant","cases",
         "baseline_correct","candidate_correct","baseline_tokens","candidate_tokens","gate","reason"}


def _bad(message):raise ValueError(message)


def digest(obj):
    raw=json.dumps(obj,sort_keys=True,ensure_ascii=False,allow_nan=False,separators=(",",":")).encode()
    return hashlib.sha256(raw).hexdigest()


def _now():return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _int(x,zero=False):
    if type(x) is not int or not (0 if zero else 1)<=x<2**63:_bad("Invalid ID or revision.")
    return x


def _role(x):
    if type(x) is not str or x not in ROLES:_bad("Unknown local specialist role.")
    return x


def _model(x):
    if type(x) is not str or len(x)>100 or not TAG.fullmatch(x) or "cloud" in x:_bad("An exact local Qwen tag is required.")
    return x


def _hex(x):
    if type(x) is not str or not HEX.fullmatch(x):_bad("Invalid evidence digest.")
    return x


def _eval():
    from . import evolution_benchmark
    return evolution_benchmark


def _summary(raw,role,model):
    if type(raw) is not str or not 1<=len(raw)<=262144:_bad("Missing complete local benchmark receipt.")
    report=json.loads(raw);e=_eval()
    if type(report) is not dict or e.verify_report(report) is not True:_bad("Invalid benchmark receipt.")
    s=e.store_summary(report)
    if (type(s) is not dict or set(s)!=SUMMARY or s["version"]!=e.EVAL_VERSION or s["role"]!=role
            or s["model"]!=model or s["baseline_variant"]!="baseline" or s["candidate_variant"]!="compact"
            or type(s["cases"]) is not int or s["cases"]!=2 or type(s["gate"]) is not bool
            or type(s["reason"]) is not str or s["reason"] not in REASONS or (s["reason"]=="eligible")!=s["gate"]):
        _bad("Benchmark role, version, or baseline/candidate pair does not match.")
    _hex(s["report_hash"]);_hex(s["model_digest"]);_hex(s["policy_digest"])
    a,b,x,y=(s[k] for k in ("baseline_correct","candidate_correct","baseline_tokens","candidate_tokens"))
    if any(type(n) is not int or not 0<=n<=s["cases"] for n in (a,b)) or any(
            n is not None and (type(n) is not int or not 0<=n<=10_000_000) for n in (x,y)):
        _bad("Invalid benchmark measurements.")
    if s["gate"] and (x is None or y is None or b!=s["cases"] or b<a or y>x or not (b>a or y<x)):
        _bad("Activation requires measured strict improvement without regression.")
    return s


def _feedback_ids(ids):
    if type(ids) is not list or not 1<=len(ids)<=12:_bad("Select 1–12 distinct feedback records.")
    vals=sorted(_int(i) for i in ids)
    if len(set(vals))!=len(vals):_bad("Duplicate feedback record.")
    return vals


def _packed(x):return json.dumps(x,ensure_ascii=False,allow_nan=False,sort_keys=True,separators=(",",":"))


class EvolutionStore:
    def __init__(self,workspace):
        self.db=Path(getattr(workspace,"path",workspace))
        if not self.db.is_file():_bad("An initialized Studio workspace is required.")
        with self._tx() as cx:
            cx.execute("SELECT id,root FROM folders LIMIT 0")
            cx.executescript("""
            CREATE TABLE IF NOT EXISTS studio_evo_feedback(
              id INTEGER PRIMARY KEY,folder INTEGER NOT NULL REFERENCES folders,role TEXT NOT NULL,run_id INTEGER NOT NULL,
              job_id INTEGER NOT NULL,rating TEXT NOT NULL,report_hash TEXT NOT NULL,model TEXT NOT NULL,
              profile_revision INTEGER NOT NULL,profile_variant TEXT NOT NULL,created TEXT NOT NULL,UNIQUE(folder,run_id));
            CREATE TABLE IF NOT EXISTS studio_evo_candidates(
              id INTEGER PRIMARY KEY,folder INTEGER NOT NULL REFERENCES folders,role TEXT NOT NULL,variant TEXT NOT NULL,
              base_revision INTEGER NOT NULL,feedback_ids TEXT NOT NULL,state TEXT NOT NULL,version INTEGER NOT NULL,
              model TEXT NOT NULL DEFAULT '',job_id INTEGER UNIQUE,benchmark TEXT,created TEXT NOT NULL,updated TEXT NOT NULL,
              UNIQUE(folder,role,base_revision,feedback_ids));
            CREATE TABLE IF NOT EXISTS studio_evo_revisions(
              folder INTEGER NOT NULL REFERENCES folders,role TEXT NOT NULL,revision INTEGER NOT NULL,variant TEXT NOT NULL,
              candidate_id INTEGER REFERENCES studio_evo_candidates,model TEXT NOT NULL,model_digest TEXT NOT NULL,
              policy_digest TEXT NOT NULL,benchmark_hash TEXT NOT NULL,evaluator_version TEXT NOT NULL,action TEXT NOT NULL,previous_revision INTEGER NOT NULL,
              created TEXT NOT NULL,PRIMARY KEY(folder,role,revision));
            CREATE TABLE IF NOT EXISTS studio_evo_skills(
              id INTEGER PRIMARY KEY,folder INTEGER NOT NULL REFERENCES folders,role TEXT NOT NULL,skill_revision INTEGER NOT NULL,
              previous_id INTEGER REFERENCES studio_evo_skills,feedback_ids TEXT NOT NULL,title TEXT NOT NULL,proposal TEXT NOT NULL,
              state TEXT NOT NULL,version INTEGER NOT NULL,created TEXT NOT NULL,updated TEXT NOT NULL,
              UNIQUE(folder,role,skill_revision),UNIQUE(folder,role,feedback_ids));
            CREATE TRIGGER IF NOT EXISTS studio_evo_feed_noedit BEFORE UPDATE ON studio_evo_feedback
              BEGIN SELECT RAISE(ABORT,'immutable human feedback'); END;
            CREATE TRIGGER IF NOT EXISTS studio_evo_feed_nodelete BEFORE DELETE ON studio_evo_feedback
              BEGIN SELECT RAISE(ABORT,'immutable human feedback'); END;
            CREATE TRIGGER IF NOT EXISTS studio_evo_rev_noedit BEFORE UPDATE ON studio_evo_revisions
              BEGIN SELECT RAISE(ABORT,'immutable accepted revision'); END;
            CREATE TRIGGER IF NOT EXISTS studio_evo_rev_nodelete BEFORE DELETE ON studio_evo_revisions
              BEGIN SELECT RAISE(ABORT,'immutable accepted revision'); END;
            CREATE TRIGGER IF NOT EXISTS studio_evo_candidate_id BEFORE UPDATE OF folder,role,variant,base_revision,
              feedback_ids,created ON studio_evo_candidates BEGIN SELECT RAISE(ABORT,'immutable candidate'); END;
            CREATE TRIGGER IF NOT EXISTS studio_evo_candidate_job BEFORE UPDATE OF model,job_id ON studio_evo_candidates
              WHEN OLD.job_id IS NOT NULL BEGIN SELECT RAISE(ABORT,'benchmark already linked'); END;
            CREATE TRIGGER IF NOT EXISTS studio_evo_candidate_report BEFORE UPDATE OF benchmark ON studio_evo_candidates
              WHEN OLD.benchmark IS NOT NULL BEGIN SELECT RAISE(ABORT,'immutable benchmark receipt'); END;
            CREATE TRIGGER IF NOT EXISTS studio_evo_skill_text BEFORE UPDATE OF folder,role,skill_revision,previous_id,
              feedback_ids,title,proposal,created ON studio_evo_skills BEGIN SELECT RAISE(ABORT,'immutable skill proposal'); END;
            """)

    @contextmanager
    def _tx(self,write=False):
        with closing(sqlite3.connect(self.db,timeout=8)) as cx,cx:
            cx.row_factory=sqlite3.Row;cx.execute("PRAGMA foreign_keys=ON")
            cx.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield cx

    @staticmethod
    def _folder(cx,folder):
        if not cx.execute("SELECT 1 FROM folders WHERE id=?",(_int(folder),)).fetchone():_bad("Unknown registered folder.")

    @staticmethod
    def _row(cx,table,folder,ident):
        if table not in ("studio_evo_candidates","studio_evo_skills"):_bad("Invalid ledger.")
        r=cx.execute(f"SELECT * FROM {table} WHERE folder=? AND id=?",(_int(folder),_int(ident))).fetchone()
        if not r:_bad("Record does not belong to the selected folder.")
        return r

    @staticmethod
    def _public(r):
        r=dict(r)
        if "feedback_ids" in r:r["feedback_ids"]=json.loads(r["feedback_ids"])
        if r.get("benchmark") is not None:r["benchmark"]=json.loads(r["benchmark"])
        if "base_revision" in r:
            b=r["benchmark"] or {}
            r.update(model_digest=b.get("model_digest",""),policy_digest=b.get("policy_digest",""),
                     benchmark_hash=b.get("report_hash",""),evaluator_version=b.get("version",""))
        return r

    def _active(self,cx,folder,role):
        self._folder(cx,folder);_role(role)
        r=cx.execute("SELECT * FROM studio_evo_revisions WHERE folder=? AND role=? ORDER BY revision DESC LIMIT 1",(folder,role)).fetchone()
        out=dict(r) if r else dict(folder=folder,role=role,revision=0,variant="baseline",candidate_id=None,model="",
                    model_digest="",policy_digest="",benchmark_hash="",evaluator_version="",action="default",previous_revision=0,created=None)
        stale=False
        if out["variant"]=="compact":
            from . import specialists
            try:stale=(out["evaluator_version"]!=_eval().EVAL_VERSION or out["policy_digest"]!=specialists.profile_policy_digest())
            except (OSError,ValueError,TypeError):stale=True
        if stale:out.update(variant="baseline",model="",model_digest="",policy_digest="",benchmark_hash="",evaluator_version="",candidate_id=None)
        return out|{"limits":dict(LIMITS[out["variant"]]),"stale_evaluator":stale,
                    "effective_revision":0 if stale else out["revision"]}

    def active(self,folder,role):
        with self._tx() as cx:return self._active(cx,folder,role)

    profile=active

    def feedback(self,folder,run,role,rating,report_hash):
        _role(role);_int(run);_hex(report_hash)
        if type(rating) is not str or rating not in RATINGS:_bad("Unknown human rating.")
        with self._tx(True) as cx:
            self._folder(cx,folder)
            # Hash the exact selected result privately; never select the job query, source or note into this ledger.
            cx.create_function("evo_report_digest",1,lambda s:digest(json.loads(s)))
            r=cx.execute("""SELECT j.id AS job,j.model,json_extract(j.result,'$.profile_revision') AS revision,
                 json_type(j.result,'$.profile_revision') AS rev_type,json_extract(j.result,'$.profile_variant') AS variant,
                 json_extract(j.result,'$.model') AS observed_model,evo_report_digest(j.result) AS fingerprint
                 FROM studio_router_runs r JOIN studio_audit_jobs j ON j.folder=r.folder AND j.id=r.job_id
                 WHERE r.folder=? AND r.id=? AND r.state='result_ready' AND j.state='result_ready'
                 AND json_extract(r.plan,'$.provider')='qwen' AND json_extract(r.plan,'$.mode')='local'
                 AND json_extract(r.plan,'$.external_calls')=0 AND json_extract(r.plan,'$.kind')=?
                 AND json_extract(r.plan,'$.action')=? AND json_extract(r.plan,'$.model')=j.model
                 AND j.role=? AND j.request_id=? AND length(CAST(j.result AS BLOB)) BETWEEN 2 AND 262144
                 AND json_valid(j.result) AND json_extract(j.result,'$.role')=?
                 AND json_extract(j.result,'$.status') IN ('observations','insufficient_evidence')""",
                 (folder,run,"specialist_"+role,"specialist_"+role,role,"route-"+str(run),role)).fetchone()
            if r is None or r["fingerprint"]!=report_hash or r["observed_model"]!=r["model"]:
                _bad("Fresh exact completed local specialist report required.")
            _model(r["model"]);rev=0 if r["rev_type"] is None else r["revision"]
            variant=r["variant"] if r["variant"] is not None else "baseline"
            if r["rev_type"] not in ("integer",None) or variant not in LIMITS or (rev==0 and variant!="baseline"):
                _bad("Invalid specialist profile receipt.")
            _int(rev,True)
            old=cx.execute("SELECT * FROM studio_evo_feedback WHERE folder=? AND run_id=?",(folder,run)).fetchone()
            if old:
                if old["report_hash"]==report_hash and old["rating"]==rating:return dict(old)
                _bad("This run already has an immutable human rating.")
            if cx.execute("SELECT count(*) FROM studio_evo_feedback WHERE folder=?",(folder,)).fetchone()[0]>=5000:_bad("Feedback limit reached.")
            i=cx.execute("""INSERT INTO studio_evo_feedback(folder,role,run_id,job_id,rating,report_hash,model,
              profile_revision,profile_variant,created) VALUES(?,?,?,?,?,?,?,?,?,?)""",
              (folder,role,run,r["job"],rating,report_hash,r["model"],rev,variant,_now())).lastrowid
            return dict(cx.execute("SELECT * FROM studio_evo_feedback WHERE id=?",(i,)).fetchone())

    def _feedback_refs(self,cx,folder,role,ids):
        self._folder(cx,folder);_role(role)
        rows=[cx.execute("SELECT * FROM studio_evo_feedback WHERE folder=? AND role=? AND id=?",(folder,role,i)).fetchone() for i in ids]
        if not all(rows):_bad("Feedback is missing or belongs to another role or folder.")
        return rows

    def candidate(self,folder,role,feedback_ids,revision):
        ids=_feedback_ids(feedback_ids);_int(revision,True)
        if role not in SUPPORTED:_bad("This role has no independent gold benchmark.")
        with self._tx(True) as cx:
            refs=self._feedback_refs(cx,folder,role,ids);p=self._active(cx,folder,role)
            if (p["revision"]!=revision or p["variant"]!="baseline" or p["stale_evaluator"]
                    or any(r["profile_revision"]!=revision or r["profile_variant"]!="baseline" for r in refs)):
                _bad("Candidate needs feedback on the active baseline revision.")
            if cx.execute("SELECT count(*) FROM studio_evo_candidates WHERE folder=?",(folder,)).fetchone()[0]>=500:_bad("Candidate limit reached.")
            args=(folder,role,revision,_packed(ids))
            if cx.execute("SELECT 1 FROM studio_evo_candidates WHERE folder=? AND role=? AND base_revision=? AND feedback_ids=?",args).fetchone():
                _bad("A candidate already exists for these baseline observations.")
            now=_now();i=cx.execute("""INSERT INTO studio_evo_candidates(folder,role,base_revision,feedback_ids,variant,
              state,version,created,updated) VALUES(?,?,?,?,'compact','draft',1,?,?)""",(*args,now,now)).lastrowid
            return self._public(self._row(cx,"studio_evo_candidates",folder,i))

    def get_candidate(self,folder,candidate):
        with self._tx() as cx:return self._public(self._row(cx,"studio_evo_candidates",folder,candidate))

    def _base(self,cx,r):
        p=self._active(cx,r["folder"],r["role"])
        if p["revision"]!=r["base_revision"] or p["variant"]!="baseline" or p["stale_evaluator"]:
            _bad("The selected candidate was built against a different baseline.")
        return p

    def queue(self,folder,candidate,version,model):
        from .audit_queue import MAX_ACTIVE
        _int(version);_model(model)
        with self._tx(True) as cx:
            r=self._row(cx,"studio_evo_candidates",folder,candidate);self._base(cx,r)
            if r["version"]!=version or r["state"]!="draft" or r["job_id"] is not None:_bad("Candidate changed or benchmark already requested.")
            if cx.execute("SELECT COUNT(*) FROM studio_audit_jobs WHERE state IN ('queued','running') OR owner IS NOT NULL").fetchone()[0]>=MAX_ACTIVE:
                _bad("The shared local queue is full.")
            now=_now();job=cx.execute("""INSERT INTO studio_audit_jobs(folder,query,model,request_id,state,role,created,updated)
                  VALUES(?,?,?,?,'queued','evolution',?,?)""",(folder,str(candidate),model,"evolution-"+str(candidate),now,now)).lastrowid
            cx.execute("UPDATE studio_evo_candidates SET state='queued',model=?,job_id=?,version=version+1,updated=? WHERE id=?",
                       (model,job,now,candidate))
            return self._public(self._row(cx,"studio_evo_candidates",folder,candidate))

    @staticmethod
    def _job(cx,r):
        j=cx.execute("""SELECT id,state,attempts,owner,CASE WHEN state='result_ready' AND length(CAST(result AS BLOB))<=262144
                  THEN result END AS result FROM studio_audit_jobs WHERE folder=? AND id=? AND role='evolution'
                  AND model=? AND query=? AND request_id=?""",(r["folder"],r["job_id"],r["model"],str(r["id"]),"evolution-"+str(r["id"]))).fetchone()
        if not j or j["attempts"] not in (0,1):_bad("Invalid or replayed linked evolution job.")
        return j

    def benchmark_input(self,folder,candidate,model):
        _model(model)
        with self._tx() as cx:
            r=self._row(cx,"studio_evo_candidates",folder,candidate);j=self._job(cx,r);self._base(cx,r)
            if r["state"] not in ("queued","running") or j["state"]!="running" or not j["owner"] or j["attempts"]!=1 or r["model"]!=model:
                _bad("The local queue does not own this benchmark.")
            return {"folder":folder,"candidate":candidate,"role":r["role"],"model":model,"job_id":j["id"]}

    def refresh(self,folder,candidate):
        with self._tx(True) as cx:
            r=self._row(cx,"studio_evo_candidates",folder,candidate)
            if r["state"] not in ("queued","running"):return self._public(r)
            summary=None
            try:
                j=self._job(cx,r); st=j["state"]
                if st=="result_ready" and j["attempts"]==1:
                    summary=_summary(j["result"],r["role"],r["model"]); state="passed" if summary["gate"] else "rejected"
                elif st in ("queued","running","interrupted","cancelled"):state=st
                else:state="failed"
            except (TypeError,KeyError,ValueError,RecursionError):state="failed"
            if state!=r["state"]:
                cx.execute("UPDATE studio_evo_candidates SET state=?,benchmark=?,updated=?,version=version+1 WHERE id=?",
                           (state,_packed(summary) if summary else None,_now(),candidate))
            return self._public(self._row(cx,"studio_evo_candidates",folder,candidate))


    @staticmethod
    def _idle(cx,folder):
        args=(folder,*ROLES)
        if cx.execute("SELECT 1 FROM studio_audit_jobs WHERE folder=? AND role IN ("+
                      ",".join("?" for _ in ROLES)+") AND (state IN ('queued','running') OR owner IS NOT NULL) LIMIT 1",args).fetchone():
            _bad("Wait for this folder's pending specialist jobs before changing its profile.")
        if cx.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='studio_goal_plans'").fetchone():
            if cx.execute("SELECT 1 FROM studio_goal_plans WHERE folder=? AND state='active' LIMIT 1",(folder,)).fetchone():
                _bad("Pause or finish the folder's active goal plan before changing its profile.")

    @staticmethod
    def _revision(cx,folder,role,rev,variant,candidate,summary,action):
        cx.execute("""INSERT INTO studio_evo_revisions(folder,role,revision,variant,candidate_id,model,model_digest,
            policy_digest,benchmark_hash,evaluator_version,action,previous_revision,created)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",(folder,role,rev+1,variant,candidate,summary.get("model",""),
            summary.get("model_digest",""),summary.get("policy_digest",""),summary.get("report_hash",""),summary.get("version",""),
            action,rev,_now()))

    def activate(self,folder,candidate,version,revision,confirmed):
        _int(version);_int(revision,True)
        if confirmed is not True:_bad("Explicit human confirmation is required.")
        with self._tx(True) as cx:
            r=self._row(cx,"studio_evo_candidates",folder,candidate);p=self._base(cx,r)
            if revision!=p["revision"] or version!=r["version"] or r["state"]!="passed":_bad("Candidate is not a current, benchmarked proposal.")
            self._idle(cx,folder);j=self._job(cx,r)
            if j["state"]!="result_ready" or j["attempts"]!=1:_bad("Completed linked benchmark required.")
            s=_summary(j["result"],r["role"],r["model"])
            if not s["gate"] or _packed(s)!=r["benchmark"]:_bad("Benchmark receipt changed; activation refused.")
            self._revision(cx,folder,r["role"],revision,"compact",candidate,s,"activate")
            cx.execute("UPDATE studio_evo_candidates SET state='activated',version=version+1,updated=? WHERE id=?",(_now(),candidate))
            return self._active(cx,folder,r["role"])

    def rollback(self,folder,role,revision,confirmed):
        _int(revision,True);_role(role)
        if confirmed is not True:_bad("Explicit human confirmation is required.")
        with self._tx(True) as cx:
            p=self._active(cx,folder,role)
            if p["revision"]!=revision or p["action"]!="activate":_bad("There is no current accepted change to roll back.")
            old=cx.execute("SELECT variant FROM studio_evo_revisions WHERE folder=? AND role=? AND revision=?",
                           (folder,role,p["previous_revision"])).fetchone()
            if old is not None and old["variant"]!="baseline" or old is None and p["previous_revision"]!=0:
                _bad("Previous accepted baseline cannot be verified.")
            self._idle(cx,folder)
            self._revision(cx,folder,role,revision,"baseline",None,{},"rollback")
            return self._active(cx,folder,role)

    def suggest(self,folder,role,feedback_ids):
        ids=_feedback_ids(feedback_ids)
        with self._tx(True) as cx:
            refs=self._feedback_refs(cx,folder,role,ids)
            old=cx.execute("SELECT id,skill_revision FROM studio_evo_skills WHERE folder=? AND role=? ORDER BY skill_revision DESC LIMIT 1",
                           (folder,role)).fetchone()
            ver=old["skill_revision"]+1 if old else 1
            if ver>500:_bad("Skill suggestion limit reached.")
            if cx.execute("SELECT 1 FROM studio_evo_skills WHERE folder=? AND role=? AND feedback_ids=?",(folder,role,_packed(ids))).fetchone():
                _bad("These observations already have a versioned skill suggestion.")
            ratings={r["rating"] for r in refs}
            if "incorrect" in ratings:
                title="Проверка спорных выводов";text="Памятка для рецензента: сопоставить спорный вывод с указанной строкой и отметить расхождение."
            elif "needs_review" in ratings:
                title="Повторная проверка источника";text="Памятка для рецензента: перед использованием вывода повторно открыть источник и проверить его актуальность."
            else:
                title="Пример полезного наблюдения";text="Памятка для рецензента: использовать отмеченные наблюдения как примеры при ручном сравнении, не как доказанные факты."
            now=_now();i=cx.execute("""INSERT INTO studio_evo_skills(folder,role,skill_revision,previous_id,feedback_ids,title,
                    proposal,state,version,created,updated) VALUES(?,?,?,?,?,?,?,'proposed',1,?,?)""",
                    (folder,role,ver,old["id"] if old else None,_packed(ids),title,text,now,now)).lastrowid
            return self._public(self._row(cx,"studio_evo_skills",folder,i))

    def decide(self,folder,suggestion,version,decision):
        _int(version)
        if type(decision) is not str or decision not in ("accept","reject"):_bad("Select accept or reject.")
        with self._tx(True) as cx:
            r=self._row(cx,"studio_evo_skills",folder,suggestion)
            if r["version"]!=version or r["state"]!="proposed":_bad("Skill suggestion has already changed.")
            cx.execute("UPDATE studio_evo_skills SET state=?,version=version+1,updated=? WHERE id=?",
                       ("accepted" if decision=="accept" else "rejected",_now(),suggestion))
            return self._public(self._row(cx,"studio_evo_skills",folder,suggestion))

    def overview(self,folder):
        with self._tx() as cx:
            self._folder(cx,folder)
            def recent(table):
                return [self._public(x) for x in cx.execute("SELECT * FROM "+table+" WHERE folder=? ORDER BY id DESC LIMIT 50",(folder,))]
            return {"profiles":[self._active(cx,folder,r) for r in ROLES],"feedback":recent("studio_evo_feedback"),
                    "candidates":recent("studio_evo_candidates"),"suggestions":recent("studio_evo_skills"),
                    "revisions":[dict(x) for x in cx.execute("SELECT * FROM studio_evo_revisions WHERE folder=? ORDER BY created DESC,revision DESC LIMIT 50",(folder,))],
                    "training":{"enabled":False},"supported_roles":list(SUPPORTED)}
