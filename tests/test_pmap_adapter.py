"""Scoped, read-only Studio adapter acceptance tests against temporary PMAP ledgers only."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from core import Store
from studio import pmap_adapter as adapter
from studio.pmap_adapter import PmapAdapter


class AdapterTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        home = Path(self.temp.name)
        self.root, self.other = home / "repo", home / "repo-copy"
        for path in (self.root, self.other):
            path.mkdir()
        self.db = home / "sample #1.sqlite3"
        self.store = Store(self.db)
        self.p = self.store.create_project("One", str(self.root))["id"]
        self.p2 = self.store.create_project("Other", str(self.other))["id"]
        self.n = self.store.create_node(self.p, "task", "Task", body="body", criteria="check",
                                        scope="src", owner="tester", evidence="unit")["id"]
        self.child = self.store.create_node(self.p, "goal", "Child", parent=self.n)["id"]
        self.foreign = self.store.create_node(self.p2, "task", "OTHER-PROJECT-CONTENT")["id"]
        self.marker = "HIDDEN-SYNTHETIC-DEMO"
        with self.store.connect() as cx:
            cx.execute("INSERT INTO edges VALUES(?,?,?)", (self.p, self.n, self.child))
            cx.execute("UPDATE projects SET runner=? WHERE id=?", (self.marker, self.p))
            cx.execute("UPDATE nodes SET worktree=?,check_project=? WHERE id=?",
                       (self.marker, self.marker, self.n))
            cx.execute("INSERT INTO runs(id,project,node,command,cwd,status,code,output,fingerprint,"
                       "created,finished,contract) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                       ("r1", self.p, self.n, self.marker, self.marker, "passed", 0,
                        self.marker, "fingerprint", "t1", "t2", self.marker))
            self.store.event(cx, self.p, self.n, "fixture", {"private": self.marker})
        self.view = PmapAdapter(self.db)

    def test_exact_field_allowlists_and_project_scope(self):
        projects = self.view.projects()
        self.assertEqual({p["id"] for p in projects}, {self.p, self.p2})
        for row in projects:
            self.assertEqual(set(row), {"id", "name", "path", "created"})
        s = self.view.snapshot(self.p, self.root / ".." / self.root.name)
        self.assertEqual(s["project"], next(p for p in projects if p["id"] == self.p))
        self.assertEqual(s["counts"], {"nodes": 2, "edges": 1, "events": 4, "runs": 1})
        self.assertFalse(any(s["truncated"].values()))
        self.assertEqual(set(s["nodes"][0]), {"id","kind","title","body","criteria","evidence",
                                              "status","parent","scope","owner","version","created","updated"})
        self.assertEqual(next(n for n in s["nodes"] if n["id"] == self.child)["parent"], self.n)
        self.assertEqual(s["edges"], [{"source": self.n, "target": self.child}])
        self.assertEqual(set(s["events"][0]), {"seq", "node", "kind", "created"})
        self.assertEqual(set(s["runs"][0]), {"id","node","status","code","fingerprint","created","finished"})
        self.assertEqual(s["runs"][0]["fingerprint"], "fingerprint")
        self.assertEqual(s["events"][0]["kind"], "fixture")
        for marker in (self.marker, self.foreign, "OTHER-PROJECT-CONTENT"):
            self.assertNotIn(marker, json.dumps([s, projects]))

    def test_dormant_wal_database_bytes_and_files_unchanged(self):
        def contents():
            return {p.name: p.read_bytes() for p in self.db.parent.glob(self.db.name + "*")}
        before = contents()
        self.assertEqual(set(before), {self.db.name})
        self.view.projects()
        self.view.snapshot(self.p, self.root)
        self.assertEqual(before, contents())

    def test_mismatch_unknown_id_and_relative_path_return_no_data(self):
        for project, root in ((self.p, self.other), (self.p2, self.root),
                              ("missing", self.root), (self.p, Path("repo"))):
            with self.assertRaises(ValueError) as err:
                self.view.snapshot(project, root)
            self.assertNotIn(self.marker, str(err.exception))
            self.assertNotIn(str(root), str(err.exception))

    def test_bad_links_do_not_reveal_cross_project_identifiers(self):
        with self.store.connect() as db:
            db.execute("UPDATE nodes SET parent=? WHERE id=?", (self.foreign, self.n))
            db.execute("INSERT INTO edges VALUES(?,?,?)", (self.p, self.n, self.foreign))
            self.store.event(db, self.p, self.foreign, "oldref", {})
            db.execute("INSERT INTO runs(id,project,node,command,cwd,status,fingerprint,created) "
                       "VALUES(?,?,?,'','','finished','HIDDEN-SYNTHETIC-DEMO','t3')",
                       ("foreign-ref-run", self.p, self.foreign))
        result = self.view.snapshot(self.p, self.root)
        self.assertNotIn(self.foreign, json.dumps(result))
        self.assertNotIn("foreign-ref-run", json.dumps(result))
        self.assertNotIn(self.marker, json.dumps(result))
        self.assertEqual(result["counts"]["edges"], 1)
        self.assertEqual(result["counts"]["runs"], 1)
        self.assertIsNone(next(n for n in result["nodes"] if n["id"] == self.n)["parent"])

    def test_counts_survive_row_limits_and_utf8_json_limit(self):
        with self.store.connect() as db:
            db.executemany("INSERT INTO nodes(id,project,kind,title,body,created,updated) "
                           "VALUES(?,?,'task','demo',?,'z','z')",
                           ((f"row-{i}", self.p, "ёж" * 1500) for i in range(310)))
        s = self.view.snapshot(self.p, self.root)
        self.assertEqual(s["counts"]["nodes"], 312)
        self.assertEqual(len(s["nodes"]), 300)
        self.assertTrue(s["truncated"]["nodes"])
        with patch.object(adapter, "MAX_BYTES", 24000):
            s = self.view.snapshot(self.p, self.root)
        self.assertLess(len(s["nodes"]), 10)
        self.assertEqual(s["counts"]["nodes"], 312)
        self.assertTrue(s["truncated"]["nodes"])
        self.assertLessEqual(len(json.dumps(s, ensure_ascii=False).encode()), 24000)

    def test_consistent_snapshot_includes_committed_wal_not_later_write(self):
        # A writer stays active so the fixture has real WAL data when the read starts.
        with closing(sqlite3.connect(self.db)) as writer:
            writer.execute("UPDATE projects SET name='WAL-committed' WHERE id=?", (self.p,))
            writer.commit()
            original_size = adapter._size
            wrote = []
            def change_after_count(value):
                if not wrote:
                    writer.execute("INSERT INTO nodes(id,project,kind,title,created,updated) "
                                   "VALUES('later',?,'task','Later','z','z')", (self.p,))
                    writer.commit()
                    wrote.append(True)
                return original_size(value)
            with patch.object(adapter, "_size", side_effect=change_after_count):
                snap = self.view.snapshot(self.p, self.root)
            self.assertTrue(wrote)
            self.assertEqual(snap["project"]["name"], "WAL-committed")
            self.assertEqual(snap["counts"]["nodes"], len(snap["nodes"]))
            self.assertNotIn("later", [r["id"] for r in snap["nodes"]])
            self.assertIn("later", [r["id"] for r in self.view.snapshot(self.p, self.root)["nodes"]])

    def test_no_creation_migration_or_raw_database_errors(self):
        home = self.db.parent
        missing = home / "missing.sqlite3"
        corrupt = home / "corrupt.sqlite3"
        corrupt.write_bytes(self.marker.encode())
        old = home / "old.sqlite3"
        with closing(sqlite3.connect(old)) as db:
            db.execute("CREATE TABLE projects(id TEXT)")
        for path in (missing, corrupt, old):
            for call in (lambda v: v.projects(), lambda v: v.snapshot(self.p, self.root)):
                with self.assertRaises(ValueError) as err:
                    call(PmapAdapter(path))
                self.assertNotIn(self.marker, str(err.exception))
                self.assertNotIn(str(home), str(err.exception))
        self.assertFalse(missing.exists())
        with closing(sqlite3.connect(old)) as db:
            self.assertEqual(list(db.execute("SELECT name FROM sqlite_schema WHERE type='table'")),
                             [("projects",)])
        # Missing optional columns in pre-migration legacy are not installed.
        with self.store.connect() as db:
            db.execute("ALTER TABLE runs DROP COLUMN contract")
            db.execute("ALTER TABLE nodes DROP COLUMN check_project")
        before = self.db.read_bytes()
        self.assertEqual(self.view.snapshot(self.p, self.root)["counts"]["nodes"], 2)
        self.assertEqual(self.db.read_bytes(), before)

    def test_unpaired_wal_and_rollback_journal_fail_closed(self):
        for suffix in ("-wal", "-shm", "-journal"):
            junk = self.db.with_name(self.db.name + suffix)
            junk.write_bytes(b"fixture")
            with self.assertRaisesRegex(ValueError, "journal"):
                self.view.snapshot(self.p, self.root)
            self.assertEqual(junk.read_bytes(), b"fixture")
            junk.unlink()
