"""Portable, source-only release: isolated filesystem and offline integration tests."""
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock
import zipfile

import build_studio_release as pkg


class PortableReleaseTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory(prefix="studio-package-test-")
        self.addCleanup(tmp.cleanup)
        self.tmp=Path(tmp.name).resolve()
        self.root=self.tmp/"fixture"
        for name in pkg.FILES:
            p=self.root/name
            p.parent.mkdir(parents=True,exist_ok=True)
            p.write_bytes(b'__version__="1.0.0"\n' if name=="studio/__init__.py" else b"# synthetic source\n")
        self.zip=self.tmp/"local.zip"

    def test_exact_sources_and_repeatable_sha(self):
        for name in (".env","AGENTS.md","data/workspace.sqlite3","project/secret.py","studio/backdoor.py",
                     "studio/web/.env","change.diff","logs/session.txt","install_studio.ps1"):
            p=self.root/name;p.parent.mkdir(parents=True,exist_ok=True);p.write_text("NOT FOR RELEASE")
        a=pkg.build(self.root,self.zip)
        other=self.tmp/"other.zip"
        self.assertEqual(a,pkg.build(self.root,other))
        self.assertEqual(self.zip.read_bytes(),other.read_bytes())
        self.assertEqual(self.zip.with_suffix(".zip.sha256").read_text().strip(),a["sha256"])
        with zipfile.ZipFile(self.zip) as z:
            self.assertEqual(set(z.namelist()),{*pkg.FILES,pkg.MANIFEST})
            self.assertNotIn(b"NOT FOR RELEASE",self.zip.read_bytes())
            m=json.loads(z.read(pkg.MANIFEST))
            self.assertEqual(len(m["files"]),len(pkg.FILES))
            self.assertIsNone(m["git"]["dirty"])
            self.assertEqual(m["publication"],"local-source-snapshot-not-a-tag")
        self.assertEqual(pkg.verify(self.zip,expected=a["sha256"]),a)
        with self.assertRaises(FileExistsError):pkg.build(self.root,self.zip)
        with self.assertRaises(ValueError):pkg.build(self.root,self.root/"in-source.zip")
        self.assertEqual(pkg.file_hash(self.zip),a["sha256"])

    def test_stale_checksum_byte_mutation_and_unknown_digest(self):
        a=pkg.build(self.root,self.zip)
        with self.assertRaises(ValueError):pkg.verify(self.zip,"0"*64)
        with self.assertRaisesRegex(ValueError,"trusted"):pkg.verify(self.zip,smoke=True)
        for value in (b"prepended",b"appended"):
            p=self.tmp/(value.decode()+".zip")
            raw=self.zip.read_bytes()
            p.write_bytes(value+raw if value==b"prepended" else raw+value)
            with self.assertRaises(ValueError):pkg.verify(p)
        with zipfile.ZipFile(self.zip) as z:entries={n:z.read(n) for n in z.namelist()}
        entries["studio/server.py"]+=b"# changed after manifest\n"
        with zipfile.ZipFile(self.tmp/"mutated.zip","w") as z:
            for n,b in sorted(entries.items()):pkg.member(n,b,z)
        with self.assertRaisesRegex(ValueError,"digest"):pkg.verify(self.tmp/"mutated.zip")
        (self.root/"studio"/"server.py").write_text("# changed before next build")
        b=pkg.build(self.root,self.tmp/"changed.zip")
        self.assertNotEqual(a["source_fingerprint"],b["source_fingerprint"])

    def test_exact_entry_names_and_unsafe_input(self):
        pkg.build(self.root,self.zip)
        with zipfile.ZipFile(self.zip) as z:entries=[(n,z.read(n)) for n in z.namelist()]
        for i,name in enumerate(("../escape.py",r"studio\rogue.py","C:/outside.py","studio/Wrong.py")):
            p=self.tmp/(str(i)+".zip")
            with zipfile.ZipFile(p,"w") as z:
                for n,b in sorted([*entries,(name,b"oops")]):pkg.member(n,b,z)
            with self.assertRaises(ValueError):pkg.verify(p)
        p=self.root/"studio"/"server.py";p.write_bytes(b"\x00binary")
        with self.assertRaisesRegex(ValueError,"Binary"):pkg.build(self.root,self.tmp/"bad.zip")
        p.unlink()
        with self.assertRaises(FileNotFoundError):pkg.build(self.root,self.tmp/"missing.zip")

    def test_git_origin_no_private_path_and_dirty_not_a_tag(self):
        (self.root/".git").mkdir()
        def fake(cmd,**kwargs):
            from subprocess import CompletedProcess
            data=b"f"*40+b"\n" if "rev-parse" in cmd else b"?? private-project-name\0"
            return CompletedProcess(cmd,0,data,b"")
        with mock.patch.object(pkg.shutil,"which",return_value="git"),mock.patch.object(pkg.subprocess,"run",side_effect=fake):
            r=pkg.build(self.root,self.zip)
        self.assertIs(r["git"]["dirty"],True)
        self.assertEqual(r["git"]["head"],"f"*40)
        self.assertEqual(r["git"]["status_sha256"],pkg.sha(b"?? private-project-name\0"))
        self.assertNotIn(b"private-project-name",self.zip.read_bytes())

    def test_safe_paths_reparse_rejected(self):
        # Exercise the Windows reparse/directory case without requiring symbolic-link privileges.
        base=(self.root/"studio").stat()
        class Reparse:
            st_mode=base.st_mode
            st_file_attributes=0x400
        raw=Path.lstat
        def stat_path(obj):
            return Reparse() if obj==self.root/"studio" else raw(obj)
        with mock.patch.object(Path,"lstat",stat_path):
            with self.assertRaisesRegex(ValueError,"reparse"):
                pkg.source(self.root,"studio/server.py")

    def test_real_extracted_entry_points_no_models(self):
        r=pkg.build(pkg.ROOT,self.zip)
        tested=pkg.verify(self.zip,r["sha256"],smoke=True)
        self.assertEqual(tested["smoke"]["http_workspace"],"isolated")
        self.assertEqual(tested["smoke"]["web_assets"],4)
        self.assertGreaterEqual(tested["smoke"]["stdio_tools"],20)
        self.assertIs(tested["smoke"]["models_called"],False)
        self.assertEqual(tested["smoke"]["external_calls"],0)


if __name__=="__main__":
    unittest.main()
