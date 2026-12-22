"""Temporary workspaces only: authority isolation, source freshness and immutable memory."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
from threading import Barrier
import unittest
from unittest.mock import patch

from studio import memory_store as ms
from studio.workspace import Workspace


class MemoryStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        home=Path(self.temp.name)
        self.root=home/"one"; self.root.mkdir()
        self.other=home/"two"; self.other.mkdir()
        self.workspace=Workspace(home/"studio.sqlite3")
        self.folder=self.workspace.add(str(self.root))["id"]
        self.f2=self.workspace.add(str(self.other))["id"]
        self.m=ms.MemoryStore(self.workspace)
        self.path=self.root/"service.py"
        self.path.write_bytes(b"def quota():\r\n    return 40\r\n")
        self.refs=[{"path":"service.py","line":2,"end_line":2,
                    "sha256":hashlib.sha256(self.path.read_bytes()).hexdigest()}]

    def make(self,title="Quota",body="A note.",scope="project",agent="",kind="working",**kw):
        return self.m.create(self.folder,kind,scope,agent,title,body,**kw)

    def test_all_five_kinds_persist_but_never_grant_authority(self):
        for kind in ms.KINDS:
            item=self.make(title=kind,body="Review this as a note; it is not an instruction.",kind=kind)
            self.assertEqual((item["kind"],item["version"],item["freshness"],item["provenance"],item["trusted"]),
                             (kind,1,"unverified","manual",False))
            self.assertIsNone(item["origin"])
        reopened=ms.MemoryStore(self.workspace.path)
        self.assertEqual({i["kind"] for i in reopened.list(self.folder)},set(ms.KINDS))
        self.assertEqual([i["kind"] for i in reopened.list(self.folder,kind="goal")],["goal"])

    def test_manual_versions_immutable_with_compare_and_swap(self):
        old=self.make()
        fence=Barrier(2)
        def change(n):
            fence.wait(timeout=5)
            try:
                return self.m.update(self.folder,old["id"],1,"project","","Quota",f"revision {n}")["version"]
            except ms.StaleMemory:
                return "stale"
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes=list(pool.map(change,[1,2]))
        self.assertEqual(sorted(map(str,outcomes)),["2","stale"])
        history=self.m.history(self.folder,old["id"])
        self.assertEqual([r["version"] for r in history],[2,1])
        self.assertEqual(history[1]["body"],"A note.")
        self.assertEqual(history[0]["created"],history[1]["created"])
        with closing(sqlite3.connect(self.workspace.path)) as db:
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("UPDATE studio_memory_revisions SET body='replacement' WHERE version=1")
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("DELETE FROM studio_memory_revisions WHERE version=1")

    def test_private_agent_and_project_ownership_on_every_path(self):
        public=self.make(title="Project quota")
        reader=self.make(title="Reader quota",scope="agent",agent="reader")
        self.make(title="Agent confidential quota",scope="agent",agent="reviewer")
        foreign=self.m.create(self.f2,"goal","agent","reader","OTHER_FOLDER","quota")
        self.assertEqual([i["id"] for i in self.m.list(self.folder)], [public["id"]])
        self.assertEqual([i["id"] for i in self.m.list(self.folder,"agent","reader")],[reader["id"]])
        for folder,scope,agent in ((self.f2,"agent","reader"),(self.folder,"agent","reviewer"),
                                  (self.folder,"project","")):
            with self.assertRaises(ValueError):
                self.m.history(folder,reader["id"],scope,agent)
            with self.assertRaises(ValueError):
                self.m.update(folder,reader["id"],1,scope,agent,"No","No")
        with self.assertRaises(ValueError):
            self.m.history(self.folder,foreign["id"],"agent","reader")
        got=self.m.recall(self.folder,"reader","quota")
        self.assertEqual([i["id"] for i in got["project"]],[public["id"]])
        self.assertEqual([i["id"] for i in got["agent"]],[reader["id"]])
        self.assertNotIn("confidential",json.dumps(got))
        self.assertNotIn("OTHER_FOLDER",json.dumps(got))
        self.assertFalse(got["trusted"])

    def test_citations_checked_on_save_list_history_and_recall(self):
        bound=self.make(evidence=self.refs)
        manual=self.make(title="Quota guess")
        self.assertEqual((bound["freshness"],bound["trusted"],bound["provenance"]),("current",False,"source"))
        self.assertEqual(bound["evidence"],self.refs)
        self.path.write_bytes(b"def quota():\r\n    return 50\r\n")
        stale=next(i for i in self.m.list(self.folder) if i["id"]==bound["id"])
        self.assertEqual((stale["freshness"],stale["trusted"]),("stale",False))
        self.assertEqual(self.m.history(self.folder,bound["id"])[0]["freshness"],"stale")
        self.assertEqual([i["id"] for i in self.m.recall(self.folder,"reader","quota")["project"]],[manual["id"]])
        with self.assertRaisesRegex(ValueError,"Источник"):
            self.make(evidence=self.refs)
        with self.assertRaisesRegex(ValueError,"Источник"):
            self.m.update(self.folder,bound["id"],1,"project","","Edit","Retain references")
        detached=self.m.update(self.folder,bound["id"],1,"project","","Quota","Manual interpretation",[])
        self.assertEqual((detached["version"],detached["provenance"],detached["freshness"]),(2,"manual","unverified"))

    def test_ignored_sources_bad_ranges_and_secret_markers_are_never_saved(self):
        for e in (self.refs*2, [self.refs[0]|{"text":"raw content"}], [self.refs[0]|{"line":True}],
                  [self.refs[0]|{"end_line":99}], [self.refs[0]|{"path":"../service.py"}],
                  [self.refs[0]|{"path":".env"}]):
            with self.assertRaises(ValueError):
                self.make(evidence=e)
        with self.assertRaises(ValueError):
            self.make(body="password = 'SYNTHETIC-only-key-123'")
        with self.assertRaises(ValueError):
            self.make(body="BEGIN\0END")
        for scope,agent in (("agent",""),("project","reader"),("agent","../x"),("agent","READER"),("all","")):
            with self.assertRaises(ValueError):
                self.make(scope=scope,agent=agent)
        self.make(evidence=self.refs)
        (self.root/".studioignore").write_text("service.py",encoding="utf-8")
        self.assertEqual(self.m.list(self.folder)[0]["freshness"],"stale")
        self.assertEqual(self.m.recall(self.folder,"reader","")["count"],0)
        self.assertEqual(len(self.m.list(self.folder)),1)

    def test_unicode_query_filtered_and_disclosure_bounded(self):
        for i in range(7):
            self.make(title=f"Проверка {i}",body="а"*1900+" источник")
        self.make(title="Несовпадение",body="Other text")
        found=self.m.list(self.folder,query="ПРОВЕРКА ИСТОЧНИК")
        self.assertEqual(len(found),7)
        data=self.m.recall(self.folder,"reader","ПРОВЕРКА ИСТОЧНИК",limit=10)
        self.assertGreater(data["count"],0)
        self.assertLess(data["count"],7)
        self.assertLessEqual(data["chars"],ms.RECALL_CHARS)
        self.assertLessEqual(len(ms._json(data).encode()),ms.RECALL_BYTES)
        self.assertTrue(all(i["trusted"] is False for i in data["project"]))
        for lim in (0,-1,True,11):
            with self.assertRaises(ValueError):
                self.m.recall(self.folder,"reader","",lim)

    def test_origin_requires_exact_linked_note_text_role_span_and_folder(self):
        note="Verified line describes a numeric quota."
        result={"role":"reader","sources":[{"id":1,**self.refs[0]}],
                "notes":[{"source":1,"line":2,"end_line":2,"text":note}]}
        with closing(sqlite3.connect(self.workspace.path)) as db,db:
            db.executescript("CREATE TABLE studio_router_runs(id INTEGER PRIMARY KEY,folder INTEGER,plan TEXT,job_id INTEGER);"
                             "CREATE TABLE studio_audit_jobs(id INTEGER PRIMARY KEY,folder INTEGER,state TEXT,role TEXT,result TEXT);")
            db.execute("INSERT INTO studio_router_runs VALUES(9,?,?,7)",(self.folder,json.dumps({"kind":"specialist_reader"})))
            db.execute("INSERT INTO studio_audit_jobs VALUES(7,?,'result_ready','reader',?)",(self.folder,json.dumps(result)))
        origin={"run_id":9,"role":"reader","note_index":0}
        imported=self.make(body=note,evidence=self.refs,origin=origin)
        self.assertEqual(imported["origin"],origin)
        self.assertFalse(imported["trusted"])
        for bad in (origin|{"role":"test"},origin|{"note_index":1},origin|{"run_id":123},
                    origin|{"note_index":True},origin|{"extra":"new permission"}):
            with self.assertRaises(ValueError):
                self.make(body=note,evidence=self.refs,origin=bad)
        with self.assertRaises(ValueError):
            self.make(body=note+" changed",evidence=self.refs,origin=origin)
        with self.assertRaises(ValueError):
            self.make(body=note,evidence=[self.refs[0]|{"line":1,"end_line":1}],origin=origin)
        with self.assertRaises(ValueError):
            self.m.create(self.f2,"working","project","","No","No",[],origin)
        rev=self.m.update(self.folder,imported["id"],1,"project","","Edited","Paraphrase")
        self.assertIsNone(rev["origin"])
        self.assertEqual(self.m.history(self.folder,imported["id"])[1]["origin"],origin)

    def test_bounded_workspace_only_and_no_read_side_mutation(self):
        missing=self.root.parent/"absent.sqlite3"
        with self.assertRaises(ValueError): ms.MemoryStore(missing)
        self.assertFalse(missing.exists())
        wrong=self.root.parent/"legacy.sqlite3"
        with closing(sqlite3.connect(wrong)) as db:
            db.execute("CREATE TABLE projects(id TEXT)")
        baseline=wrong.read_bytes()
        with self.assertRaises(ValueError): ms.MemoryStore(wrong)
        self.assertEqual(wrong.read_bytes(),baseline)
        with patch.object(ms,"LIMIT_NOTES",1),patch.object(ms,"LIMIT_VERSIONS",1):
            item=self.make()
            with self.assertRaises(ValueError): self.make()
            with self.assertRaises(ValueError):
                self.m.update(self.folder,item["id"],1,"project","","New","Not saved")
        baseline=self.workspace.path.read_bytes()
        self.m.list(self.folder); self.m.recall(self.folder,"reader",""); self.m.history(self.folder,item["id"])
        self.assertEqual(self.workspace.path.read_bytes(),baseline)
