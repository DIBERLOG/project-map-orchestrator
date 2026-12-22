"""Synthetic local Git repositories only; no user's checkout/database is modified."""
from contextlib import closing
import hashlib
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from studio.worktree_store import WorktreeStore, scope_path, _git_exe
from studio.workspace import Workspace


class WorktreeTest(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.top=Path(self.temp.name);self.repo=self.top/"original";self.repo.mkdir()
        (self.top/"studio").mkdir();self.ws=Workspace(self.top/"studio"/"studio.sqlite3")
        self.folder=self.ws.add(str(self.repo))["id"];self.store=WorktreeStore(self.ws)
        self.git("init","--template=","--initial-branch=main")
        (self.repo/"src").mkdir();(self.repo/"src"/"main.py").write_bytes(b"answer = 42\n")
        (self.repo/"notes.txt").write_bytes(b"Notes from the fixture.\n")
        self.git("add","--",".");self.git("commit","-qm","fixture")

    def git(self,*args,root=None):
        env={k:v for k,v in os.environ.items() if not k.startswith("GIT_")}
        env.update(GIT_CONFIG_NOSYSTEM="1",GIT_CONFIG_GLOBAL=os.devnull,GIT_TERMINAL_PROMPT="0",GIT_OPTIONAL_LOCKS="0")
        return subprocess.check_output([_git_exe(),"-c","user.name=Studio Test","-c","user.email=fixture@example.invalid",
            "-c","core.autocrlf=input","-c","core.hooksPath="+os.devnull,*args],cwd=root or self.repo,
            env=env,stderr=subprocess.DEVNULL,creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))

    def make(self,scope=None):
        return self.store.create(self.folder,scope or ["src/main.py"])

    def checked(self,row):
        return self.store.validate(self.folder,row["id"])

    def test_create_detached_scope_provenance_no_primary_mutation(self):
        before={p:(self.repo/p).read_bytes() for p in (".git/index",".git/HEAD","src/main.py","notes.txt")}
        head=self.git("rev-parse","HEAD").decode().strip()
        hook=self.repo/".git/hooks/post-checkout";hook.parent.mkdir(exist_ok=True)
        hook.write_bytes(b"#!/bin/sh\nexit 1\n");hook.chmod(0o755)
        # A harmless inherited git override must not leak into child Git process.
        with patch.dict(os.environ,{"GIT_CONFIG_COUNT":"1","GIT_CONFIG_KEY_0":"core.worktree","GIT_CONFIG_VALUE_0":str(self.top)}):
            row=self.make(["notes.txt","src/main.py"])
        dest=Path(row["path"])
        self.assertEqual(self.checked(row),row)
        self.assertEqual(row["base_head"],head);self.assertEqual(row["state"],"ready")
        self.assertEqual(dest.parent,self.ws.path.parent/"worktrees");self.assertFalse(dest.is_relative_to(self.repo))
        self.assertEqual(self.git("rev-parse","--abbrev-ref","HEAD",root=dest).strip(),b"HEAD")
        for p,raw in before.items():self.assertEqual((self.repo/p).read_bytes(),raw,p)
        self.assertEqual(self.git("status","--porcelain"),b"")
        self.assertEqual(self.store.baseline(self.folder,row["id"])["src/main.py"],hashlib.sha256(before["src/main.py"]).hexdigest())
        (dest/"src/main.py").write_bytes(b"answer = 43\n")
        self.assertEqual(self.checked(row)["id"],row["id"]);self.assertEqual((self.repo/"src/main.py").read_bytes(),before["src/main.py"])
        other=self.ws.add(str(self.top/"studio"))["id"]
        with self.assertRaises(ValueError):self.store.validate(other,row["id"])
        self.assertEqual(self.store.list(self.folder),[row])
        with closing(sqlite3.connect(self.ws.path)) as cx, self.assertRaises(sqlite3.IntegrityError):
            cx.execute("UPDATE studio_worktrees SET scope='[]' WHERE id=?",(row["id"],))

    def test_invalid_scope_nested_folder_and_unsafe_placement(self):
        for p in ("../src/main.py","src/*.py","c:/a.py",".git/config","ci/a.py","hooks/update.py",
                  "src/secret.txt","src/settings.py","src/config.py","src/.a.py","CON.py"):
            with self.subTest(p=p),self.assertRaises(ValueError):scope_path(p)
        with self.assertRaises(ValueError):self.make(["missing.py"])
        with self.assertRaises(ValueError):self.make(["notes.txt","notes.txt"])
        sub=self.ws.add(str(self.repo/"src"))["id"]
        with self.assertRaises(ValueError):self.store.create(sub,["main.py"])
        w=Workspace(self.repo/"hidden-studio"/"studio.sqlite3");f=w.add(str(self.repo))["id"]
        with self.assertRaises(ValueError):WorktreeStore(w).create(f,["notes.txt"])
        self.assertFalse(self.store.managed_dir.exists())

    def test_source_dirty_staged_assume_unchanged_untracked(self):
        p=self.repo/"src/main.py";p.write_text("updated\n",encoding="utf-8")
        with self.assertRaises(ValueError):self.make()
        self.git("add","--","src/main.py")
        with self.assertRaises(ValueError):self.make()
        self.git("restore","--source=HEAD","--staged","--worktree","--","src/main.py")
        self.git("update-index","--assume-unchanged","--","src/main.py")
        with self.assertRaises(ValueError):self.make()
        self.git("update-index","--no-assume-unchanged","--","src/main.py")
        (self.repo/"untracked.md").write_text("new\n",encoding="utf-8")
        with self.assertRaises(ValueError):self.make()
        self.assertEqual(self.store.list(self.folder),[])

    def test_config_attributes_sparse_private_and_secret_content(self):
        for key in ("filter.demo.clean","core.fsmonitor","include.path","diff.demo.textconv"):
            self.git("config","--local",key,"unused-fixture-value")
            with self.subTest(key=key),self.assertRaises(ValueError):self.make()
            self.git("config","--no-includes","--local","--unset",key)
        attrs=self.repo/".git/info/attributes";attrs.parent.mkdir(exist_ok=True)
        attrs.write_bytes(b"*.py filter=fixture\n")
        with self.assertRaises(ValueError):self.make()
        attrs.unlink();ignore=self.repo/".gitignore";ignore.write_bytes(b".gitattributes\n")
        self.git("add",".gitignore");self.git("commit","-qm","ignore attributes")
        (self.repo/".gitattributes").write_bytes(b"*.py diff=fixture\n")
        with self.assertRaises(ValueError):self.make()
        (self.repo/".gitattributes").unlink()
        sparse=self.repo/".git/info/sparse-checkout";sparse.write_bytes(b"/*\n")
        with self.assertRaises(ValueError):self.make()
        sparse.unlink()
        (self.repo/"notes.txt").write_bytes(b"api_key = 'fixture-value-not-an-actual-secret'\n")
        self.git("add","notes.txt");self.git("commit","-qm","fixture")
        with self.assertRaises(ValueError):self.make(["notes.txt"])
        (self.repo/".env").write_bytes(b"fixture\n");self.git("add",".env");self.git("commit","-qm","private-looking path")
        with self.assertRaises(ValueError):self.make()
        self.assertFalse(self.store.managed_dir.exists())

    def test_stale_base_head_raw_content_and_linked_index(self):
        row=self.make();dest=Path(row["path"]);src=self.repo/"src/main.py"
        src.write_bytes(b"answer = 42\r\n")  # same normalized Git blob; different original raw bytes
        with self.assertRaises(ValueError):self.checked(row)
        src.write_bytes(b"answer = 42\n")
        (dest/"notes.txt").write_bytes(b"staged\n");self.git("add","notes.txt",root=dest)
        with self.assertRaises(ValueError):self.checked(row)
        self.git("restore","--staged","--","notes.txt",root=dest)
        self.git("commit","--allow-empty","-qm","later base")
        with self.assertRaises(ValueError):self.checked(row)
        self.assertEqual(self.store.validate(self.folder,row["id"],require_current=False)["id"],row["id"])

    def test_tampered_link_or_shared_config_is_not_followed(self):
        row=self.make();dest=Path(row["path"]);p=dest/".git";prev=p.read_bytes()
        with p.open("r+b") as f:
            f.write(("gitdir: "+str(self.repo/".git")+"\n").encode());f.truncate()
        with self.assertRaises(ValueError):self.checked(row)
        with p.open('r+b') as f:f.write(prev);f.truncate()
        admin=self.repo/".git/worktrees"/dest.name
        (admin/"config.worktree").write_text("[core]\n\tsparseCheckout=true\n",encoding="utf-8")
        with self.assertRaises(ValueError):self.checked(row)

    def test_reject_submodule_tree_and_tracked_symlink_mode(self):
        sha=self.git("rev-parse","HEAD").decode().strip()
        self.git("update-index","--add","--cacheinfo","160000,"+sha+",vendor-lib")
        self.git("commit","-qm","synthetic gitlink")
        with self.assertRaises(ValueError):self.make()
        blob=self.git("rev-parse","HEAD:notes.txt").decode().strip()
        self.git("update-index","--force-remove","vendor-lib")
        self.git("update-index","--add","--cacheinfo","120000,"+blob+",symlink")
        self.git("commit","-qm","synthetic symlink index")
        with self.assertRaises(ValueError):self.make()
        self.assertEqual(self.store.list(self.folder),[])

    def test_explicit_recovery_only_and_files_not_removed(self):
        before=self.repo/"src/main.py";raw=before.read_bytes()
        with closing(sqlite3.connect(self.ws.path)) as cx, cx:
            run=cx.execute("""INSERT INTO studio_worktrees(folder,state,root,path,base_head,fingerprint,scope,
               root_identity,created,updated) VALUES(?,'creating','fixture','unused','base','fp','[]','na','now','now')""",
               (self.folder,)).lastrowid
        reopened=WorktreeStore(self.ws)
        self.assertEqual(reopened.get(self.folder,run)["state"],"creating")
        with self.store._guard() as active:
            self.assertTrue(active);self.assertEqual(reopened.recover(),0)
            self.assertEqual(reopened.get(self.folder,run)["state"],"creating")
        self.assertEqual(reopened.recover(),1);self.assertEqual(reopened.recover(),0)
        self.assertEqual(reopened.get(self.folder,run)["state"],"failed");self.assertEqual(before.read_bytes(),raw)

    def test_hardlinked_git_metadata_refused_without_following(self):
        p=self.repo/".git"/"extra-metadata";p.write_bytes(b"fixture")
        try:os.link(p,self.top/"alias")
        except OSError:self.skipTest("Hardlinks not available on this filesystem")
        with self.assertRaises(ValueError):self.make()
        self.assertEqual((self.top/"alias").read_bytes(),b"fixture")

    def test_git_ignored_and_studio_ignored_scoped_files_rejected(self):
        for control in (".gitignore",".studioignore"):
            p=self.repo/control;p.write_bytes(b"src/main.py\n");self.git("add","--",control);self.git("commit","-qm","ignore")
            with self.assertRaises(ValueError):self.make()
            self.git("rm",control);self.git("commit","-qm","remove fixture rule")
        # Must inspect HEAD rules as well as today's checkout before any new checkout.
        (self.repo/".gitattributes").write_bytes(b"*.py text eol=lf\n")
        self.git("add",".gitattributes");self.git("commit","-qm","safe attributes")
        self.assertEqual(self.checked(self.make())["state"],"ready")


if __name__=="__main__":unittest.main()
