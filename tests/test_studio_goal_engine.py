"""Temporary SQLite only, no Router submission/model/network/process/project mutation."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
from threading import Barrier
import unittest
from unittest.mock import patch

from studio import goal_engine as ge
from studio.workspace import Workspace


class GoalEngineTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        home=Path(self.temp.name);root=home/"one";other=home/"two";root.mkdir();other.mkdir()
        self.w=Workspace(home/"workspace.sqlite3")
        self.folder=self.w.add(str(root))["id"];self.f2=self.w.add(str(other))["id"]
        self.goal=self.w.save(self.folder,"Orient","Inspect",criteria="Evidence")["id"]
        self.engine=ge.GoalEngine(self.w)
        self.b={"max_steps":12,"max_attempts":12,"max_seconds":60,"max_tokens":15000}

    def step(self,key,kind="context",depends=(),**extras):
        return {"key":key,"kind":kind,"query":"synthetic search","depends":list(depends),**extras}

    def make(self,steps=None,mode="persistent",auto=True,**limits):
        return self.engine.create(self.folder,self.goal,1,mode,steps if steps is not None else [self.step("a")],
                                  self.b|limits,auto=auto)

    def action(self,run,action):
        return self.engine.control(self.folder,run["id"],run["version"],action)

    def claim(self,run,manual=False):
        return self.engine.claim(self.folder,run["id"],run["version"],manual=manual)

    def settle(self,run,step,route,outcome="completed",tokens=None):
        self.engine.link(self.folder,run["id"],step["key"],step["request_id"],route)
        return self.engine.finish(self.folder,run["id"],step["key"],step["request_id"],outcome,tokens)

    def test_validate_modes_cycles_local_allowlist_and_field_types(self):
        for mode in ge.MODES:
            r=self.make(mode=mode,auto=False,max_tokens=0)
            self.assertEqual((r["mode"],r["state"],r["version"]),(mode,"ready",1))
        for mode in ("manual","assisted"):
            with self.assertRaises(ValueError):self.make(mode=mode,auto=True)
        for steps in ([],[self.step("a",depends=["b"])],
                      [self.step("a",depends=["b"]),self.step("b",depends=["a"])],
                      [self.step("a"),self.step("a")],[self.step("a","implement")],
                      [self.step("a","codex")],[self.step("x",query="password = 'SYNTHETIC-only'")],
                      [self.step("x",command="SHOULD_NEVER_EXECUTE")],
                      [self.step("x","specialist_reader",model="qwen3:cloud")]):
            with self.assertRaises(ValueError):self.make(steps)
        with self.assertRaises(ValueError):self.make([self.step("a","specialist_reader")],mode="economy")
        with self.assertRaises(ValueError):self.make([self.step("a","specialist_memory")],mode="audit")
        with self.assertRaises(ValueError):self.make(max_tokens=True)
        with self.assertRaises(ValueError):self.engine.create(self.f2,self.goal,1,"manual",[self.step("a")],self.b)

    def test_fork_join_dag_upstream_once_no_orphan_resubmit(self):
        r=self.make([self.step("join",depends=("a","b")),self.step("b",depends=("a",)),self.step("a")])
        r=self.action(r,"start")
        for idx,key in enumerate(("a","b","join"),1):
            s=self.claim(r);self.assertEqual(s["key"],key)
            active=self.engine.get(self.folder,r["id"])
            self.assertIsNone(self.claim(active))
            r=self.settle(r,s,idx)
            # Duplicate identical confirmation is idempotent and spends nothing.
            same=self.engine.finish(self.folder,r["id"],key,s["request_id"],"completed",None)
            self.assertEqual((same["version"],same["usage"]["attempts"]),(r["version"],idx))
        self.assertEqual((r["state"],r["stop_reason"]),("completed","all_steps_completed"))
        self.assertEqual(r["usage"]["tokens"],0)
        self.assertEqual(len({x["request_id"] for x in r["steps"]}),3)
        self.assertIsNone(self.claim(r))
        with self.assertRaises(ValueError):self.action(r,"resume")

    def test_double_claim_and_constructor_never_change_a_live_plan(self):
        r=self.action(self.make(),"start");barrier=Barrier(2)
        def take(_):
            barrier.wait(timeout=5)
            try:return self.claim(r)
            except ge.StaleGoalRun:return None
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes=list(pool.map(take,[0,1]))
        self.assertEqual(sum(x is not None for x in outcomes),1)
        s=next(x for x in outcomes if x is not None)
        newer=ge.GoalEngine(self.w.path)
        before=newer.get(self.folder,r["id"])
        self.assertEqual(before["state"],"active")
        self.assertIsNone(newer.claim(self.folder,r["id"],before["version"]))
        self.assertEqual(newer.recover(),1);self.assertEqual(newer.recover(),0)
        paused=newer.get(self.folder,r["id"])
        self.assertEqual(paused["stop_reason"],"restart_paused")
        self.assertEqual(paused["steps"][0]["request_id"],s["request_id"])
        self.assertEqual(newer.active()[0]["id"],r["id"])
        resumed=self.action(paused,"resume")
        self.assertIsNone(self.claim(resumed))  # reconcile by existing request; no new work
        halted=newer.finish(self.folder,r["id"],s["key"],s["request_id"],"ambiguous",0)
        self.assertEqual((halted["state"],halted["usage"]["attempts"]),("halted",1))
        self.assertFalse(newer.active())

    def test_total_shared_model_budget_survives_provider_and_model_change(self):
        steps=[self.step("a","specialist_reader",model="qwen3:8b"),
               self.step("b","recommendation_ai",("a",),model="qwen3:4b-instruct")]
        r=self.action(self.make(steps,max_tokens=5000),"start")
        s=self.claim(r);self.assertEqual(s["reserved_tokens"],4646)
        reserved=self.engine.get(self.folder,r["id"])
        self.assertEqual(reserved["usage"]["reserved_tokens"],4646)
        r=self.settle(r,s,1,tokens=1200)
        self.assertEqual((r["usage"]["tokens"],r["usage"]["reserved_tokens"]),(1200,0))
        self.assertIsNone(self.claim(r))
        stopped=self.engine.get(self.folder,r["id"])
        self.assertEqual((stopped["stop_reason"],stopped["steps"][1]["state"]),("max_tokens","pending"))
        self.assertEqual(stopped["budget"]["max_tokens"],5000)

    def test_unknown_or_over_budget_usage_halts_and_cannot_rewrite_receipt(self):
        for index,(usage,reason,charge) in enumerate(((None,"unknown_usage",4246),(5000,"token_overrun",5000)),10):
            r=self.action(self.make([self.step("a","recommendation_ai")],max_tokens=4246),"start");s=self.claim(r)
            done=self.settle(r,s,index,tokens=usage)
            self.assertEqual((done["state"],done["stop_reason"],done["usage"]["tokens"]),("halted",reason,charge))
            self.assertEqual(done["usage"]["unknown_attempts"],int(usage is None))
            self.assertEqual(done["steps"][0]["state"],"ambiguous")
            with self.assertRaises(ValueError):
                self.engine.finish(self.folder,r["id"],"a",s["request_id"],"completed",1)

    def test_pause_resume_deadline_goal_revision_and_cancellation_terminal(self):
        with patch.object(ge.time,"time",return_value=1000.):
            r=self.action(self.make(max_seconds=5),"start");paused=self.action(r,"pause")
        with patch.object(ge.time,"time",return_value=1006.):
            stopped=self.action(paused,"resume")
            self.assertEqual((stopped["stop_reason"],stopped["deadline"]),("deadline",r["deadline"]))
        r=self.action(self.make(),"start");s=self.claim(r)
        self.w.save(self.folder,"Orient","Changed",criteria="Evidence",goal=self.goal,version=1)
        halted=self.engine.check(self.folder,r["id"])
        self.assertEqual(halted["stop_reason"],"goal_changed")
        # No successful reconciliation can revive a plan already halted.
        final=self.settle(halted,s,99,tokens=0)
        self.assertEqual((final["state"],final["stop_reason"]),("halted","goal_changed"))
        with self.assertRaises(ValueError):self.make()
        fresh=self.engine.create(self.folder,self.goal,2,"persistent",[self.step("c")],self.b,True)
        fresh=self.action(fresh,"start");s=self.claim(fresh)
        cancel=self.action(self.engine.get(self.folder,fresh["id"]),"cancel")
        self.assertEqual(self.settle(cancel,s,100)["state"],"cancelled")
        with self.assertRaises(ValueError):self.action(self.engine.get(self.folder,fresh["id"]),"resume")

    def test_plan_against_paused_goal_never_starts_and_foreign_goal_rejected(self):
        self.w.save(self.folder,"Orient","Paused",state="paused",goal=self.goal,version=1)
        r=self.engine.create(self.folder,self.goal,2,"persistent",[self.step("a")],self.b,True)
        self.assertEqual(self.action(r,"start")["stop_reason"],"goal_inactive")
        for call in (lambda:self.engine.get(self.f2,r["id"]),lambda:self.engine.halt(self.f2,r["id"],1,"stale_evidence"),
                     lambda:self.engine.control(self.f2,r["id"],1,"cancel")):
            with self.assertRaises(ValueError):call()
        self.assertEqual(self.engine.list(self.f2),[])

    def test_manual_assisted_and_goal_merge_gate(self):
        r=self.action(self.make([self.step("a"),self.step("b")],mode="assisted",auto=False),"start")
        self.assertIsNone(self.claim(r))
        s=self.claim(r,manual=True);r=self.settle(r,s,20)
        self.assertEqual(r["stop_reason"],"awaiting_approval")
        self.assertIsNone(self.claim(r,manual=True))
        r=self.action(r,"resume");s=self.claim(r,manual=True);self.assertEqual(self.settle(r,s,21)["state"],"completed")
        r=self.action(self.make([self.step("a"),self.step("b"),self.step("c",depends=("a","b"))],mode="goal"),"start")
        for route in (22,23):
            s=self.claim(r);r=self.settle(r,s,route)
        self.assertIsNone(self.claim(r))
        r=self.engine.get(self.folder,r["id"]);self.assertEqual(r["stop_reason"],"milestone_review")
        r=self.action(r,"resume");s=self.claim(r);self.assertEqual(s["key"],"c")

    def test_two_independent_zero_token_limits_steps_attempts_and_explicit_halt(self):
        for i,k in enumerate(("max_steps","max_attempts"),101):
            r=self.action(self.make([self.step("a"),self.step("b")],max_tokens=0,**{k:1}),"start")
            s=self.claim(r);r=self.settle(r,s,i);self.assertIsNone(self.claim(r))
            self.assertEqual(self.engine.get(self.folder,r["id"])["stop_reason"],k)
        r=self.action(self.make(),"start")
        h=self.engine.halt(self.folder,r["id"],r["version"],"stale_evidence")
        self.assertEqual((h["usage"]["attempts"],h["state"]),(0,"halted"))
        self.assertEqual(h["checkpoints"][-1]["event"],"stale_evidence")

    def test_scoped_router_link_and_immutable_draft_and_budget(self):
        r=self.action(self.make(),"start");s=self.claim(r)
        with closing(sqlite3.connect(self.w.path)) as db,db:
            db.execute("CREATE TABLE studio_router_runs(id INTEGER PRIMARY KEY,folder INTEGER,request_id TEXT)")
            db.execute("INSERT INTO studio_router_runs VALUES(1,?,?)",(self.f2,s["request_id"]))
            db.execute("INSERT INTO studio_router_runs VALUES(2,?,'unrelated')",(self.folder,))
            db.execute("INSERT INTO studio_router_runs VALUES(3,?,?)",(self.folder,s["request_id"]))
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("UPDATE studio_goal_plans SET budget='{}' WHERE id=?",(r["id"],))
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("UPDATE studio_goal_steps SET query='changed' WHERE run=?",(r["id"],))
        for rid in (1,2):
            with self.assertRaises(ValueError):self.engine.link(self.folder,r["id"],"a",s["request_id"],rid)
        with self.assertRaises(ValueError):
            self.engine.finish(self.folder,r["id"],"a",s["request_id"],"completed",0)
        self.assertEqual(self.engine.link(self.folder,r["id"],"a",s["request_id"],3)["steps"][0]["state"],"linked")
