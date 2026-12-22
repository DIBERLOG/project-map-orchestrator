"""Temporary source fixtures only. No desktop data, network, GPU, or external commands."""
import copy
import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from studio import context_mode as ctx


class ContextModeTests(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.TemporaryDirectory()
        self.addCleanup(self.home.cleanup)
        self.root = Path(self.home.name) / "repo"
        self.root.mkdir()

    def write(self, name, data):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data if isinstance(data, bytes) else data.encode("utf-8"))
        return path

    def test_gold_recall_citations_and_utf8_bom_crlf(self):
        raw = b"\xef\xbb\xbf# local\r\ndef approve_invoice(invoice):\r\n    return invoice.audit(self)\r\n"
        self.write("src/billing.py", raw)
        self.write("web/dashboard.js", "function renderDashboard(summary) {\n  return summary.activeCount;\n}")
        self.write("docs/usage.md", "# Чекпоинт\nВозобновление задачи после перезапуска.")
        self.write("docs/unrelated.md", "Example recipes and cooking notes")
        gold = {"approve_invoice": "src/billing.py", "render dashboard": "web/dashboard.js",
                "возобновление задачи": "docs/usage.md"}
        for q, expected in gold.items():
            with self.subTest(q=q):
                p = ctx.build_context(self.root, q, limit=1)
                self.assertEqual(p["sources"][0]["path"], expected)
                self.assertTrue(ctx.verify_context(self.root, p))
                self.assertEqual(p, ctx.build_context(self.root, q, limit=1))
                self.assertLessEqual(p["metrics"]["packed_chars"], p["budget"]["max_chars"])
        row = ctx.build_context(self.root, "approve_invoice")["sources"][0]
        self.assertEqual((row["line"], row["end_line"]), (1, 3))
        self.assertEqual(row["sha256"], hashlib.sha256(raw).hexdigest())
        self.assertEqual(row["text"], raw.decode("utf-8-sig").replace("\r\n","\n").rstrip("\n"))

    def test_ignored_private_sources_never_appear_in_pack_or_metrics(self):
        self.write("public.py", 'print("needle")')
        sensitive = "REDACT-ME-SYNTHETIC"
        self.write(".gitignore", "/rootomit/\n**/exclude.py\nfoo/**/bar/**/tail.py\nprivate-cache-*\n")
        self.write(".git/info/exclude", "localmask.py\n")
        self.write("nested/.gitignore", "subtree/\nname.py\n!name.py\n")
        for file in ("rootomit/a.py","x/exclude.py","exclude.py","foo/x/bar/tail.py","foo/bar/tail.py",
                     "nested/subtree/one.py","nested/name.py",".hidden/a.py","localmask.py",
                     "data/ledger.py","outputs/log.py","private-cache-files/a.py","config/credentials.py",
                     "auth/private-key.py","deps/node_modules/no.js",".env","dump.bin",".git/x.py"):
            self.write(file, "needle " + sensitive)
        self.write("ordinary.py", "needle\npassword = '" + sensitive + "'")
        self.write("doc.md", "needle\n-----BEGIN PRIVATE KEY-----\n" + sensitive)
        self.write("broken.py", b"\xff\xfdneedle")
        self.write("binary.py", b"\0needle")
        pack = ctx.build_context(self.root, "needle")
        self.assertEqual([x["path"] for x in pack["sources"]], ["public.py"])
        self.assertEqual(pack["metrics"]["files"], 1)
        self.assertNotIn(sensitive, json.dumps(pack))
        self.assertTrue(ctx.verify_context(self.root, pack))

    def test_manifest_has_no_raw_source_and_checks_metadata_and_unrelated_mutations(self):
        code = "def needle(): return 193"
        src = self.write("a.py", code)
        outside = self.write("b.py","other")
        pack = ctx.build_context(self.root, "needle")
        meta = ctx.citation_manifest(pack)
        self.assertNotIn(code, json.dumps(meta))
        self.assertTrue(ctx.verify_context(self.root, meta))
        self.assertTrue(ctx.verify_sources(self.root, meta["sources"]))
        bad = copy.deepcopy(meta)
        bad["sources"][0]["line"] = True
        self.assertFalse(ctx.verify_context(self.root, bad))
        clone = copy.deepcopy(pack)
        clone["sources"][0]["text"] += " not in file"
        self.assertFalse(ctx.verify_context(self.root, clone))
        outside.write_text("changed unrelated", encoding="utf-8")
        self.assertFalse(ctx.verify_context(self.root, meta))
        self.assertTrue(ctx.verify_sources(self.root, meta["sources"]))
        src.write_text("changed needle", encoding="utf-8")
        self.assertFalse(ctx.verify_sources(self.root, meta["sources"]))
        self.assertFalse(ctx.verify_context(self.root, meta))

    def test_new_ignore_rule_or_wrong_root_blocks_release(self):
        self.write("a.py", "needle")
        pack = ctx.build_context(self.root, "needle")
        second = Path(self.home.name) / "other"
        second.mkdir()
        (second/"a.py").write_text("needle",encoding="utf-8")
        self.assertFalse(ctx.verify_context(second, pack))
        self.write(".studioignore","a.py\n")
        self.assertFalse(ctx.verify_context(self.root, pack))
        self.assertFalse(ctx.verify_sources(self.root, pack["sources"]))
        for path in ("../a.py","a/../a.py",r"dir\a.py","/tmp/a.py","C:/temp/file.py",".env"):
            row = {**pack["sources"][0], "path":path}
            self.assertFalse(ctx.verify_sources(self.root,[row]))

    def test_budget_fits_only_whole_lines_and_exact_coordinates(self):
        path = self.write("small.py", "longish prefix\nneedle = 1\nlongish suffix")
        pack = ctx.build_context(self.root, "needle", max_chars=10)
        self.assertEqual(pack["metrics"]["packed_chars"],10)
        self.assertEqual([(r["line"],r["end_line"],r["text"]) for r in pack["sources"]],
                         [(2,2,"needle = 1")])
        self.assertTrue(ctx.verify_sources(self.root, pack["sources"]))
        self.assertFalse(ctx.build_context(self.root,"needle",max_chars=1)["sources"])
        path.write_text("a"*1750 + " needle\nneedle = 2",encoding="utf-8")
        row = ctx.build_context(self.root,"needle")["sources"][0]
        self.assertEqual((row["line"],row["end_line"],row["text"]), (2,2,"needle = 2"))
        self.assertTrue(ctx.verify_sources(self.root, [row]))

    def test_keyword_fallback_distinct_queries_and_inventory_limits(self):
        self.write("a.py","def build_score():\n    return 1")
        self.write("b.py","def save_order():\n    return 2")
        with patch.object(ctx, "_fts", return_value=False):
            pack = ctx.build_context(self.root,"build score")
            self.assertEqual(pack["metrics"]["method"],"keyword")
            self.assertEqual(pack["sources"][0]["path"],"a.py")
            self.assertTrue(ctx.verify_context(self.root,pack))
            self.assertEqual(ctx.build_context(self.root,"unseen term")["sources"],[])
        with patch.object(ctx,"MAX_TOTAL",4), self.assertRaises(ValueError):
            ctx.build_context(self.root,"build")
        for kw in ({"limit":0},{"limit":True},{"max_chars":False},{"max_chars":24001}):
            with self.assertRaises(ValueError):
                ctx.build_context(self.root,"build",**kw)
        for q in ("", "a","token = 'SYNTHETIC-01234'","\0", "long "*65):
            with self.assertRaises(ValueError):
                ctx.build_context(self.root,q)

    def test_hardlinked_file_and_nested_repository_not_indexed(self):
        outside = Path(self.home.name) / "sample.py"
        outside.write_text("needle unavailable",encoding="utf-8")
        try:
            os.link(outside, self.root / "linked.py")
        except OSError:
            self.skipTest("filesystem does not permit temporary hard links")
        self.write("sub/.git","gitdir: ../ignored")
        self.write("sub/a.py","needle unavailable")
        self.write("public.py","needle allowed")
        pack = ctx.build_context(self.root,"needle")
        self.assertEqual([s["path"] for s in pack["sources"]],["public.py"])

    def test_symlink_or_junction_does_not_read_external_sources(self):
        alternate = Path(self.home.name) / "outside"
        alternate.mkdir()
        (alternate/"leak.py").write_text("needle outside",encoding="utf-8")
        link = self.root / "link"
        try:
            link.symlink_to(alternate,target_is_directory=True)
        except OSError:
            if os.name != "nt":
                self.skipTest("directory symlinks unavailable")
            import _winapi
            try:
                _winapi.CreateJunction(str(alternate), str(link))
            except OSError:
                self.skipTest("sandbox does not permit temporary directory junctions")
        self.write("a.py","needle inside")
        self.assertEqual([r["path"] for r in ctx.build_context(self.root,"needle")["sources"]],["a.py"])
        with self.assertRaises(ValueError):
            ctx.build_context(link,"needle")

    def test_scoped_anchored_basenames_and_nested_local_project_rules(self):
        self.write(".gitignore", "/root.py\nnested/private/**\n")
        self.write("nested/.gitignore", "/local.py\n")
        for path in ("root.py","nested/root.py","nested/local.py","nested/deeper/local.py",
                     "other/local.py","nested/private/any.py","public.py"):
            self.write(path, "needle")
        result = ctx.build_context(self.root,"needle")
        self.assertEqual({s["path"] for s in result["sources"]},
                         {"nested/root.py","nested/deeper/local.py","other/local.py","public.py"})

    def test_common_secret_forms_are_dropped_but_plain_auth_docs_are_allowed(self):
        for text in ('{"Authorization": "Bearer abcdef0123456789"}',
                     "postgresql://demo:synthetic-demo-123@db.invalid/x",
                     "github_pat_FAKEFAKEFAKE00000", '{"apiKey": "sample-synthetic-key"}'):
            self.assertTrue(ctx.sensitive_text(text))
        self.assertFalse(ctx.sensitive_text("Authentication uses the system keychain."))
