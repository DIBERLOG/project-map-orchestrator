"""Disposable Git fixtures only; no provider, project tests, hooks or publication."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import os
from contextlib import closing
import sqlite3
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from studio import worktree_review as wr
from studio.worktree_store import WorktreeStore
from studio.workspace import Workspace


class WorktreeReviewTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name).resolve()
        self.root = base/"fixture"
        self.root.mkdir()
        self.hooks = base/"empty-hooks"
        self.hooks.mkdir()
        self.ws = Workspace(base/"test.sqlite3")
        self.folder = self.ws.add(str(self.root))["id"]
        self.git("init", "-q")
        (self.root/"first.py").write_bytes(b"VALUE = 1\n")
        (self.root/"second.py").write_bytes(b"OTHER = 2\n")
        (self.root/".gitignore").write_bytes(b"generated/\n")
        self.git("add","--","first.py","second.py",".gitignore")
        self.git("commit","-qm","fixture")
        self.store = WorktreeStore(self.ws)
        self.s = wr.WorktreeReview(self.ws, self.store)
        self.work = self.store.create(self.folder,["first.py"])
        self.tree = Path(self.work["path"])
        self.w = self.work["id"]
        self.edited = self.tree/"first.py"
        self.edited.write_bytes(b"VALUE = 1234\n")
        self.scope = (self.folder,self.w)

    def git(self, *args, cwd=None):
        env = {k:v for k,v in os.environ.items() if not k.upper().startswith("GIT_")}
        env.update(GIT_CONFIG_GLOBAL=os.devnull,GIT_CONFIG_NOSYSTEM="1",GIT_TERMINAL_PROMPT="0")
        return subprocess.check_output(["git","-C", str(cwd or self.root),"-c","core.autocrlf=false",
                   "-c","core.hooksPath="+str(self.hooks),"-c","core.fsmonitor=false",
                   "-c","user.name=Studio fixture","-c","user.email=local@example.invalid",*args],
                   stderr=subprocess.PIPE,timeout=15,env=env)

    def reviewed(self):
        r = self.s.review(*self.scope)
        return r, (*self.scope, r["id"], r["digest"])

    def approved(self):
        r, args = self.reviewed()
        self.s.verify(*args)
        self.s.approve(*args,confirmed=True)
        return r, args

    def test_exact_verified_once_with_no_staging_commit_or_raw_history(self):
        head = self.git("rev-parse","HEAD")
        r,args = self.reviewed()
        self.assertIn("+VALUE = 1234",r["diff"])
        self.assertNotIn("diff",self.s.get(*args[:3]))
        self.assertNotIn("VALUE = 1234",str(self.s.list(*self.scope)))
        with self.assertRaises(ValueError):
            self.s.apply(*args,confirmed=True)
        with self.assertRaises(ValueError):
            self.s.approve(*args,confirmed=True)
        checked=self.s.verify(*args)
        self.assertIn("python_ast",checked["checks"])
        self.assertIn("git_apply_check",checked["checks"])
        with self.assertRaises(ValueError):
            self.s.approve(*args,confirmed=1)
        self.s.approve(*args,confirmed=True)
        with self.assertRaises(ValueError):
            self.s.apply(*args,confirmed=False)
        with ThreadPoolExecutor(max_workers=2) as pool:
            result = list(pool.map(lambda _: self.s.apply(*args,confirmed=True)["state"], range(2)))
        self.assertEqual(result,["applied","applied"])
        self.assertEqual((self.root/"first.py").read_bytes(), self.edited.read_bytes())
        self.assertEqual(self.git("rev-parse","HEAD"),head)
        self.assertEqual(self.git("diff","--cached","--name-only"),b"")
        self.assertEqual((self.root/"second.py").read_bytes(),b"OTHER = 2\n")

    def test_scope_and_nonregular_and_sensitive_content(self):
        (self.tree/"second.py").write_bytes(b"OTHER = 3\n")
        with self.assertRaises(ValueError):
            self.s.review(*self.scope)
        (self.tree/"second.py").write_bytes(b"OTHER = 2\n")
        (self.tree/"generated").mkdir()
        ignored = self.tree/"generated"/"new.txt"
        ignored.write_bytes(b"fixture")
        with self.assertRaises(ValueError):
            self.s.review(*self.scope)
        ignored.unlink()
        for raw in (b"\x00\xff",b"API_KEY = 'synthetic-only-canary'\n"):
            self.edited.write_bytes(raw)
            with self.assertRaises(ValueError):
                self.s.review(*self.scope)
        self.edited.unlink()
        with self.assertRaises(ValueError):
            self.s.review(*self.scope)
        os.link(self.tree/"second.py",self.edited)
        with self.assertRaises(ValueError):
            self.s.review(*self.scope)
        self.assertEqual(self.git("status","--porcelain"),b"")

    def test_syntax_failure_no_execution_no_approval(self):
        self.edited.write_bytes(b"def broken(:\n")
        r,args = self.reviewed()
        with self.assertRaises(ValueError):
            self.s.verify(*args)
        self.assertEqual(self.s.get(*args[:3])["state"],"failed")
        with self.assertRaises(ValueError):
            self.s.approve(*args,confirmed=True)
        self.assertEqual(self.git("status","--porcelain"),b"")

    def test_stale_diff_or_base_refuses_without_overwrite(self):
        _,args=self.approved()
        self.edited.write_bytes(b"VALUE = 77\n")
        with self.assertRaises(ValueError):
            self.s.apply(*args,confirmed=True)
        self.edited.write_bytes(b"VALUE = 1234\n")
        with self.assertRaises(ValueError):
            self.s.apply(*args,confirmed=True)
        _,args=self.approved()
        (self.root/"second.py").write_bytes(b"OWNER = 99\n")
        with self.assertRaises(ValueError):
            self.s.apply(*args,confirmed=True)
        self.assertEqual((self.root/"first.py").read_bytes(),b"VALUE = 1\n")
        self.assertEqual((self.root/"second.py").read_bytes(),b"OWNER = 99\n")
        self.git("add","--","second.py")
        self.git("commit","-qm","new fixture base")
        with self.assertRaises(ValueError):
            self.s.review(*self.scope)

    def test_index_only_state_and_other_folder_rejected(self):
        self.git("add","--","first.py",cwd=self.tree)
        with self.assertRaises(ValueError):
            self.s.review(*self.scope)
        with self.assertRaises(ValueError):
            self.s.review(self.folder+1,self.w)
        self.assertEqual(self.git("status","--porcelain"),b"")

    def test_approval_scope_ttl_and_supersession(self):
        _,old=self.approved()
        r,args=self.reviewed()
        with self.assertRaises(ValueError):
            self.s.apply(*old,confirmed=True)
        with self.assertRaises(ValueError):
            self.s.verify(*args[:3],old[-1])
        self.s.verify(*args)
        self.s.approve(*args,confirmed=True)
        other = wr.WorktreeReview(self.ws,self.store)
        with self.assertRaises(ValueError):
            other.apply(*args,confirmed=True)
        with patch("studio.worktree_review.APPROVAL_SECONDS", 0):
            r,args=self.reviewed()
            self.s.verify(*args)
            self.s.approve(*args,confirmed=True)
        with self.assertRaises(ValueError):
            self.s.apply(*args,confirmed=True)
        self.assertEqual(self.git("status","--porcelain"),b"")

    def test_uncertain_write_stops_no_rollback_or_replay(self):
        _,args=self.approved()
        real=wr._git
        def unconfirmed(root,*argv,**kw):
            value=real(root,*argv,**kw)
            if argv==("apply","--whitespace=nowarn","-"):
                raise ValueError("fixture lost receipt")
            return value
        with patch("studio.worktree_review._git",side_effect=unconfirmed):
            with self.assertRaises(ValueError):
                self.s.apply(*args,confirmed=True)
        self.assertEqual(self.s.get(*args[:3])["state"],"interrupted")
        self.assertEqual((self.root/"first.py").read_bytes(),b"VALUE = 1234\n")
        with self.assertRaises(ValueError):
            self.s.apply(*args,confirmed=True)
        self.assertEqual(self.git("diff","--cached","--name-only"),b"")

    def test_recover_only_after_startup_no_implicit_retry(self):
        _,args=self.reviewed()
        with closing(sqlite3.connect(self.ws.path)) as cx, cx:
            cx.execute("UPDATE studio_worktree_reviews SET state='applying' WHERE id=?",(args[2],))
        other=wr.WorktreeReview(self.ws,self.store)
        self.assertEqual(other.get(*args[:3])["state"],"applying")
        with self.s._gate() as held:
            self.assertTrue(held)
            self.assertEqual(other.recover(),0)
            self.assertEqual(other.get(*args[:3])["state"],"applying")
            with self.assertRaises(ValueError):
                other.apply(*args,confirmed=True)
        self.assertEqual(other.recover(),1)
        self.assertEqual(other.get(*args[:3])["state"],"interrupted")
        self.assertEqual(other.recover(),0)
        with self.assertRaises(ValueError):
            other.apply(*args,confirmed=True)
        self.assertEqual(self.git("status","--porcelain"),b"")


if __name__=="__main__":
    unittest.main()
