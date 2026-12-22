"""Synthetic fixtures only. Parser availability and real filesystem link tests are explicit."""
import copy
import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from studio import architecture_graph as ag


class ArchitectureGraphTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)/"project"
        self.root.mkdir()

    def put(self,path,text):
        p=self.root/path
        p.parent.mkdir(parents=True,exist_ok=True)
        p.write_bytes(text.encode() if type(text) is str else text)
        return p

    def graph(self,**kw):
        return ag.build_graph(self.root,**kw)

    def test_python_canonical_evidence_and_no_execution(self):
        raw=b"\xef\xbb\xbfimport lib; import lib\r\nfrom lib import work\r\n"
        self.put("app.py",raw)
        self.put("lib.py","raise RuntimeError('must not execute')\nasync def work(): pass\n")
        g=self.graph()
        self.assertEqual(g,self.graph())
        self.assertTrue(ag.verify_graph(self.root,g))
        self.assertEqual(g["metrics"]["files_parsed"],2)
        nodes={n["id"]:n for n in g["nodes"]}
        sha=hashlib.sha256(raw).hexdigest()
        self.assertEqual((nodes["app.py"]["path"],nodes["app.py"]["sha256"]),("app.py",sha))
        self.assertEqual(nodes["lib.py"]["symbols"],[{"name":"work","line":2,"kind":"async_function"}])
        self.assertEqual(len(g["edges"]),1)
        edge=g["edges"][0]
        self.assertEqual((edge["source"],edge["target"],edge["kind"]),("app.py","lib.py","python_import"))
        expected=hashlib.sha256(b'["app.py","lib.py","python_import"]').hexdigest()
        self.assertEqual(edge["id"],expected)
        self.assertEqual([e["line"] for e in edge["evidence"]],[1,1,2])
        self.assertEqual(len({(v["line"],v["column"]) for v in edge["evidence"]}),3)
        self.assertTrue(all(v["path"]=="app.py" and v["sha256"]==sha for v in edge["evidence"]))
        self.assertEqual(g["graph_hash"],ag.cm._digest({k:v for k,v in g.items() if k!="graph_hash"}))

    def test_python_relative_ambiguous_external_dynamic_and_parse_errors(self):
        self.put("pkg/__init__.py","")
        self.put("pkg/util.py","def f(): pass\n")
        self.put("pkg/runner.py","from . import util\nfrom .util import f\nfrom .. import missing\n")
        self.put("clash.py","")
        self.put("clash/__init__.py","")
        self.put("main.py","import os\nimport clash\nfrom importlib import import_module as load\nload('DoNotExposeArguments')\n")
        self.put("bad.py","import nowhere\nthis ) is bad\n")
        self.put("engine.go","package main\n")
        g=self.graph()
        reasons={(r["source"],r["line"],r["reason"]) for r in g["unresolved"]}
        self.assertTrue({("main.py",1,"external"),("main.py",2,"ambiguous"),("main.py",4,"dynamic"),
                         ("pkg/runner.py",3,"outside_scope"),("bad.py",1,"parse_error"),
                         ("engine.go",1,"unsupported_language")} <=reasons)
        self.assertEqual([(e["source"],e["target"]) for e in g["edges"]],[("pkg/runner.py","pkg/util.py")])
        self.assertEqual(len(g["edges"][0]["evidence"]),2)
        self.assertNotIn("DoNotExposeArguments",json.dumps(g))
        self.assertEqual((g["metrics"]["parse_errors"],g["metrics"]["unsupported_files"]),(1,1))

    def test_tree_sitter_ts_js_imports_reexports_and_no_comment_or_dynamic_edges(self):
        if any(ag._parser(self.root,ext) is None for ext in (".ts",".js",".tsx")):
            self.skipTest("local JavaScript/TypeScript grammars not installed")
        self.put("api.ts","export interface Data {n:number}\n")
        self.put("mod.ts","/* import never from './ghost' */\nimport type {Data} from './api';\n"
                 "export {Data} from './api';\nconst d=import('./dynamic');\nimport React from 'react';")
        self.put("view.tsx","import {Data} from './api';\nexport const View = () => <div/>;")
        self.put("consumer.cjs","const core=require('./dep');\nconst dyn=require(variable);")
        self.put("dep/index.js","module.exports = {};")
        g=self.graph()
        edges={(e["source"],e["target"],e["kind"]): e for e in g["edges"]}
        self.assertEqual(set(edges),{("mod.ts","api.ts","js_import"),("mod.ts","api.ts","js_export"),
                                     ("view.tsx","api.ts","js_import"),("consumer.cjs","dep/index.js","js_require")})
        self.assertEqual(edges["mod.ts","api.ts","js_import"]["evidence"][0]["line"],2)
        self.assertNotIn("ghost",json.dumps(g))
        reasons={(e["source"],e["line"],e["reason"]) for e in g["unresolved"]}
        self.assertTrue({("mod.ts",4,"dynamic"),("mod.ts",5,"external_or_alias"),("consumer.cjs",2,"dynamic")}<=reasons)
        self.assertTrue(any(s["name"]=="View" for n in g["nodes"] for s in n["symbols"]))
        self.assertTrue(ag.verify_graph(self.root,g))

    def test_unavailable_grammar_does_not_guess_edges(self):
        self.put("app.ts","import './dep'")
        self.put("dep.ts","export const x=1")
        with patch.object(ag,"_parser",return_value=None):
            g=self.graph()
        self.assertEqual(g["edges"],[])
        self.assertEqual(g["metrics"]["parser_unavailable"],2)
        self.assertTrue(all(r["reason"]=="parser_unavailable" for r in g["unresolved"]))

    def test_ambiguous_require_and_shadowed_loader_never_become_edges(self):
        if ag._parser(self.root,".js") is None:
            self.skipTest("local JavaScript grammar not installed")
        self.put("app.js","import './dep';")
        self.put("dep.js","// one")
        self.put("dep.ts","// two")
        self.put("handler.js","function read(require) {return require('./dep.js')}")
        g=self.graph()
        self.assertFalse(g["edges"])
        self.assertTrue({("app.js","ambiguous"),("handler.js","shadowed_require")}
                        <= {(u["source"],u["reason"]) for u in g["unresolved"]})

    def test_add_and_remove_one_edge_reresolves_cached_unchanged_source(self):
        app=self.put("a.py","import b")
        cache=ag.GraphCache()
        g0=self.graph(cache=cache)
        before=cache.stats()
        dep=self.put("b.py","")
        g1=self.graph(cache=cache)
        self.assertEqual(len(g1["edges"]),1)
        self.assertEqual(g1,self.graph())
        self.assertGreater(cache.stats()["hits"],before["hits"])
        self.assertFalse(ag.verify_graph(self.root,g0))
        eid=g1["edges"][0]["id"]
        app.write_text("# one extra line\nimport b",encoding="utf-8")
        g2=self.graph(cache=cache)
        self.assertEqual(g2["edges"][0]["id"],eid)
        self.assertEqual(g2["edges"][0]["evidence"][0]["line"],2)
        self.assertNotEqual(g1["graph_hash"],g2["graph_hash"])
        dep.unlink()
        g3=self.graph(cache=cache)
        self.assertFalse(g3["edges"])
        self.assertTrue(ag.verify_graph(self.root,g3))
        self.assertFalse(ag.verify_graph(self.root,g2))

    def test_secret_and_ignored_files_never_indexed_no_raw_source(self):
        signature="SYNTHETIC_9ZQ"
        self.put(".gitignore","hidden.py\n")
        self.put("hidden.py","class "+signature+": pass")
        self.put("credentials.py","class "+signature+": pass")
        self.put("data/file.py",signature)
        self.put("ordinary.py","password = '"+signature+"'")
        self.put("a.py",'"""'+signature+' private docstring"""\nimport os')
        g=self.graph()
        self.assertEqual([n["path"] for n in g["nodes"]],["a.py"])
        self.assertNotIn(signature,json.dumps(g))
        changed=copy.deepcopy(g);changed["nodes"][0]["id"]="other.py"
        self.assertFalse(ag.verify_graph(self.root,changed))
        changed["graph_hash"]=ag.cm._digest({k:v for k,v in changed.items() if k!="graph_hash"})
        self.assertFalse(ag.verify_graph(self.root,changed))
        with patch.object(ag,"MAX_NODES",0),self.assertRaises(ValueError):
            self.graph()

    def test_directory_link_and_root_boundary(self):
        out=Path(self.temp.name)/"other"
        out.mkdir()
        (out/"external.py").write_text("class SHOULD_NEVER_APPEAR: pass",encoding="utf-8")
        link=self.root/"link"
        try:
            link.symlink_to(out,target_is_directory=True)
        except OSError:
            if os.name!="nt":
                self.skipTest("cannot test directory links on this filesystem")
            import _winapi
            try:
                _winapi.CreateJunction(str(out),str(link))
            except OSError:
                self.skipTest("sandbox forbids temporary junctions")
        self.put("a.py","import os")
        g=self.graph()
        self.assertEqual([n["id"] for n in g["nodes"]],["a.py"])
        self.assertNotIn("SHOULD_NEVER_APPEAR",json.dumps(g))
        self.assertFalse(ag.verify_graph(out,g))
        with self.assertRaises(ValueError):
            ag.build_graph(link)

    def test_from_package_attribute_colliding_with_submodule_is_not_a_confirmed_edge(self):
        self.put("pkg/__init__.py","thing = 42")
        self.put("pkg/thing.py","def f(): pass")
        self.put("app.py","from pkg import thing\nfrom pkg.thing import f")
        g=self.graph()
        edge=next(e for e in g["edges"] if e["source"]=="app.py")
        self.assertEqual((edge["target"],[x["line"] for x in edge["evidence"]]),("pkg/thing.py",[2]))
        self.assertTrue(any(x["source"]=="app.py" and x["line"]==1 and x["reason"]=="ambiguous"
                            for x in g["unresolved"]))

    def test_selected_package_root_resolves_only_in_scope_relative_imports(self):
        self.put("__init__.py","")
        self.put("sibling.py","def work(): pass")
        self.put("nested/__init__.py","")
        self.put("app.py","from . import sibling\nfrom .sibling import work\nfrom .. import outside\n"
                          "from project.sibling import work\nimport sibling\n")
        self.put("nested/run.py","from .. import sibling\nfrom ..sibling import work\n"
                                 "from ... import outside\nfrom project import sibling\n")
        (Path(self.temp.name)/"outside.py").write_text("raise RuntimeError('not in scope')",encoding="utf-8")
        g=self.graph()
        es={(e["source"],e["target"]):[v["line"] for v in e["evidence"]] for e in g["edges"]}
        self.assertEqual(es,{("app.py","sibling.py"):[1,2,4],("nested/run.py","sibling.py"):[1,2,4]})
        issues={(e["source"],e["line"],e["reason"]) for e in g["unresolved"]}
        self.assertIn(("app.py",3,"outside_scope"),issues)
        self.assertIn(("nested/run.py",3,"outside_scope"),issues)
        self.assertIn(("app.py",5,"external_or_unresolved"),issues)
        self.assertFalse(any(n["path"]=="outside.py" for n in g["nodes"]))
        self.assertTrue(ag.verify_graph(self.root,g))

    def test_ignored_root_init_does_not_authorize_relative_or_ambiguous_package_alias(self):
        self.put("__init__.py","")
        self.put(".gitignore","/__init__.py\n")
        self.put("target.py","")
        self.put("app.py","from . import target")
        g=self.graph()
        self.assertFalse(g["edges"])
        self.assertTrue(any(x["reason"]=="outside_scope" for x in g["unresolved"]))
        self.put(".gitignore","")
        self.put("project.py","")
        self.put("app.py","from project import target\nfrom . import target")
        g=self.graph()
        self.assertTrue(any(x["reason"]=="ambiguous" for x in g["unresolved"]))
        self.assertEqual([(e["target"],[v["line"] for v in e["evidence"]]) for e in g["edges"]],
                         [("target.py",[2])])
