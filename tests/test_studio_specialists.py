"""Synthetic evidence and mocked local generation only: no GPU, remote model or live workspace."""
import copy
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from studio import specialists as sp


MODEL = "qwen3:4b-instruct"
PRIVATE = "SYNTHETIC_PRIVATE_SENTINEL"
EXCERPT = "def alpha_widget():\n    return 17"
DIFF = "--- a/demo.py\n+++ b/demo.py\n@@ -1 +1 @@\n-return 16\n+return 17"
DEPENDENCY = "from example import alpha_widget\ndef demo():\n    return 17"
ITEM = {"source": 1, "text": "The example returns a number.", "anchor": "S1L3"}


def answer(notes=None):
    return {"model": MODEL, "done": True, "done_reason": "stop",
            "message": {"role": "assistant", "content": json.dumps({"notes": [ITEM] if notes is None else notes})},
            "prompt_eval_count": 134, "eval_count": 23}


class SpecialistTests(unittest.TestCase):
    def setUp(self):
        self.root = Path("unused-synthetic-root")
        self.pack = {"version": 1, "source_hash": "1" * 64, "inventory_hash": "2" * 64,
                     "metrics": {}, "budget": {}, "query": "alpha_widget",
                     "sources": [{"id": 1, "path": "demo.py", "line": 2, "end_line": 3,
                                  "sha256": "a" * 64, "text": EXCERPT}]}
        self.cm = Mock()
        self.cm.build_context.return_value = self.pack
        self.cm.verify_context.return_value = True
        self.cm.sensitive_text.side_effect = lambda value: PRIVATE in value
        def manifest(pack):
            value = copy.deepcopy(pack)
            for row in value["sources"]:
                row.pop("text")
            return value
        self.cm.citation_manifest.side_effect = manifest
        self.ctx_patch = patch.object(sp, "_context_module", return_value=self.cm)
        self.ctx_patch.start()
        self.addCleanup(self.ctx_patch.stop)
        self.model_registry = self.enterContext(patch.object(sp.qwen, "models", return_value=[MODEL]))
        self.http = self.enterContext(patch.object(sp.qwen, "_ollama"))
        self.ollama_reply = answer()
        self.show = {"capabilities": ["completion"]}
        self.http.side_effect = lambda method, _: self.show if method == "show" else self.ollama_reply
        self.lock = threading.Lock()
        self.enterContext(patch.object(sp.qwen, "_busy", self.lock))

    def run_role(self, role="reader", model=MODEL, query="alpha_widget"):
        return sp.run_specialist(self.root, query, model, role)

    def source(self, text):
        row = self.pack["sources"][0]
        row.update(text=text, end_line=row["line"]+len(text.split("\n"))-1)

    def test_all_seven_roles_are_distinct_bounded_cited_and_local(self):
        self.assertEqual(set(sp.ROLES), {"reader", "dependency", "summary", "classifier", "diff", "test", "memory"})
        instructions = set()
        for role in sp.ROLES:
            with self.subTest(role=role):
                self.http.reset_mock()
                raw = {"diff": DIFF, "dependency": DEPENDENCY}.get(role, EXCERPT)
                self.source(raw)
                key, lo, hi, snippet = {"diff": ("S1L5-6", 5, 6, "-return 16\n+return 17"),
                                        "dependency": ("S1L2", 2, 2, DEPENDENCY.splitlines()[0])}.get(
                                            role, ("S1L3", 3, 3, "    return 17"))
                self.ollama_reply = answer([ITEM | {"anchor": key}])
                out = self.run_role(role.title())
                self.assertEqual(out["role"], role)
                self.assertEqual(out["method"], "local_qwen_anchors")
                self.assertEqual(out["notes"], [ITEM | {"anchor": key, "line": lo, "end_line": hi}])
                self.assertEqual((out["model"], out["input_tokens"], out["output_tokens"]), (MODEL, 134, 23))
                self.assertNotIn(EXCERPT, json.dumps(out))
                self.assertEqual(set(out["sources"][0]), {"id","path","line","end_line","sha256"})
                self.assertNotIn("text", out["context"]["sources"][0])
                self.assertEqual([x.args[0] for x in self.http.call_args_list], ["show","chat"])
                body = self.http.call_args.args[1]
                self.assertEqual([m["role"] for m in body["messages"]], ["system", "user"])
                visible=json.loads(body["messages"][1]["content"])["sources"][0]
                self.assertEqual(visible["anchors"][key],snippet)
                props=body["format"]["properties"]["notes"]["items"]["properties"]
                self.assertNotIn("evidence",props)
                self.assertEqual(set(props["anchor"]["enum"]),set(visible["anchors"]))
                self.assertFalse(body["stream"])
                self.assertNotIn("tools", body)
                self.assertEqual(body["model"], MODEL)
                instructions.add(body["messages"][0]["content"])
                self.cm.build_context.assert_called_with(self.root, "alpha_widget", max_chars=sp.MAX_CHARS, limit=sp.MAX_SOURCES)
                self.cm.verify_context.assert_called_with(self.root, out["context"])
        self.assertEqual(len(instructions), 7)

    def test_empty_pack_no_generation_or_guess_and_missing_telemetry_not_zero(self):
        self.pack["sources"] = []
        out = self.run_role("diff", model="")
        self.assertEqual((out["notes"],out["sources"],out["input_tokens"],out["output_tokens"]), ([],[],0,0))
        self.model_registry.assert_not_called()
        self.http.assert_not_called()

    def test_no_evidence_is_valid_and_missing_telemetry_is_unknown(self):
        self.ollama_reply = answer([])
        del self.ollama_reply["prompt_eval_count"], self.ollama_reply["eval_count"]
        out = self.run_role("summary", model="")
        self.assertEqual(out["notes"], [])
        self.assertEqual(out["model"], MODEL)
        self.assertEqual((out["input_tokens"],out["output_tokens"]), (None,None))

    def test_diff_abstains_without_complete_before_after_evidence(self):
        for text in (EXCERPT, "alpha changed", "-before\n+after", "@@ -1 +1 @@\n-old\n+new",
                     "--- a/file\n+++ b/file\n@@ -3,5 +3,5 @@\n-old\n+new"):
            self.source(text)
            with self.subTest(text=text):
                out=self.run_role("diff")
                self.assertEqual((out["scope"],out["status"],out["notes"]),("provided_diff_not_git_history","insufficient_evidence",[]))
                self.assertIn("unified diff",out["reason"])
                self.assertEqual(out["output_tokens"],0)
        self.model_registry.assert_not_called()
        self.http.assert_not_called()

    def test_exact_diff_pair_does_not_confuse_filtered_adjacent_lines(self):
        diff = ("# fixture\n--- a/prices.py\n+++ b/prices.py\n@@ -1,2 +1,2 @@\n"
                " def total(x):\n-    return x + 1\n+    return x + 2")
        self.source(diff)
        note = {"source": 1, "text": "The supplied comparison changes 1 to 2.", "anchor":"S1L7-8"}
        self.ollama_reply = answer([note])
        out = self.run_role("diff", query="total")
        self.assertEqual(out["notes"], [note | {"line":7, "end_line":8}])
        for bad in ("S1L7-9","S1L6-8","S1L7","S1L1","S2L7-8","S1L07-8"):
            with self.subTest(anchor=bad), self.assertRaises(ValueError):
                self.ollama_reply = answer([note | {"anchor":bad}])
                self.run_role("diff")
        self.ollama_reply = answer([note])
        for other in ("reader","summary","test","classifier","memory"):
            with self.subTest(role=other), self.assertRaises(ValueError):
                self.run_role(other)
        self.source(diff.replace("@@ -1,2 +1,2 @@", "@@ -1,3 +1,3 @@").replace(
            "-    return x + 1\n+", "-    return x + 1\n # context\n+"))
        with self.assertRaises(ValueError):
            self.run_role("diff")

    def test_reader_quotes_are_source_text_not_model_output(self):
        self.source('FORMAT_CHOICE = "tar.zst"\nvalue = 7')
        self.ollama_reply=answer([{"source":1,"anchor":"S1L2","text":"The chosen archive format is tar.zst."}])
        out=self.run_role("reader",query="Which archive format is selected?")
        self.assertEqual((out["notes"][0]["line"],out["notes"][0]["end_line"]), (2,2))
        query=json.loads(self.http.call_args.args[1]["messages"][1]["content"])
        self.assertEqual(query["sources"][0]["anchors"]["S1L2"],'FORMAT_CHOICE = "tar.zst"')
        self.ollama_reply=answer([{"source":1,"text":"A quote.","evidence":r'FORMAT_CHOICE = \"tar.zst\"'}])
        with self.assertRaises(ValueError):
            self.run_role("reader")

    def test_static_literal_lookup_is_generic_and_runs_no_model(self):
        for name,value in (("DRIFT_LIMIT","27"),("BLUE_UNIT","'mph'"),("WidgetEnabled","False"),("UNKNOWN_VALUE","None")):
            with self.subTest(name=name):
                self.source(f"# Local setting\n{name} = {value}")
                result=self.run_role("reader",query=f"What is the value of {name}?")
                note=result["notes"][0]
                self.assertEqual(result["method"],"deterministic_literal")
                self.assertEqual((result["input_tokens"],result["output_tokens"]),(0,0))
                self.assertEqual((note["source"],note["anchor"],note["line"],note["end_line"]),(1,"S1L3",3,3))
                self.assertIn(f"{name} = {value}",note["text"])
        self.http.assert_not_called()
        self.model_registry.assert_not_called()
        self.cm.verify_context.side_effect=[True,False]
        with self.assertRaises(ValueError):
            self.run_role("reader",query="UNKNOWN_VALUE")
        self.http.assert_not_called()

    def test_unresolved_ambiguous_sensitive_or_comparative_literals_not_auto_answered(self):
        for content,query in (("MAX_SIZE = 7\nMAX_SIZE = 14","MAX_SIZE"),
                              ("MAX_SIZE = compute_size()","MAX_SIZE"),
                              ("MAX_SIZE = 7","Why is the value of MAX_SIZE set here?"),
                              ("API_TOKEN = 24","What is the value of API_TOKEN?")):
            with self.subTest(query=query):
                # Prevent any generation: absence of the static fast path is being tested.
                self.source(content)
                self.model_registry.side_effect=ValueError("test model disabled")
                with self.assertRaises(ValueError):
                    self.run_role("reader",query=query)
                self.assertFalse(self.lock.locked())
                self.http.assert_not_called()

    def test_anchor_catalog_bound_and_no_acceptance_of_omitted_line(self):
        self.source("\n".join(f"v{i} = {i}" for i in range(40)))
        anchors=sp._anchors("summary",{1:self.pack["sources"][0]},"v38")
        self.assertEqual(len(anchors),sp.ANCHORS_PER_SOURCE)
        self.assertIn("S1L40",anchors)
        missing=next(f"S1L{n}" for n in range(2,42) if f"S1L{n}" not in anchors)
        self.ollama_reply=answer([ITEM|{"anchor":missing}])
        with self.assertRaises(ValueError):
            self.run_role("summary",query="v38")

    def test_dependency_static_evidence_only_and_no_edges_from_unrelated_prose(self):
        self.source('description = "from example import alpha_widget"')
        out=self.run_role("dependency")
        self.assertEqual((out["scope"],out["status"]),("static_reference_only","insufficient_evidence"))
        self.http.assert_not_called()
        self.source(DEPENDENCY)
        self.ollama_reply = answer()  # quote "return 17" exists in the source but not an explicit dependency.
        with self.assertRaises(ValueError):
            self.run_role("dependency")

    def test_validation_precedes_generation_and_shared_lock_is_respected(self):
        for role,model,query in [("admin",MODEL,"term"),("reader","not-local","term"),("reader","qwen:cloud","term"),
                                 ("reader",MODEL," "),("reader",MODEL,"q"*301),("reader",MODEL,PRIVATE)]:
            with self.subTest(role=role), self.assertRaises(ValueError) as err:
                self.run_role(role,model,query)
            self.assertNotIn(PRIVATE,str(err.exception))
        self.cm.build_context.assert_not_called()
        self.lock.acquire()
        try:
            with self.assertRaisesRegex(ValueError,"busy"):
                self.run_role()
        finally:
            self.lock.release()
        self.model_registry.assert_not_called()
        self.http.assert_not_called()

    def test_remote_alias_unavailable_model_tool_only_and_provider_errors_fail_closed(self):
        for models,show in (([],self.show),(["qwen:other"],self.show),([MODEL],{"capabilities":["tools"]}),
                            ([MODEL],{"capabilities":["completion"],"remote_model":"private"}),
                            ([MODEL],{"capabilities":["completion"],"remote_host":"not-local"})):
            with self.subTest(models=models), self.assertRaises(ValueError):
                self.model_registry.return_value = models
                self.show = show
                self.http.reset_mock()
                self.run_role()
            self.assertNotIn("chat",[x.args[0] for x in self.http.call_args_list])
            self.assertFalse(self.lock.locked())
        self.model_registry.side_effect = ValueError(PRIVATE)
        with self.assertRaises(ValueError) as err:
            self.run_role()
        self.assertNotIn(PRIVATE,str(err.exception))
        self.assertFalse(self.lock.locked())

    def test_malformed_source_or_secret_is_never_passed_to_model(self):
        valid = self.pack["sources"][0]
        for patch_row in ({"id":True},{"id":2},{"line":0},{"end_line":1},{"sha256":"wrong"},
                          {"path":"../escape.py"},{"path":"C:/synthetic.py"},{"text":PRIVATE},
                          {"path":PRIVATE+".py"},{"text":"x"*(sp.MAX_CHARS+1)}):
            with self.subTest(fields=list(patch_row)),self.assertRaises(ValueError) as err:
                self.pack["sources"]=[valid | patch_row]
                self.run_role()
            self.assertNotIn(PRIVATE,str(err.exception))
        self.http.assert_not_called()

    def test_stale_evidence_before_inference_or_while_generating_drops_all_notes(self):
        for results, chats in (([False],0),([True,False],1)):
            with self.subTest(results=results), self.assertRaises(ValueError):
                self.cm.verify_context.side_effect=results
                self.http.reset_mock()
                self.run_role()
            self.assertEqual(sum(call.args[0]=="chat" for call in self.http.call_args_list),chats)
            self.assertFalse(self.lock.locked())

    def test_wrong_citations_or_invalid_provider_output_never_yield_partial_notes(self):
        cases = [[ITEM | {"source":2}], [ITEM | {"source":True}], [ITEM | {"text":PRIVATE}],
                 [ITEM | {"text":"oversized" * 100}], [ITEM | {"anchor":"not in this file"}],
                 [ITEM | {"anchor":True}], [ITEM | {"anchor":[]}], [ITEM | {"anchor":"multi\nline"}], [ITEM | {"unexpected":7}],
                 [ITEM,ITEM], [ITEM,ITEM | {"source":0}], [ITEM]*4]
        for notes in cases:
            self.ollama_reply=answer(notes)
            with self.subTest(notes=len(notes)),self.assertRaises(ValueError) as err:
                self.run_role()
            self.assertNotIn(PRIVATE,str(err.exception))
        for bad in (answer()|{"done":False},answer()|{"done_reason":"length"},answer()|{"model":"different"},
                    answer()|{"eval_count":True},answer()|{"prompt_eval_count":-17},
                    answer()|{"message":{"content":'{"notes":[],"notes":[]}' }},
                    answer()|{"message":{"content":'{"notes":[],"extra":1}' }},
                    answer()|{"message":{"content":'{"notes":[]}',"tool_calls":[{}]}},
                    answer()|{"message":{"content":'not JSON: '+PRIVATE}},
                    answer()|{"message":{"content":"x"*10000}}):
            self.ollama_reply=bad
            with self.subTest(kind=type(bad)),self.assertRaises(ValueError) as err:
                self.run_role()
            self.assertNotIn(PRIVATE,str(err.exception))
            self.assertFalse(self.lock.locked())

    def test_model_cannot_cite_text_from_a_different_source(self):
        self.pack["sources"].append({"id":2,"path":"other.py","line":3,"end_line":3,
                                     "sha256":"b"*64,"text":"return 25"})
        self.ollama_reply=answer([ITEM | {"source":2}])
        with self.assertRaises(ValueError):
            self.run_role()

    def test_real_context_manifest_detects_edit_without_model_or_live_data(self):
        from studio import context_mode
        self.ctx_patch.stop()
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            target=root/"demo.py"
            target.write_text(EXCERPT+"\n", encoding="utf-8")
            self.ollama_reply=answer([ITEM | {"anchor":"S1L2"}])
            out=sp.run_specialist(root,"alpha_widget",MODEL,"test")
            self.assertEqual(out["notes"][0]["source"],1)
            self.assertTrue(context_mode.verify_context(root,out["context"]))
            self.assertNotIn("text",out["context"]["sources"][0])
            target.write_text("def alpha_widget():\n    return 18\n", encoding="utf-8")
            self.assertFalse(context_mode.verify_context(root,out["context"]))
