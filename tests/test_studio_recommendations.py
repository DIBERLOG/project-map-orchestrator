"""Independent, source-annotated synthetic gold fixtures; no code or models executed."""
import copy
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from studio import recommendations as rec


class RecommendationRulesTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)/"project"
        self.root.mkdir()

    def put(self,rel,value):
        p=self.root/rel
        p.parent.mkdir(parents=True,exist_ok=True)
        p.write_bytes(value.encode() if type(value) is str else value)
        return p

    def test_gold_three_true_positives_zero_false_positives_or_negatives(self):
        raw=('\ufeffimport pathlib\r\nimport pathlib\r\n\r\n'
             'def add_item(value, sink=[]):\r\n    sink.append(value)\r\n    return sink\r\n\r\n'
             'def export_report():\r\n    """API draft"""\r\n    raise NotImplementedError("draft")\r\n')
        self.put("service.py",raw)
        self.put("clean.py","from typing import Protocol\nclass Reader(Protocol):\n"
                 "    def get(self): raise NotImplementedError\n"
                 "def make(items=None):\n    return [] if items is None else list(items)\n"
                 "def immutable(value=(1,2)):\n    return value\n")
        report=rec.scan(self.root)
        def loc(c):
            return c["category"],c["rule"],tuple((e["path"],e["line"],e["end_line"]) for e in c["evidence"])
        gold={("change","python.mutable_default_literal",(("service.py",4,4),)),
              ("addition","python.public_not_implemented_stub",(("service.py",10,10),)),
              ("improvement","python.adjacent_duplicate_import",(("service.py",1,1),("service.py",2,2)))}
        found={loc(c) for c in report["cards"]}
        self.assertEqual((len(gold&found),len(found-gold),len(gold-found)),(3,0,0))
        digest=hashlib.sha256(raw.encode()).hexdigest()
        fields={"id","category","kind","rule","title","issue","proposal","benefit","complexity","risk",
                "affected_files","check","evidence"}
        for card in report["cards"]:
            self.assertEqual(set(card),fields)
            self.assertEqual(card["affected_files"],["service.py"])
            self.assertEqual(card["id"],rec.card_id({k:v for k,v in card.items() if k!="id"}))
            self.assertTrue(all(set(e)=={"path","line","end_line","sha256"} and e["sha256"]==digest
                                for e in card["evidence"]))
        self.assertEqual(report["metrics"]["rules_checked"],3)
        self.assertTrue(all(report["metrics"][c+"_cards"]==1 for c in rec.CATEGORIES))
        self.assertTrue(rec.verify_report(self.root,report))
        self.assertEqual(report["report_hash"],rec.report_digest({k:v for k,v in report.items() if k!="report_hash"}))
        self.assertEqual((report["input_tokens"],report["output_tokens"],report["model"]),(0,0,""))

    def test_clean_controls_include_deliberate_abstract_and_decorated_stubs(self):
        self.put("clean.py",'''from abc import ABC, abstractmethod
class Trace(ABC):
    @abstractmethod
    def load(self): raise NotImplementedError
def _internal(): raise NotImplementedError
@placeholder
def registered(): raise NotImplementedError
def conditional(value):
    if value: raise NotImplementedError
    return 0
def other():
    print("work")
    raise NotImplementedError
def want(value=(1,2), *, flag=None): pass
def branch(x):
    if x: import os
    else: import os
import pathlib
del pathlib
import pathlib
''')
        self.put("tests/test_fixture.py","def helper(): raise NotImplementedError\n")
        self.put("shadow.py","class NotImplementedError(Exception): pass\ndef public(): raise NotImplementedError()\n")
        self.put("unsupported.ts","export const x = 1")
        r=rec.scan(self.root)
        self.assertEqual(r["cards"],[])
        self.assertEqual(r["metrics"]["matches"],0)
        self.assertEqual(r["metrics"]["files_parsed"],3)
        self.assertEqual(r["metrics"]["files"],4)
        self.assertTrue(rec.verify_report(self.root,r))

    def test_keyword_only_mutable_and_exact_multiline_citations(self):
        self.put("app.py","def f(a=2, *, registry={\n    'x': 7\n}, fixed=(1,2)):\n    pass\n")
        report=rec.scan(self.root)
        self.assertEqual(len(report["cards"]),1)
        evidence=report["cards"][0]["evidence"][0]
        self.assertEqual((evidence["line"],evidence["end_line"]),(1,3))
        self.assertNotIn("'x': 7",json.dumps(report,ensure_ascii=False))

    def test_duplicate_import_does_not_cross_scope_or_match_different_binding(self):
        self.put("app.py",'''import alpha as a
import alpha as b
def one():
    import alpha
def two():
    import alpha
from z import *
from z import *
def dup():
    from pkg import feature as f
    from pkg import feature as f
''')
        r=rec.scan(self.root)
        self.assertEqual(len(r["cards"]),1)
        self.assertEqual([x["line"] for x in r["cards"][0]["evidence"]],[10,11])

    def test_secret_and_ignored_sources_and_raw_query_never_appear(self):
        marker="SYNTHETIC_IGNORED_PAYLOAD"
        self.put(".gitignore","hidden.py")
        for p in ("hidden.py",".cache/one.py","secrets/api.py","data/index.py"):
            self.put(p,"def x(*,values=[]): return '"+marker+"'")
        self.put("publicish.py","password = '"+marker+"'\ndef leaky(values=[]): return None")
        self.put("ok.py","raise RuntimeError('fixture file must never execute')\n")
        r=rec.scan(self.root,"FIND_ME_SYNTHETIC_QUERY")
        encoded=json.dumps(r)
        self.assertEqual(r["cards"],[])
        self.assertEqual(r,rec.scan(self.root))
        self.assertEqual(r["metrics"]["python_files"],1)
        for text in (marker,"FIND_ME_SYNTHETIC_QUERY","fixture file must never execute","hidden.py","secrets/api.py"):
            self.assertNotIn(text,encoded)
        with self.assertRaises(ValueError):
            rec.scan(self.root,"password = 'synthetic-only'")

    def test_new_source_change_and_forged_card_reject_even_with_recomputed_hash(self):
        self.put("main.py","def record(items=[]): return items")
        r=rec.scan(self.root)
        forged=copy.deepcopy(r)
        card=forged["cards"][0]
        card["proposal"]="SYNTHETIC unverified statement"
        card["id"]=rec.card_id({k:v for k,v in card.items() if k!="id"})
        forged["report_hash"]=rec.report_digest({k:v for k,v in forged.items() if k!="report_hash"})
        self.assertFalse(rec.verify_report(self.root,forged))
        missing=copy.deepcopy(r)
        missing["cards"]=[]
        missing["report_hash"]=rec.report_digest({k:v for k,v in missing.items() if k!="report_hash"})
        self.assertFalse(rec.verify_report(self.root,missing))
        self.put("notes.md","eligible changed inventory")
        self.assertFalse(rec.verify_report(self.root,r))
        current=rec.scan(self.root)
        self.put("main.py","def record(items=None): return items")
        self.assertFalse(rec.verify_report(self.root,current))
        self.assertEqual(rec.scan(self.root)["cards"],[])

    def test_bound_and_coverage_never_claim_complete_for_skipped_source(self):
        src="\n".join(f"def f{i}(items=[]): pass" for i in range(10))
        self.put("app.py",src+"\nimport os\nimport os\ndef public(): raise NotImplementedError\n")
        self.put("broken.py","def this is not python:\n")
        with patch.object(rec,"MAX_CARDS",3):
            r=rec.scan(self.root)
            self.assertEqual((len(r["cards"]),r["metrics"]["matches"],r["metrics"]["omitted"]),(3,12,9))
            self.assertEqual({c["category"] for c in r["cards"]},set(rec.CATEGORIES))
            self.assertEqual((r["metrics"]["python_files"],r["metrics"]["files_parsed"],r["metrics"]["parse_errors"]),
                             (2,1,1))
            self.assertTrue(rec.verify_report(self.root,r))
        with patch.object(rec,"MAX_AST_NODES",2),self.assertRaises(ValueError):
            rec.scan(self.root)

    def test_digest_contract_and_no_run_on_unsafe_root(self):
        expected=hashlib.sha256('{"a":"ёж","b":1}'.encode()).hexdigest()
        self.assertEqual(rec.digest({"b":1,"a":"ёж"}),expected)
        empty=rec.scan(self.root)
        self.assertTrue(rec.verify_report(self.root,empty))
        other=Path(self.temp.name)/"other"; other.mkdir()
        self.assertFalse(rec.verify_report(other,empty))
        self.assertFalse(rec.verify_report(self.root,{"method":"ai"}))
        with self.assertRaises(ValueError):
            rec.scan(Path("not-absolute"))
