"""Real in-memory Context Mode with temporary synthetic projects; model transport is always mocked."""
import copy
from hashlib import sha256
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from studio import recommendation_ai as ai
from studio.recommendations import card_id,report_digest


MODEL="qwen3:4b-instruct"
CODE="def order_total(items):\n    if not items:\n        return 0\n    return sum(items)\n"
ROUTE={"prompt_eval_count":125,"eval_count":9}
def answer(keys):
    return {"model":MODEL,"done":True,"done_reason":"stop",
            "message":{"role":"assistant","content":json.dumps({"anchors":keys})},**ROUTE}


class LocalSuggestionTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        self.source=self.root/"orders.py"
        self.source.write_bytes(CODE.encode())
        self.reply=answer(["S1L2"])
        self.show={"capabilities":["completion"]}
        self.tags=self.enterContext(patch.object(ai.qwen,"models",return_value=[MODEL]))
        self.wire=self.enterContext(patch.object(ai.qwen,"_ollama"))
        self.wire.side_effect=lambda method,_:self.show if method=="show" else self.reply
        self.lock=threading.Lock()
        self.enterContext(patch.object(ai.qwen,"_busy",self.lock))

    def review(self,query="order_total",model=""):
        return ai.run(self.root,query,model)

    def test_strict_contract_source_receipts_canonical_ids_measured_usage(self):
        r=self.review()
        self.assertEqual(set(r),{"version","method","report_hash","model","cards","metrics","context","input_tokens","output_tokens"})
        self.assertEqual((r["input_tokens"],r["output_tokens"],r["method"],r["model"]),(125,9,"local_qwen_anchors",MODEL))
        self.assertEqual(r["metrics"],{"anchor_options":2,"model_invoked":True,"selected":1})
        self.assertEqual([x.args[0] for x in self.wire.call_args_list],["show","chat"])
        body=self.wire.call_args.args[1]
        self.assertNotIn("tools",body)
        self.assertEqual(body["model"],MODEL)
        self.assertFalse(body["stream"])
        self.assertLessEqual(body["options"]["num_ctx"],4096)
        choices=body["format"]["properties"]["anchors"]["items"]["enum"]
        self.assertEqual(choices,["S1L1","S1L2"])
        self.assertEqual({row["anchor"] for row in json.loads(body["messages"][1]["content"])["options"]},set(choices))
        self.assertEqual(r["context"]["budget"],{"limit":3,"max_chars":3000})
        self.assertNotIn("text",r["context"]["sources"][0])
        self.assertNotIn("if not items",json.dumps(r,ensure_ascii=False))
        c=r["cards"][0]
        self.assertEqual(c["kind"],"suggestion")
        self.assertEqual(c["rule"],r["method"])
        self.assertEqual(c["category"],"addition")
        self.assertEqual(c["affected_files"],["orders.py"])
        self.assertEqual(c["evidence"],[{"path":"orders.py","line":2,"end_line":2,"sha256":sha256(CODE.encode()).hexdigest()}])
        self.assertEqual(c["id"],card_id({k:v for k,v in c.items() if k!="id"}))
        self.assertEqual(r["report_hash"],report_digest({k:v for k,v in r.items() if k!="report_hash"}))
        self.wire.reset_mock()
        self.assertTrue(ai.verify_report(self.root,r))
        self.wire.assert_not_called()

    def test_duplicates_by_meaning_keep_first_anchor_and_leave_other_actions(self):
        self.source.write_text("def order_total(items):\n    if not items:\n        raise ValueError()\n    raise TypeError()\n",
                               encoding="utf-8")
        self.reply=answer(["S1L4","S1L3","S1L2"])
        r=self.review()
        self.assertEqual([c["category"] for c in r["cards"]],["change","addition"])
        self.assertEqual([c["evidence"][0]["line"] for c in r["cards"]],[4,2])
        self.assertEqual(r["metrics"]["selected"],2)
        self.assertTrue(ai.verify_report(self.root,r))
        self.reply=answer(["S1L3"])
        same=self.review()["cards"][0]
        self.assertNotEqual(same["id"],r["cards"][0]["id"])
        r["cards"].append(same)
        r["metrics"]["selected"]=3
        r["report_hash"]=report_digest({k:v for k,v in r.items() if k!="report_hash"})
        self.assertFalse(ai.verify_report(self.root,r))

    def test_middle_window_uses_verified_full_file_ast_without_sending_other_lines(self):
        rows=["def total(flag):","    outside_window_value = 10"]+["    pass"]*14+[
            "    points = (","        1,","        2,","    )","    if invoice_preview:",
            "        return 2"]+["    pass"]*20
        self.source.write_text("\n".join(rows)+"\n",encoding="utf-8")
        self.reply=answer(["S1L21"])
        report=self.review("invoice_preview")
        self.assertEqual(report["cards"][0]["evidence"][0]["line"],21)
        self.assertEqual(report["context"]["sources"][0]["line"],19)
        self.assertNotIn("outside_window_value",self.wire.call_args.args[1]["messages"][1]["content"])
        self.assertNotIn("outside_window_value",json.dumps(report))
        self.assertTrue(ai.verify_report(self.root,report))
        original=ai.cm._documents
        def wrong(root,wanted=None):
            for path,sha,text in original(root,wanted):
                yield path,("f"*64 if wanted is not None else sha),text
        self.wire.reset_mock()
        with patch.object(ai.cm,"_documents",side_effect=wrong):
            self.assertFalse(ai.verify_report(self.root,report))
            with self.assertRaises(ValueError): self.review("invoice_preview")
        self.wire.assert_not_called()

    def test_incomplete_window_in_python_docstring_not_a_real_statement(self):
        rows=['"""Docstring']+["example"]*17+["if invoice_preview:","    raise ValueError()",
                                               '"""',"other = 3"]
        self.source.write_text("\n".join(rows)+"\n",encoding="utf-8")
        r=self.review("invoice_preview")
        self.assertEqual(r["metrics"]["anchor_options"],0)
        self.wire.assert_not_called()

    def test_bad_anchors_tools_tokens_output_and_remote_eligibility_fail_closed(self):
        for keys in (["S1L3"],["S2L2"],["S1L2","S1L2"],[True],[{}],{},["S1L1"]*4):
            self.reply=answer(keys)
            with self.assertRaises(ValueError): self.review()
        for bad in ({"done":False},{"done_reason":"length"},{"model":"other"},{"eval_count":True},
                    {"prompt_eval_count":-7},{"message":{"role":"assistant","content":"{}","tool_calls":[{}]}},
                    {"message":{"role":"assistant","content":'{"anchors":[],"anchors":[]}'}},
                    {"message":{"role":"assistant","content":'{"anchors":[],"claim":"tested"}'}}):
            self.reply=answer([])|bad
            with self.assertRaises(ValueError): self.review()
        self.reply=answer([])
        for info in ({"remote_host":"placeholder","capabilities":["completion"]},
                     {"remote_model":"other","capabilities":["completion"]},{"capabilities":["embed"]}):
            self.show=info
            self.wire.reset_mock()
            with self.assertRaises(ValueError): self.review()
            self.assertEqual([x.args[0] for x in self.wire.call_args_list],["show"])
        self.show={"capabilities":["completion"]}
        for model in ("qwen4:cloud","custom:local","qwen3:missing",True,None):
            with self.assertRaises(ValueError): self.review(model=model)

    def test_zero_cards_distinguishes_no_evidence_from_model_abstention(self):
        r=self.review("no_selected_words_match")
        self.assertEqual((r["cards"],r["model"],r["input_tokens"],r["output_tokens"]),([],"",0,0))
        self.assertFalse(r["metrics"]["model_invoked"])
        self.tags.assert_not_called()
        self.wire.assert_not_called()
        self.assertTrue(ai.verify_report(self.root,r))
        self.reply=answer([])
        self.reply.pop("prompt_eval_count")
        r=self.review()
        self.assertEqual(r["cards"],[])
        self.assertEqual((r["input_tokens"],r["output_tokens"]),(None,9)) # unavailable is not fabricated 0
        self.assertTrue(r["metrics"]["model_invoked"])
        self.assertTrue(ai.verify_report(self.root,r))

    def test_stale_during_model_and_after_model_rejected_no_content_in_errors(self):
        def mutate(method,_):
            if method=="show": return self.show
            self.source.write_text("# new evidence\n"+CODE,encoding="utf-8")
            return self.reply
        self.wire.side_effect=mutate
        with self.assertRaises(ValueError): self.review()
        self.assertFalse(self.lock.locked())
        self.wire.side_effect=lambda method,_:self.show if method=="show" else self.reply
        self.source.write_bytes(CODE.encode())
        r=self.review()
        self.source.write_text("# changed\n"+CODE,encoding="utf-8")
        self.assertFalse(ai.verify_report(self.root,r))

    def test_resigned_fabricated_card_metadata_or_anchor_never_validate(self):
        r=self.review()
        for patcher in (lambda c:c.update(issue="Все тесты прошли."),lambda c:c.update(affected_files=["outside.py"]),
                        lambda c:c["evidence"][0].update(line=31),lambda c:c.update(category="change"),
                        lambda c:c.update(unknown="x"),lambda c:c.update(title="title",kind="observed")):
            report=copy.deepcopy(r)
            c=report["cards"][0]
            patcher(c)
            c["id"]=card_id({k:v for k,v in c.items() if k!="id"})
            report["report_hash"]=report_digest({k:v for k,v in report.items() if k!="report_hash"})
            self.assertFalse(ai.verify_report(self.root,report))
        for mutate in (lambda x:x["context"]["sources"][0].update(text="untrusted"),
                       lambda x:x["metrics"].update(selected=True),
                       lambda x:x["metrics"].update(anchor_options=False),
                       lambda x:x.update(input_tokens=True),lambda x:x.update(model="qwen3:cloud"),
                       lambda x:x["context"].update(extra="opaque"),lambda x:x.update(opaque="new"),
                       lambda x:x["cards"].append(x["cards"][0])):
            report=copy.deepcopy(r); mutate(report)
            report["report_hash"]=report_digest({k:v for k,v in report.items() if k!="report_hash"})
            self.assertFalse(ai.verify_report(self.root,report))

    def test_sensitive_inputs_are_never_sent_or_echoed_and_project_is_never_imported(self):
        secret="sk-"+"a"*32
        self.source.write_text("api_key = '"+secret+"'\n"+CODE,encoding="utf-8")
        self.assertFalse(self.review()["metrics"]["model_invoked"])
        self.wire.assert_not_called()
        for q in (secret,"alpha\nbeta"," "+"x"*300,"",True,[]):
            with self.assertRaises(ValueError) as error:self.review(query=q)
            self.assertNotIn(secret,str(error.exception))
        self.source.write_text("raise RuntimeError('must not execute')\n"+CODE,encoding="utf-8")
        self.reply=answer(["S1L3"])
        r=self.review()
        self.assertEqual(r["cards"][0]["evidence"][0]["line"],3)
        self.assertNotIn("must not execute",json.dumps(r))

    def test_lock_no_fallback_and_released_after_invalid_reply(self):
        self.lock.acquire()
        try:
            with self.assertRaises(ValueError): self.review()
            self.wire.assert_not_called()
        finally: self.lock.release()
        self.reply=answer(["wrong"])
        with self.assertRaises(ValueError):self.review()
        self.assertFalse(self.lock.locked())

    def test_javascript_lexical_scope_and_markdown_not_mistaken_for_runtime_proof(self):
        self.source.unlink()
        (self.root/"widget.ts").write_text("export function widget() {\n  if (true) return 1;\n}\n",encoding="utf-8")
        self.reply=answer(["S1L2"])
        r=self.review("widget")
        self.assertIn("не результат разбора",r["cards"][0]["issue"])
        (self.root/"guide.md").write_text("# SetupWidget\nExample\n",encoding="utf-8")
        self.reply=answer(["S1L1"])
        r=self.review("SetupWidget")
        self.assertEqual(r["cards"][0]["category"],"addition")
        self.assertEqual(r["cards"][0]["affected_files"],["guide.md"])
