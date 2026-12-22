"""Temporary Studio databases only. Loopback boot binds an ephemeral port; no worker/server loop or model runs."""
from contextlib import closing, redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest

from studio import backup as b
from studio.server import make_server
from studio.workspace import Workspace


class StudioBackupTest(unittest.TestCase):
    def setUp(self):
        t=tempfile.TemporaryDirectory();self.addCleanup(t.cleanup)
        self.top=Path(t.name);self.db=self.top/"original.sqlite3";self.src=Workspace(self.db)
        self.folder=self.top/"registered-project";self.folder.mkdir()
        (self.folder/"private-fixture.txt").write_text("do not collect external files",encoding="utf-8")
        self.f=self.src.add(str(self.folder))["id"];self.goal=self.src.save(self.f,"fixture goal","next step")
        self.bundle=self.top/"backup";self.dest=self.top/"isolated"

    def full(self):
        with make_server(self.src,0):pass

    def snapshot(self):
        return b.create_backup(self.db,self.bundle)

    def test_roundtrip_manifest_privacy_original_bytes_and_restart(self):
        self.full();old=self.db.read_bytes();m=self.snapshot()
        self.assertEqual(self.db.read_bytes(),old);self.assertEqual(m,b.verify_backup(self.bundle))
        self.assertEqual({p.name for p in self.bundle.iterdir()},{b.DB,b.MANIFEST})
        manifest=(self.bundle/b.MANIFEST).read_text(encoding="utf-8")
        for private in (str(self.top),"fixture goal","private-fixture","next step"):
            self.assertNotIn(private,manifest)
        r=b.restore_backup(self.bundle,self.dest);self.assertEqual(r["restore"],"inert")
        copy=Workspace(self.dest/b.DB);self.assertEqual(copy.history(self.f,self.goal["id"]),self.src.history(self.f,self.goal["id"]))
        with make_server(copy,0) as server:
            self.assertIsNone(server.audit_jobs.run_next(lambda *_:self.fail("Unexpected queued job")))
        self.assertEqual(self.db.read_bytes(),old);self.assertEqual(m,b.verify_backup(self.bundle))
        self.assertFalse((self.dest/"registered-project").exists())

    def seed_operations(self):
        self.full();a=self.f;g=self.goal["id"]
        with closing(sqlite3.connect(self.db)) as cx,cx:
            for n,state in enumerate(("queued","running","result_ready","cancelled"),1):
                cx.execute("""INSERT INTO studio_audit_jobs(id,folder,query,model,request_id,state,role,owner,expires,created,updated)
                  VALUES(?,?,?,?,?,?,?,?,?,'now','now')""",(n,a,"private-fixture-query","qwen3:4b","test"+str(n),state,
                    "evolution" if n==1 else "reader","owner-token" if n==2 else None,123 if n==2 else None))
            cx.execute("""INSERT INTO studio_router_runs(folder,request_id,plan,payload_hash,state,job_id,claim,expires,created,updated)
                    VALUES(?,'original-request','{}','hash','running',2,'claim-token',123,'now','now')""",(a,))
            for run in (1,2):
                cx.execute("""INSERT INTO studio_goal_plans(id,folder,goal,goal_version,mode,auto,budget,state,version,review_key,created,updated)
                    VALUES(?,?,?,1,'persistent',1,'{}','active',1,'prior-join-approval',1,1)""",(run,a,g))
            cx.execute("""INSERT INTO studio_goal_steps(run,ordinal,key,kind,query,model,depends,state,request_id,
                       reserved_tokens,review_ok) VALUES(2,0,'read','specialist_reader','fixture','qwen3:4b','[]',
                       'reserved','original-step-id',125,1)""")
            cx.execute("""INSERT INTO studio_pmap_snapshots(folder,project_id,created,fingerprint,payload_hash,payload_bytes,payload)
                        VALUES(?,'legacy','now','fingerprint','hash',4,?)""",(a,b"keep"))
            for n,state in enumerate(("ready","creating"),1):
                cx.execute("""INSERT INTO studio_worktrees(id,folder,state,root,path,base_head,fingerprint,scope,root_identity,created,updated)
                           VALUES(?,?,?,?,?,'base','hash','[]','identity','now','now')""",(n,a,state,str(self.folder),'prior-worktree-'+str(n)))
                cx.execute("""INSERT INTO studio_worktree_reviews(folder,worktree,version,digest,binding,state,checks,created,updated,writer)
                       VALUES(?,?,1,?,'{}',?,'{}',1,1,'writer-token')""",(a,n,"digest"+str(n),"approved" if n==1 else "applying"))
            cx.execute("""INSERT INTO studio_evo_feedback(folder,role,run_id,job_id,rating,report_hash,model,profile_revision,profile_variant,created)
                    VALUES(?,'reader',1,3,'useful','hash','qwen3:4b',0,'baseline','now')""",(a,))
            cx.execute("""INSERT INTO studio_evo_candidates(id,folder,role,variant,base_revision,feedback_ids,state,version,created,updated)
                       VALUES(1,?,'reader','compact',0,'[1]','activated',2,'now','now')""",(a,))
            cx.execute("""INSERT INTO studio_evo_candidates(id,folder,role,variant,base_revision,feedback_ids,state,version,model,job_id,created,updated)
                       VALUES(2,?,'summary','compact',0,'[1]','queued',2,'qwen3:4b',1,'now','now')""",(a,))
            cx.execute("""INSERT INTO studio_evo_revisions(folder,role,revision,variant,candidate_id,model,model_digest,
                policy_digest,benchmark_hash,evaluator_version,action,previous_revision,created)
                VALUES(?,'reader',1,'compact',1,'qwen3:4b','model','policy','hash','old','activate',0,'now')""",(a,))

    def test_restored_actions_disarmed_budgets_and_history_preserved(self):
        self.seed_operations();old=self.db.read_bytes();self.snapshot()
        manifest=b.verify_backup(self.bundle)
        archive=(self.bundle/b.DB).read_bytes()
        for value in (b"owner-token",b"claim-token",b"writer-token"):self.assertNotIn(value,archive)
        result=b.restore_backup(self.bundle,self.dest)
        self.assertEqual(self.db.read_bytes(),old);self.assertEqual(b.verify_backup(self.bundle),manifest)
        self.assertEqual(result["reset"]["profiles_reset"],1)
        with closing(sqlite3.connect(self.dest/b.DB)) as cx:
            def rows(sql):return cx.execute(sql).fetchall()
            self.assertEqual(rows("SELECT state,owner,expires FROM studio_audit_jobs ORDER BY id"),
                             [(s,None,None) for s in ("interrupted","interrupted","result_ready","cancelled")])
            self.assertEqual(rows("SELECT state,claim,expires FROM studio_router_runs"),[("interrupted",None,None)])
            self.assertEqual(rows("SELECT state,review_key FROM studio_goal_plans ORDER BY id"),[("paused",None),("halted",None)])
            self.assertEqual(rows("SELECT state,reserved_tokens,charged_tokens,review_ok FROM studio_goal_steps"),[("ambiguous",125,125,0)])
            self.assertEqual(rows("SELECT state FROM studio_worktrees ORDER BY id"),[("failed",),("failed",)])
            self.assertEqual(rows("SELECT state,writer FROM studio_worktree_reviews"),[("interrupted",None)]*2)
            self.assertEqual(rows("SELECT state FROM studio_evo_candidates ORDER BY id"),[("activated",),("interrupted",)])
            self.assertEqual(rows("SELECT revision,variant,action FROM studio_evo_revisions ORDER BY revision"),
                             [(1,"compact","activate"),(2,"baseline","restore")])
            self.assertEqual(rows("SELECT rating FROM studio_evo_feedback"),[("useful",)])
            self.assertEqual(rows("SELECT payload FROM studio_pmap_snapshots"),[(b"keep",)])
            self.assertEqual(rows("PRAGMA integrity_check"),[("ok",)])
            with self.assertRaises(sqlite3.IntegrityError):
                cx.execute("UPDATE studio_worktrees SET state='ready' WHERE id=1")
        with make_server(Workspace(self.dest/b.DB),0) as server:
            self.assertIsNone(server.audit_jobs.run_next(lambda *_:self.fail("Restored action replayed")))

    def test_wal_consistent_latest_committed_not_uncommitted_and_offline(self):
        with closing(sqlite3.connect(self.db,isolation_level=None)) as live:
            self.assertEqual(live.execute("PRAGMA journal_mode=WAL").fetchone()[0],"wal")
            live.execute("PRAGMA wal_autocheckpoint=0")
            live.execute("INSERT INTO folders(root,name) VALUES('committed','first')")
            live.execute("BEGIN IMMEDIATE");live.execute("INSERT INTO folders(root,name) VALUES('not-committed','second')")
            before=self.db.read_bytes();self.snapshot()
            self.assertEqual(self.db.read_bytes(),before)
            with closing(sqlite3.connect((self.bundle/b.DB).as_uri()+"?mode=ro&immutable=1",uri=True)) as cx:
                vals={r[0] for r in cx.execute("SELECT root FROM folders")}
            self.assertIn("committed",vals);self.assertNotIn("not-committed",vals);live.rollback()
        self.assertFalse(Path(str(self.db)+"-wal").exists())
        before=self.db.read_bytes();b.create_backup(self.db,self.top/"cold-wal")
        self.assertEqual(self.db.read_bytes(),before);self.assertFalse(Path(str(self.db)+"-shm").exists())

    def test_checksum_manifest_corruption_and_missing_parts_do_not_restore(self):
        self.snapshot();manifest=self.bundle/b.MANIFEST;raw=manifest.read_bytes()
        manifest.write_text('{"format":"unexpected"}',encoding="utf-8")
        with self.assertRaises(b.BackupError):b.restore_backup(self.bundle,self.dest)
        self.assertFalse(self.dest.exists());manifest.write_bytes(raw)
        flag=self.bundle/"extra";flag.write_text("extra",encoding="utf-8")
        with self.assertRaises(b.BackupError):b.verify_backup(self.bundle)
        flag.unlink()
        p=self.bundle/b.DB;d=bytearray(p.read_bytes());d[-1]^=1;p.write_bytes(d)
        with self.assertRaises(b.BackupError):b.verify_backup(self.bundle)
        with self.assertRaises(b.BackupError):b.restore_backup(self.bundle,self.dest)
        self.assertFalse(self.dest.exists())

    def test_never_overwrite_live_existing_backup_or_restored_target(self):
        self.snapshot();orig=self.db.read_bytes()
        for p in (self.top,self.db,self.bundle,self.bundle/"sub",Path("relative"),self.top/"bad"/".." /"new"):
            with self.subTest(p=str(p)),self.assertRaises((b.BackupError,OSError)):b.restore_backup(self.bundle,p)
        with self.assertRaises(b.BackupError):self.snapshot()
        b.restore_backup(self.bundle,self.dest);sentinel=self.dest/"owner.txt";sentinel.write_text("keep",encoding="utf-8")
        with self.assertRaises(b.BackupError):b.restore_backup(self.bundle,self.dest)
        self.assertEqual(sentinel.read_text(encoding="utf-8"),"keep");self.assertEqual(self.db.read_bytes(),orig)

    def test_nonstudio_or_unrecognized_schema_and_wrong_checksum(self):
        other=self.top/"other.sqlite3"
        with closing(sqlite3.connect(other)) as cx,cx:cx.execute("CREATE TABLE unrelated(a INTEGER)")
        with self.assertRaises(b.BackupError):b.create_backup(other,self.bundle)
        self.assertFalse((self.bundle/b.MANIFEST).exists())
        with closing(sqlite3.connect(self.db)) as cx,cx:
            cx.execute("CREATE INDEX extra_on_goals ON goals(title)")
        with self.assertRaises(b.BackupError):b.create_backup(self.db,self.top/"unrecognized")

    def test_links_and_sidecars_refused(self):
        self.snapshot()
        alias=self.top/"db-link"
        try:os.link(self.db,alias)
        except OSError:self.skipTest("Hard links not available in this test filesystem")
        try:
            with self.assertRaises(b.BackupError):b.create_backup(alias,self.top/"x")
        finally:alias.unlink()
        wal=self.bundle/(b.DB+"-wal");wal.write_bytes(b"fixture")
        with self.assertRaises(b.BackupError):b.verify_backup(self.bundle)
        self.assertFalse((self.dest/b.DB).exists())

    def test_cli_no_row_content_on_success_or_failure(self):
        out,err=io.StringIO(),io.StringIO()
        with redirect_stdout(out),redirect_stderr(err):
            self.assertEqual(b.main(["create","--source",str(self.db),"--out",str(self.bundle)]),0)
            self.assertEqual(b.main(["verify","--backup",str(self.bundle)]),0)
            self.assertEqual(b.main(["restore","--backup",str(self.bundle),"--into",str(self.dest)]),0)
            self.assertEqual(b.main(["restore","--backup",str(self.bundle),"--into",str(self.dest)]),2)
        text=out.getvalue()+err.getvalue();self.assertNotIn(str(self.top),text)
        self.assertNotIn("fixture goal",text);self.assertNotIn("next step",text)


if __name__=="__main__":unittest.main()
