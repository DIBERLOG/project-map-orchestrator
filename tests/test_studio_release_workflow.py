"""Cross-feature release acceptance against ephemeral Git, HTTP and SQLite only.

No test imports or executes code from the inspected project. The only live
sockets are ephemeral Studio loopback HTTP; Ollama and paid calls are fenced.
An approved fixture edit represents the owner's action, not an autonomous agent.
"""
from contextlib import closing
from http.client import HTTPConnection
from pathlib import Path
import hashlib
import json
import os
import queue
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from studio import __version__
from studio.audit_queue import AuditQueue
from studio.goal_engine import GoalEngine
from studio.mcp import Bridge
from studio.router_service import RouterService
from studio.server import make_server
from studio.workspace import Workspace
from studio.worktree_store import _git_exe

ORIGINAL = b"def collect_packages(items=[]):\n    return len(items)\n"
FIXED = b"def collect_packages(items=None):\n    if items is None:\n        items = []\n    return len(items)\n"
HELPER = b"def label():\n    return 'sealed'\n"
TAG = "qwen3:4b-instruct"


class ReleaseAcceptance(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory(prefix="studio-v1-accept-")
        self.addCleanup(tmp.cleanup)
        self.base=Path(tmp.name).resolve()
        self.root=self.base/"fixture"; self.root.mkdir()
        self.other=self.base/"other"; self.other.mkdir()
        self.hooks=self.base/"empty-hooks"; self.hooks.mkdir()
        self.db=self.base/"workspace.sqlite3"
        self.legacy=self.base/"untouched-legacy.sqlite"
        with closing(sqlite3.connect(self.legacy)) as conn, conn:
            conn.execute("CREATE TABLE acceptance_sentinel (state TEXT)")
            conn.execute("INSERT INTO acceptance_sentinel VALUES ('reserve only')")
        self.legacy_before=hashlib.sha256(self.legacy.read_bytes()).digest()
        self.git("init","-q","--template="+str(self.hooks))
        (self.root/"packages.py").write_bytes(ORIGINAL)
        (self.root/"label.py").write_bytes(HELPER)
        self.git("add","--","packages.py","label.py")
        self.git("commit","-qm","Release fixture baseline")
        self.ws=Workspace(self.db)
        # Production policy sees an offline provider, even for deterministic
        # operations. A surprise inference, external fallback or send fails.
        def stub(target,**options):
            p=patch(target,**options); mock=p.start(); self.addCleanup(p.stop); return mock
        self.models=stub("studio.qwen.models",side_effect=ValueError("Offline fixture"))
        self.local=stub("studio.qwen._ollama",side_effect=AssertionError("No inference or network"))
        self.cloud=stub("studio.deepseek.review",side_effect=AssertionError("No paid call"))
        self.addCleanup(self.assert_boundaries)
        self.server=None
        self.addCleanup(self.stop)
        self.start()
        self.f=self.ok("folder",{"path":str(self.root)})["id"]
        self.g=self.ok("folder",{"path":str(self.other)})["id"]
        self.goal=self.ok("save",{"folder": self.f, "title":"Review parcel collection",
                          "step":"Check defaults without changing code","criteria":"Anchored recommendation"})

    def assert_boundaries(self):
        self.cloud.assert_not_called()
        self.local.assert_not_called()
        self.assertEqual(hashlib.sha256(self.legacy.read_bytes()).digest(),self.legacy_before)

    def git(self,*args):
        env={k:v for k,v in os.environ.items() if not k.upper().startswith("GIT_")}
        env.update(GIT_CONFIG_NOSYSTEM="1",GIT_CONFIG_GLOBAL=os.devnull,GIT_OPTIONAL_LOCKS="0",
                   GIT_TERMINAL_PROMPT="0",GIT_ALLOW_PROTOCOL="")
        return subprocess.check_output([_git_exe(),"-C",str(self.root),"-c","core.autocrlf=false",
                   "-c","core.hooksPath="+str(self.hooks),"-c","core.fsmonitor=false",
                   "-c","user.name=Acceptance fixture","-c","user.email=fixture@example.invalid",
                   *args],stderr=subprocess.PIPE,timeout=20,env=env)

    def start(self):
        self.server=make_server(Workspace(self.db),0,key="unused-synthetic-credential",pmap_path=self.legacy)
        self.thread=threading.Thread(target=self.server.serve_forever,daemon=True)
        self.thread.start()
        self.bridge=Bridge(self.server.server_port)

    def stop(self):
        if self.server is not None:
            self.server.shutdown(); self.thread.join(10); self.server.server_close()
            self.assertFalse(self.thread.is_alive())
            self.server=None

    def http(self,route,body,browser=True):
        port=self.server.server_port
        headers={"X-Studio":"1","Content-Type":"application/json"}
        if browser: headers.update({"Origin":f"http://127.0.0.1:{port}","Sec-Fetch-Site":"same-origin"})
        h=HTTPConnection("127.0.0.1",port,timeout=45)
        try:
            h.request("POST","/api/"+route,json.dumps(body),headers)
            r=h.getresponse()
            return r.status,json.loads(r.read())
        finally:h.close()

    def ok(self,route,body):
        status,res=self.http(route,body)
        self.assertEqual(status,200,(route,res))
        return res

    def run_state(self,rid):
        return self.ok("engine/get",{"folder":self.f,"run":rid})

    def control(self,row,action):
        return self.ok("engine/control",{"folder":self.f,"run":row["id"],"version":row["version"],"action":action})

    def wait(self,rid,states):
        deadline=time.monotonic()+15
        while time.monotonic()<deadline:
            row=self.run_state(rid)
            if row["state"] in states:return row
            time.sleep(.05)
        self.fail(f"Scenario {rid} did not reach {states}; state={row['state']}")

    def build(self,mode="economy",auto=True,steps=None,max_tokens=None):
        data=self.ok("engine/playbook",{"mode":mode,"query":"collect_packages","model":""})
        if steps is not None:
            data["steps"]=[dict(key=f"n{i}",kind=k,query="collect_packages",model="",
                               depends=[] if i==0 else [f"n{i-1}"]) for i,k in enumerate(steps)]
            data["budget"].update(max_steps=len(steps),max_attempts=len(steps))
        if max_tokens is not None:data["budget"]["max_tokens"]=max_tokens
        data.update(folder=self.f,goal=self.goal["id"],goal_version=self.goal["version"],auto=auto)
        return self.ok("engine/create",data)

    def jobs(self):
        return self.ok("router/runs",{"folder":self.f})

    def review(self):
        wt=self.ok("worktrees/create",{"folder":self.f,"scope":["packages.py"]})
        p=Path(wt["path"])
        (p/"packages.py").write_bytes(FIXED)
        r=self.ok("worktree-review/review",{"folder":self.f,"worktree":wt["id"]})
        self.assertEqual(r["files"],["packages.py"])
        self.assertIn("-def collect_packages(items=[]):",r["diff"])
        self.assertIn("+def collect_packages(items=None):",r["diff"])
        args=dict(folder=self.f,worktree=wt["id"],review_id=r["id"],digest=r["digest"])
        self.assertEqual(self.ok("worktree-review/verify",args)["state"],"verified")
        self.assertEqual(self.ok("worktree-review/approve",args|{"confirmed":True})["state"],"approved")
        return wt,args

    def test_goal_to_exact_patch_then_stale_evidence_and_no_replay(self):
        head=self.git("rev-parse","HEAD")
        staged=self.git("ls-files","--stage","-z")
        start=self.ok("sessions/start",{"folder":self.f,"goal_id":self.goal["id"]})
        scenario=self.build()
        self.assertEqual((scenario["state"],self.jobs()),("ready",[]))
        self.assertEqual(self.http("engine/control",dict(folder=self.f,run=scenario["id"],
                             version=scenario["version"],action="start"),browser=False)[0],403)
        self.control(scenario,"start")
        done=self.wait(scenario["id"],{"completed","halted"})
        self.assertEqual(done["state"],"completed",done["stop_reason"])
        self.assertEqual([s["kind"] for s in done["steps"]],["context","recommendations"])
        self.assertEqual(done["usage"]["tokens"],0)
        ctx_id,rec_id=[s["route_id"] for s in done["steps"]]
        self.assertEqual({r["plan"]["provider"] for r in self.jobs()},{"deterministic"})
        report=self.ok("router/status",dict(folder=self.f,run_id=rec_id))["result"]
        card=next(c for c in report["cards"] if c["rule"]=="python.mutable_default_literal")
        sel_args={"folder":self.f,"run_id":rec_id,"report_hash":report["report_hash"],"card_id":card["id"]}
        selected=self.ok("recommendations/select",sel_args)
        self.assertTrue(selected["created"]); self.assertEqual(selected["goal"]["state"],"paused")
        self.assertFalse(self.ok("recommendations/select",sel_args)["created"])

        memory={"folder":self.f,"kind":"semantic","scope":"project","agent":"","title":"collect_packages evidence",
                "body":"collect_packages has the fixture mutable default.","evidence":card["evidence"]}
        remembered=self.ok("memory/create",memory)
        self.ok("memory/create",memory|{"folder":self.g,"body":"OTHER_FOLDER_MEMO","evidence":[]})
        self.ok("memory/create",memory|{"scope":"agent","agent":"test","body":"TEST_ROLE_MEMO","evidence":[]})
        recall=dict(folder=self.f,query="collect_packages",agent="reader")
        recalled=json.dumps(self.ok("memory/recall",recall))
        self.assertIn("fixture mutable default",recalled)
        self.assertNotIn("OTHER_FOLDER_MEMO",recalled);self.assertNotIn("TEST_ROLE_MEMO",recalled)
        cp=self.ok("sessions/checkpoint",dict(folder=self.f,session_id=start["id"],expected_version=start["version"]))
        self.assertEqual((self.root/"packages.py").read_bytes(),ORIGINAL)
        wt,args=self.review()

        ticket=self.bridge.call("studio_memory_recall",recall)
        self.assertEqual(ticket["status"],"approval_required")
        self.assertNotIn("fixture mutable default",json.dumps(ticket))
        collect={"ticket":ticket["ticket"]}
        self.assertEqual(self.bridge.call("studio_collect_disclosure",collect),{"status":"pending"})
        self.assertNotEqual(self.http("worktree-review/apply",args|{"confirmed":True})[0],200)
        self.assertEqual((self.root/"packages.py").read_bytes(),ORIGINAL)
        self.ok("disclosure/decide",collect|{"approved":True})
        release=self.bridge.call("studio_collect_disclosure",collect)
        self.assertIn("fixture mutable default",json.dumps(release["result"]))
        self.assertEqual(self.http("worktree-review/apply",args|{"confirmed":True},browser=False)[0],403)
        applied=self.ok("worktree-review/apply",args|{"confirmed":True})
        self.assertEqual(applied["state"],"applied")
        self.assertEqual(self.ok("worktree-review/apply",args|{"confirmed":True})["id"],applied["id"])
        self.assertEqual(self.git("rev-parse","HEAD"),head)
        self.assertEqual(self.git("ls-files","--stage","-z"),staged)
        self.assertEqual(self.git("diff","--cached","--name-only","-z"),b"")
        self.assertEqual(self.git("status","--porcelain","-z"),b" M packages.py\x00")
        self.assertEqual((self.root/"packages.py").read_bytes(),FIXED)
        self.assertEqual((self.root/"label.py").read_bytes(),HELPER)
        for rid in (ctx_id,rec_id):
            stale=self.ok("router/status",dict(folder=self.f,run_id=rid))
            self.assertTrue(stale["stale"]);self.assertIsNone(stale["result"])
        self.assertNotEqual(self.http("recommendations/select",sel_args)[0],200)
        self.assertNotIn("fixture mutable default",json.dumps(self.ok("memory/recall",recall)))
        self.assertEqual(next(x for x in self.ok("memory/list",{"folder":self.f}) if x["id"]==remembered["id"])["freshness"],"stale")

        outstanding=self.bridge.call("studio_session",{"folder":self.f,"session_id":start["id"]})["ticket"]
        self.ok("disclosure/decide",{"ticket":outstanding,"approved":True})
        self.stop(); self.start()  # disposable instance only: a prior ticket must not survive restart
        with self.assertRaises(ValueError):
            self.bridge.call("studio_collect_disclosure",{"ticket":outstanding})
        restored=self.ok("sessions/restore",dict(folder=self.f,session_id=cp["id"],
                         checkpoint_version=cp["version"],expected_version=cp["version"]))["restore"]
        self.assertEqual(restored["replayed"],0)
        self.assertFalse(restored["permissions_restored"]);self.assertFalse(restored["evidence_reused"])
        self.assertEqual(self.run_state(done["id"])["state"],"completed")
        self.assertEqual({r["id"] for r in self.jobs()},{ctx_id,rec_id})
        goals=self.ok("goals",{"folder":self.f})
        self.assertEqual({g["id"] for g in goals},{self.goal["id"],selected["goal"]["id"]})
        self.assertEqual(self.ok("goals",{"folder":self.g}),[])
        self.assertEqual(len(self.ok("history",{"folder":self.f,"goal":selected["goal"]["id"]})),1)
        self.assertEqual(self.http("sessions/get",dict(folder=self.g,session_id=cp["id"]))[0],400)

    def test_owner_edit_after_approval_never_overwritten_and_scope_cannot_expand(self):
        wt,args=self.review()
        linked=Path(wt["path"])
        (linked/"label.py").write_bytes(b"def label(): return 'out of scope'\n")
        self.assertNotEqual(self.http("worktree-review/apply",args|{"confirmed":True})[0],200)
        self.assertEqual(self.git("status","--porcelain","-z"),b"")
        (linked/"label.py").write_bytes(HELPER)
        r=self.ok("worktree-review/review",{"folder":self.f,"worktree":wt["id"]})
        args.update(review_id=r["id"],digest=r["digest"])
        self.ok("worktree-review/verify",args)
        self.ok("worktree-review/approve",args|{"confirmed":True})
        mine=b"# owner edit after exact approval\n"+ORIGINAL
        (self.root/"packages.py").write_bytes(mine)
        self.assertNotEqual(self.http("worktree-review/apply",args|{"confirmed":True})[0],200)
        self.assertEqual((self.root/"packages.py").read_bytes(),mine)
        self.assertEqual((self.root/"label.py").read_bytes(),HELPER)
        self.assertEqual(self.git("diff","--cached","--name-only","-z"),b"")

    def test_offline_no_paid_fallback_budget_preflight_and_cancel(self):
        unavailable=self.build("goal",False,["specialist_reader"],4646)
        unavailable=self.control(unavailable,"start")
        halted=self.ok("engine/step",{"folder":self.f,"run":unavailable["id"],"version":unavailable["version"]})
        self.assertEqual(halted["state"],"halted")
        self.assertEqual(halted["steps"][0]["state"],"ambiguous")
        self.assertEqual(halted["usage"]["unknown_attempts"],1)
        self.assertEqual(halted["usage"]["tokens"],4646)
        self.assertEqual(self.jobs(),[])
        too_small=self.build("goal",True,["specialist_reader"],4645)
        self.control(too_small,"start")
        stopped=self.wait(too_small["id"],{"halted"})
        self.assertEqual(stopped["stop_reason"],"max_tokens")
        self.assertEqual(stopped["usage"]["attempts"],0)
        manual=self.build("manual",False)
        cancelled=self.control(self.control(manual,"start"),"cancel")
        self.assertEqual(cancelled["state"],"cancelled")
        self.assertNotEqual(self.http("engine/control",dict(folder=self.f,run=manual["id"],
                            version=cancelled["version"],action="resume"))[0],200)
        self.stop();self.start()
        self.assertEqual(self.run_state(cancelled["id"])["state"],"cancelled")
        self.assertEqual(self.jobs(),[])
        self.assertEqual(self.git("status","--porcelain","-z"),b"")

    def test_expired_actual_queue_claim_settled_after_restart_not_replayed(self):
        # Fault injection into this one synthetic DB only: record a production
        # Router receipt and real queue claim, then expire that specific lease.
        run=self.control(self.build("goal",False,["specialist_reader"],4646),"start")
        self.stop()
        jobs=AuditQueue(self.db); engine=GoalEngine(self.ws)
        router=RouterService(self.ws,jobs)
        step=engine.claim(self.f,run["id"],run["version"],manual=True)
        self.assertIsNotNone(step)
        with patch("studio.qwen.models",return_value=[TAG]):
            receipt=router.local_submit(self.f,step["kind"],step["query"],TAG,step["request_id"])
        engine.link(self.f,run["id"],step["key"],step["request_id"],receipt["id"])
        job=jobs._claim("synthetic-worker-lease")
        self.assertEqual((job["id"],job["state"],job["attempts"]),(receipt["job_id"],"running",1))
        with closing(sqlite3.connect(self.db)) as cx,cx:
            self.assertEqual(cx.execute("""UPDATE studio_audit_jobs SET expires=0
                WHERE id=? AND folder=? AND state='running' AND owner='synthetic-worker-lease'""",
                (job["id"],self.f)).rowcount,1)
        self.start()
        halted=self.wait(run["id"],{"halted"})
        self.assertEqual(halted["steps"][0]["state"],"ambiguous")
        self.assertEqual((halted["usage"]["attempts"],halted["usage"]["unknown_attempts"]),(1,1))
        self.assertEqual(self.jobs()[0]["state"],"interrupted")
        self.assertEqual(len(self.jobs()),1)
        durable=AuditQueue(self.db).get(self.f,job["id"])
        self.assertEqual((durable["state"],durable["attempts"]),("interrupted",1))
        self.assertEqual(self.git("status","--porcelain","-z"),b"")


class StandaloneReleaseSmoke(unittest.TestCase):
    def test_cli_starts_from_studio_package_only_without_legacy_or_home_data(self):
        # Package + static UI only. -I excludes PYTHONPATH, user-site and cwd;
        # the source checkout is not on sys.path in the child. No real home DB,
        # PMAP directory, credentials, web browser or Ollama lookup is required.
        from studio import __file__ as package_file
        src=Path(package_file).resolve().parent
        with tempfile.TemporaryDirectory(prefix="studio-v1-standalone-") as tmp:
            base=Path(tmp).resolve()
            package=base/"standalone"/"studio"; (package/"web").mkdir(parents=True)
            for py in src.glob("*.py"):
                shutil.copyfile(py,package/py.name)
            for name in ("app.js","index.html","theme.css","mark.svg"):
                shutil.copyfile(src/"web"/name,package/"web"/name)
            work=base/"empty-working-directory";work.mkdir()
            env={k:v for k,v in os.environ.items() if k not in ("PYTHONPATH","PYTHONHOME","DEEPSEEK_API_KEY")}
            env.update(HOME=str(base),USERPROFILE=str(base),PYTHONNOUSERSITE="1")
            with socket.socket(socket.AF_INET,socket.SOCK_STREAM) as probe:
                probe.bind(("127.0.0.1",0))
                fresh_port=probe.getsockname()[1]
            # WorktreeStore correctly refuses to place its managed storage directly at HOME.
            args=["--port",str(fresh_port),"--no-browser","--db",str(base/"scratch"/"workspace.sqlite3")]
            launcher=("import sys,runpy; sys.path.insert(0,sys.argv.pop(1)); "
                      "runpy.run_module('studio',run_name='__main__')")
            proc=subprocess.Popen([sys.executable,"-I","-B","-u","-c",launcher,str(package.parent),*args],
                cwd=work,env=env,stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.PIPE,
                text=True,encoding="utf-8",errors="replace",creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
            try:
                first=queue.Queue(maxsize=1)
                def read_ready():first.put(proc.stdout.readline().strip())
                thread=threading.Thread(target=read_ready,daemon=True);thread.start()
                try:line=first.get(timeout=15)
                except queue.Empty:self.fail("Standalone Studio did not announce its isolated port")
                match=re.fullmatch(r"http://127\.0\.0\.1:(\d+)/",line)
                if match is None:
                    error=proc.stderr.read(700) if proc.poll() is not None else "Unexpected readiness message"
                    self.fail("Standalone Studio failed to start: "+error)
                port=int(match.group(1))
                self.assertEqual(port,fresh_port)
                def get(path):
                    conn=HTTPConnection("127.0.0.1",port,timeout=10)
                    try:
                        conn.request("GET",path); resp=conn.getresponse()
                        self.assertEqual(resp.status,200)
                        return resp.read()
                    finally:conn.close()
                self.assertEqual(json.loads(get("/api/health")),{"app":"intelligence-studio","root":str(package)})
                info=json.loads(get("/api/version"))
                self.assertEqual(info,{"app":"intelligence-studio","version":__version__,"workspace":"isolated"})
                self.assertIn(b"<html",get("/").lower())
                self.assertTrue(get("/app.js"))
                self.assertEqual(set(work.iterdir()),set())
                self.assertFalse((base/".intelligence-studio").exists())
                self.assertFalse((package.parent/"data").exists())
            finally:
                # The only process stopped here is the child we just spawned.
                if proc.poll() is None:proc.terminate()
                try:proc.wait(timeout=10)
                except subprocess.TimeoutExpired:proc.kill();proc.wait(timeout=5)
                proc.stdout.close();proc.stderr.close()


if __name__=="__main__":
    unittest.main()
