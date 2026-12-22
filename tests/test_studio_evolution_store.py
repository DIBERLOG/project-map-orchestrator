"""Temporary SQLite, synthetic receipts. No live project, GPU, network or model calls."""
import concurrent.futures
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from studio import evolution_benchmark as eb
from studio import specialists
from studio.audit_queue import AuditQueue
from studio.evolution_store import EvolutionStore, digest
from studio.router_runs import RouterRuns
from studio.workspace import Workspace


MODEL="qwen3:4b-instruct"


def receipt(role="reader",model=MODEL,*,quality=True,cheaper=True):
    # Synthetic arm observations with fixed gold IDs and counts. No inference.
    cases=[]
    for config in eb._CASES[role]:
        name=config[0];p,line,fact=eb._GOLD[name]
        def arm(good,tokens):
            return dict(state="scored",method="local_qwen_anchors",input_tokens=tokens,output_tokens=11,
                        observations=[{"path":p,"line":line,"fact":fact if good else "other"}])
        cases.append({"id":name,"baseline":arm(True,90),"compact":arm(quality,60 if cheaper else 90)})
    out=dict(version=eb.EVAL_VERSION,role=role,model=model,model_digest="a"*64,
             policy_digest=specialists.profile_policy_digest(),cases=cases,comparison=eb._comparison(cases))
    out["report_hash"]=eb._digest(out)
    assert eb.verify_report(out)
    return out


class TestEvolutionStore(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory();self.addCleanup(tmp.cleanup);self.base=Path(tmp.name)
        self.db=self.base/"studio.sqlite";self.ws=Workspace(self.db)
        self.folders=[]
        for n in ("one","two"):
            p=self.base/n;p.mkdir();self.folders.append(self.ws.add(str(p))["id"])
        self.f,self.other=self.folders;self.jobs=AuditQueue(self.db);self.runs=RouterRuns(self.db);self.store=EvolutionStore(self.ws)
        self.counter=0

    def tx(self,sql,*params):
        with closing(sqlite3.connect(self.db)) as cx,cx:
            return cx.execute(sql,params).lastrowid

    def seed(self,folder=None,role="reader",revision=0,variant="baseline",mode="local"):
        folder=folder or self.f;self.counter+=1
        plan={"kind":"specialist_"+role,"action":"specialist_"+role,"provider":"qwen","mode":mode,
              "external_calls":0,"model":MODEL}
        run=self.tx("""INSERT INTO studio_router_runs(folder,request_id,plan,payload_hash,state,created,updated)
            VALUES(?,?,?,?, 'result_ready','fixture','fixture')""",folder,"test"+str(self.counter),json.dumps(plan),"b"*64)
        out={"role":role,"status":"observations","model":MODEL,"notes":[{"source":1,"text":"fixture-private-observation"}],
             "profile_revision":revision,"profile_variant":variant}
        job=self.tx("""INSERT INTO studio_audit_jobs(folder,request_id,query,model,state,role,result,created,updated)
                      VALUES(?,?,?,?,'result_ready',?,?,'fixture','fixture')""",
                    folder,"route-"+str(run),"fixture-private-query",MODEL,role,json.dumps(out))
        self.tx("UPDATE studio_router_runs SET job_id=? WHERE id=?",job,run)
        return run,digest(out),job

    def rate(self,folder=None,role="reader",revision=0,variant="baseline",rating="useful"):
        folder=folder or self.f;run,h,_=self.seed(folder,role,revision,variant)
        return self.store.feedback(folder,run,role,rating,h)

    def cand(self):
        feed=self.rate();return self.store.candidate(self.f,"reader",[feed["id"]],0)

    def done(self,*,quality=True,cheaper=True):
        c=self.cand();c=self.store.queue(self.f,c["id"],c["version"],MODEL)
        def only_synthetic(folder,query,model,role):
            self.assertEqual(role,"evolution");b=self.store.benchmark_input(folder,int(query),model)
            self.assertEqual(b["job_id"],c["job_id"]);self.assertEqual(b["role"],"reader")
            return receipt(b["role"],model,quality=quality,cheaper=cheaper)
        job=self.jobs.run_next(lambda *_:self.fail("Unexpected audit"),only_synthetic)
        self.assertEqual(job["state"],"result_ready")
        return self.store.refresh(self.f,c["id"])

    def test_exact_fresh_local_identity_no_query_or_raw_observations(self):
        r,h,j=self.seed();store=self.store
        for f,role,d in ((self.other,"reader",h),(self.f,"diff",h),(self.f,"reader","c"*64)):
            with self.assertRaises(ValueError):store.feedback(f,r,role,"useful",d)
        a=store.feedback(self.f,r,"reader","needs_review",h)
        self.assertEqual(store.feedback(self.f,r,"reader","needs_review",h),a)
        with self.assertRaises(ValueError):store.feedback(self.f,r,"reader","incorrect",h)
        r2,h2,_=self.seed(mode="hybrid")
        with self.assertRaises(ValueError):store.feedback(self.f,r2,"reader","useful",h2)
        text=json.dumps(store.overview(self.f))
        self.assertNotIn("fixture-private",text);self.assertNotIn("notes",a)
        with self.assertRaises(sqlite3.IntegrityError):
            self.tx("UPDATE studio_evo_feedback SET rating='useful' WHERE id=?",a["id"])

    def test_cross_folder_role_and_baseline_epoch_isolation(self):
        for feed in (self.rate(self.other),self.rate(role="dependency"),self.rate(revision=1)):
            with self.assertRaises(ValueError):self.store.candidate(self.f,"reader",[feed["id"]],0)
        diff=self.rate(role="diff")
        with self.assertRaises(ValueError):self.store.candidate(self.f,"diff",[diff["id"]],0)
        c=self.cand()
        with self.assertRaises(ValueError):self.store.get_candidate(self.other,c["id"])
        with self.assertRaises(ValueError):self.store.queue(self.f,c["id"],c["version"],"remote/cloud")
        self.assertEqual(self.store.active(self.other,"reader")["limits"],{"max_chars":3000,"max_sources":3})
        self.assertFalse(self.store.overview(self.other)["training"]["enabled"])

    def test_atomic_queue_only_one_shared_job_and_no_retry(self):
        c=self.cand()
        def issue(_):
            try:return self.store.queue(self.f,c["id"],c["version"],MODEL)["id"]
            except ValueError:return None
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            self.assertEqual(sum(r is not None for r in pool.map(issue,[1,2])),1)
        c=self.store.get_candidate(self.f,c["id"])
        with self.assertRaises(ValueError):self.store.benchmark_input(self.f,c["id"],MODEL)
        self.jobs.cancel(self.f,c["job_id"]);c=self.store.refresh(self.f,c["id"])
        self.assertEqual(c["state"],"cancelled")
        with self.assertRaises(ValueError):self.store.queue(self.f,c["id"],c["version"],MODEL)

    def test_gate_requires_gold_and_measured_strict_improvement(self):
        for quality,cheaper,why in ((False,True,"quality_regression"),(True,False,"no_strict_gain")):
            c=self.done(quality=quality,cheaper=cheaper)
            self.assertEqual(c["state"],"rejected");self.assertFalse(c["benchmark"]["gate"])
            self.assertEqual(c["benchmark"]["reason"],why)
            with self.assertRaises(ValueError):self.store.activate(self.f,c["id"],c["version"],0,True)

    def test_activate_explicit_and_rollback_append_only_model_and_policy_bound(self):
        c=self.done();self.assertEqual(c["state"],"passed");self.assertTrue(c["benchmark"]["gate"])
        self.assertEqual(c["model_digest"],"a"*64)
        for version,rev,ok in ((c["version"]-1,0,True),(c["version"],1,True),(c["version"],0,1)):
            with self.assertRaises(ValueError):self.store.activate(self.f,c["id"],version,rev,ok)
        p=self.store.activate(self.f,c["id"],c["version"],0,True)
        self.assertEqual((p["variant"],p["revision"],p["model_digest"],p["limits"]),("compact",1,"a"*64,{"max_chars":2000,"max_sources":2}))
        with patch.object(specialists,"profile_policy_digest",return_value="d"*64):
            stale=self.store.active(self.f,"reader");self.assertEqual(stale["variant"],"baseline");self.assertTrue(stale["stale_evaluator"])
            self.assertEqual(stale["effective_revision"],0)
        self.assertEqual(self.store.active(self.other,"reader")["revision"],0)
        with self.assertRaises(ValueError):self.store.rollback(self.f,"reader",1,False)
        p=self.store.rollback(self.f,"reader",1,True)
        self.assertEqual((p["variant"],p["revision"],p["model"]),("baseline",2,""))
        with self.assertRaises(ValueError):self.store.activate(self.f,c["id"],c["version"],2,True)
        self.assertEqual(len(EvolutionStore(self.ws).overview(self.f)["revisions"]),2)

    def test_tampered_worker_receipt_rechecked_at_activation_and_refresh(self):
        c=self.done()
        changed=receipt();changed["model_digest"]="d"*64
        changed["report_hash"]=eb._digest({k:v for k,v in changed.items() if k!="report_hash"})
        self.assertTrue(eb.verify_report(changed))
        self.tx("UPDATE studio_audit_jobs SET result=? WHERE id=?",json.dumps(changed),c["job_id"])
        with self.assertRaises(ValueError):self.store.activate(self.f,c["id"],c["version"],0,True)
        c=self.cand();c=self.store.queue(self.f,c["id"],c["version"],MODEL)
        changed["comparison"]["gate"]=False
        self.tx("UPDATE studio_audit_jobs SET state='result_ready',attempts=1,result=? WHERE id=?",json.dumps(changed),c["job_id"])
        self.assertEqual(self.store.refresh(self.f,c["id"])["state"],"failed")

    def test_busy_or_competing_candidate_never_moves_active_profile(self):
        a,b=self.done(),self.done()
        pending=self.jobs.enqueue(self.f,"ordinary local task",MODEL,"pending","summary")
        with self.assertRaises(ValueError):self.store.activate(self.f,a["id"],a["version"],0,True)
        self.jobs.cancel(self.f,pending["id"])
        self.tx("CREATE TABLE studio_goal_plans(folder INTEGER,state TEXT)")
        self.tx("INSERT INTO studio_goal_plans VALUES(?,'active')",self.f)
        with self.assertRaises(ValueError):self.store.activate(self.f,a["id"],a["version"],0,True)
        self.tx("UPDATE studio_goal_plans SET state='paused'")
        self.store.activate(self.f,a["id"],a["version"],0,True)
        with self.assertRaises(ValueError):self.store.activate(self.f,b["id"],b["version"],0,True)

    def test_inert_skill_versions_derive_from_exact_ratings(self):
        a=self.rate(rating="incorrect");s=self.store.suggest(self.f,"reader",[a["id"]])
        self.assertEqual((s["version"],s["skill_revision"],s["state"]),(1,1,"proposed"))
        self.assertNotIn("fixture-private",str(s));self.assertNotIn("command",s)
        with self.assertRaises(ValueError):self.store.decide(self.other,s["id"],1,"accept")
        with self.assertRaises(ValueError):self.store.decide(self.f,s["id"],1,"install")
        self.assertEqual(self.store.decide(self.f,s["id"],1,"accept")["state"],"accepted")
        with self.assertRaises(ValueError):self.store.decide(self.f,s["id"],1,"reject")
        t=self.store.suggest(self.f,"reader",[self.rate(rating="needs_review")["id"]])
        self.assertEqual((t["previous_id"],t["skill_revision"]),(s["id"],2))
        self.assertEqual(self.store.decide(self.f,t["id"],1,"reject")["state"],"rejected")
        self.assertEqual(self.store.active(self.f,"reader")["revision"],0)


if __name__=="__main__":unittest.main()
