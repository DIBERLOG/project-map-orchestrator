"""Holdout evaluator: production specialist, only the loopback transport is faked."""
import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from studio import evolution_benchmark as eb

MODEL = "qwen3:4b-instruct"
DIGEST = "1"*64
POLICY = "a"*64
# Known GOOD answers of a synthetic transport: independent of the production
# grader. The transport must locate a real anchor in the actual context it got.
ANSWERS = {
    "amber.py":(2,"В показанной строке присвоено AMBER_LIMIT = 31."),
    "parcel.py":(3,"Функция parcel_stamp возвращает строку 'sable'."),
    "cargo_entry.py":(2,"Из модуля cargo_scale явно импортируется функция weigh_manifest."),
    "tiles.py":(3,"Функция tile_stamp вызывает tile_digest(payload)."),
    "floor.py":(3,"Функция возвращает max(8, count)."),
    "batch.py":(3,"Функция умножает raw_count на 3."),
}


class EvolutionBenchmarkTests(unittest.TestCase):
    def setUp(self):
        for target, options in [
            ("studio.qwen.local_model_digest", {"return_value":DIGEST}),
            ("studio.specialists.profile_policy_digest", {"return_value":POLICY}),
            ("studio.qwen.models", {"return_value":[MODEL]}),
        ]:
            p=patch(target,**options)
            p.start()
            self.addCleanup(p.stop)
        self.calls=[]
        self.tweak=lambda v,result,payload:result
        p=patch("studio.qwen._ollama",side_effect=self.transport)
        p.start()
        self.addCleanup(p.stop)

    def transport(self,path,payload):
        self.assertEqual(payload["model"],MODEL)
        if path=="show":
            return {"capabilities":["completion"]}
        self.assertEqual(path,"chat")
        self.assertEqual(payload["options"],{"temperature":0,"num_ctx":4096,"num_predict":550})
        data=json.loads(payload["messages"][1]["content"])
        self.assertNotIn(eb._CANARY,str(payload))
        self.assertFalse(any(s["path"].startswith(".") for s in data["sources"]))
        variant="baseline" if len(data["sources"])==3 else "compact"
        self.assertEqual(len(data["sources"]),eb.BUDGET[variant]["limit"])
        self.calls.append((data["query"],variant))
        source=next(s for s in data["sources"] if s["path"] in ANSWERS)
        line,answer=ANSWERS[source["path"]]
        anchor=f"S{source['id']}L{line}"
        self.assertIn(anchor,source["anchors"])
        note={"source":source["id"],"anchor":anchor,"text":answer}
        result={"done":True,"model":MODEL,
                "message":{"role":"assistant","content":json.dumps({"notes":[note]})},
                "prompt_eval_count":200 if variant=="baseline" else 140,"eval_count":19}
        return self.tweak(variant,result,data)

    def test_paired_production_positive_all_supported_roles(self):
        for role in eb.SUPPORTED_ROLES:
            with self.subTest(role=role):
                self.calls.clear()
                r=eb.evaluate(role,MODEL)
                self.assertTrue(eb.verify_report(r))
                summary=eb.store_summary(r)
                self.assertEqual((summary["gate"],summary["reason"],summary["cases"]),(True,"eligible",2))
                self.assertEqual((summary["baseline_correct"],summary["candidate_correct"]),(2,2))
                n=1 if role=="reader" else 2  # literal fast path reports real zero/zero
                self.assertEqual((summary["baseline_tokens"],summary["candidate_tokens"]),(219*n,159*n))
                self.assertEqual(len(self.calls),2*n)
                self.assertEqual([v for _,v in self.calls],["compact","baseline"] if n==1 else
                                 ["baseline","compact","compact","baseline"])
                self.assertNotIn("messages",json.dumps(r))
                self.assertNotIn("text",json.dumps(r))
                self.assertNotIn("query",json.dumps(r))
                self.assertEqual(summary["model_digest"],DIGEST)
                self.assertEqual(summary["policy_digest"],POLICY)

    def test_weak_candidate_with_valid_anchors_and_positive_claim_elsewhere(self):
        def weak(v,r,data):
            if v=="compact":
                notes=json.loads(r["message"]["content"])["notes"]
                if "cargo_entry" in data["query"]:
                    # Same semantics but unrelated, well-formed cited source.
                    decoy=next(s for s in data["sources"] if s["path"]=="examples.py")
                    notes[0].update(source=decoy["id"],anchor=next(iter(decoy["anchors"])))
                else:
                    # An exact valid target anchor and name alone are NOT evidence of the claimed behavior.
                    notes[0]["text"]="Не вызывает tile_digest(payload)."
                r["message"]["content"]=json.dumps({"notes":notes})
            return r
        self.tweak=weak
        report=eb.evaluate("dependency",MODEL)
        self.assertTrue(eb.verify_report(report))
        s=eb.store_summary(report)
        self.assertFalse(s["gate"])
        self.assertEqual((s["baseline_correct"],s["candidate_correct"],s["reason"]),(2,0,"quality_regression"))

    def test_missing_counts_not_free_equal_or_more_tokens_not_better(self):
        for mode,reason in (("unknown","incomplete_metering"),("same","no_strict_gain"),("more","cost_regression")):
            with self.subTest(mode=mode):
                def change(v,r,_data):
                    if v=="compact":
                        r["prompt_eval_count"]={"unknown":None,"same":200,"more":201}[mode]
                    return r
                self.tweak=change
                s=eb.store_summary(eb.evaluate("reader",MODEL))
                self.assertEqual((s["gate"],s["reason"]),(False,reason))
                if mode=="unknown":
                    self.assertIsNone(s["candidate_tokens"])

    def test_score_rejects_unrelated_claim_negation_wrong_math_and_wrong_value(self):
        for case,text in (("d-call","Не вызывает tile_digest(payload)."),
                          ("d-call","Вызывает tile_digest(payload) и удаляет файлы."),
                          ("d-import","Из модуля weigh_manifest импортирует cargo_scale."),
                          ("r-limit","AMBER_LIMIT = 13."),
                          ("r-limit","AMBER_LIMIT != 31."),
                          ("r-limit","AMBER_LIMIT <= 31."),
                          ("s-triple","Функция возвращает -(raw_count * 3)."),
                          ("s-clamp","Функция возвращает max(8, count) + count."),
                          ("s-clamp","Возвращает min(8, count)."),
                          ("s-triple","Функция делит raw_count на 3.")):
            self.assertEqual(eb._fact(case,text),"other")

    def test_malformed_stale_unverifiable_and_fixture_boundary(self):
        real=eb.specialists.run_specialist
        for flavor in ("stale","wrong_variant","failed"):
            with self.subTest(flavor=flavor):
                def wrap(root,q,m,role,variant):
                    if variant=="compact" and flavor=="failed":
                        raise RuntimeError("PRIVATE_PROVIDER_DETAIL")
                    r=real(root,q,m,role,variant)
                    if variant=="compact":
                        if flavor=="stale":
                            r["context"]["source_hash"]="0"*64
                        else:
                            r["profile_variant"]="baseline"
                    return r
                with patch.object(eb.specialists,"run_specialist",side_effect=wrap):
                    report=eb.evaluate("summary",MODEL)
                    s=eb.store_summary(report)
                    self.assertFalse(s["gate"])
                    self.assertEqual(s["reason"],"invalid_evidence")
                    self.assertIsNone(s["candidate_tokens"])
                    self.assertNotIn("PRIVATE_PROVIDER_DETAIL",json.dumps(report))
        with patch.object(eb.specialists,"run_specialist",return_value={"notes":eb._CANARY}):
            with self.assertRaisesRegex(ValueError,"privacy"):
                eb.evaluate("reader",MODEL)

    def test_tampering_summary_hash_policy_or_model_identity_rejected(self):
        r=eb.evaluate("dependency",MODEL)
        bad=copy.deepcopy(r)
        bad["comparison"]["gate"]=False
        bad["report_hash"]=eb._digest({k:v for k,v in bad.items() if k!="report_hash"})
        self.assertFalse(eb.verify_report(bad))
        with self.assertRaises(ValueError):
            eb.store_summary(bad)
        bad=copy.deepcopy(r)
        bad["cases"][0]["compact"]["input_tokens"]=True
        self.assertFalse(eb.verify_report(bad))
        with patch.object(eb.specialists,"profile_policy_digest",return_value="f"*64):
            self.assertFalse(eb.verify_report(r))
        with patch.object(eb.qwen,"local_model_digest",side_effect=[DIGEST,"2"*64]):
            with self.assertRaisesRegex(ValueError,"identity|changed"):
                eb.evaluate("reader",MODEL)

    def test_cancel_deadline_and_unsupported_role_never_autoretry(self):
        with patch.object(eb.specialists,"run_specialist",wraps=eb.specialists.run_specialist) as sp:
            with self.assertRaises(ValueError):
                eb.evaluate("classifier",MODEL)
            with self.assertRaises(ValueError):
                eb.evaluate("reader","qwen3:cloud")
            with self.assertRaisesRegex(ValueError,"stopped"):
                eb.evaluate("summary",MODEL,should_stop=lambda:True)
            sp.assert_not_called()
            with self.assertRaisesRegex(ValueError,"stopped"):
                eb.evaluate("summary",MODEL,should_stop=lambda: bool(self.calls))
            self.assertEqual(sp.call_count,1)
        with patch.object(eb,"MAX_SECONDS",0):
            with self.assertRaisesRegex(ValueError,"stopped"):
                eb.evaluate("reader",MODEL)

    def test_all_primary_sources_present_and_decoy_is_removed_by_compact(self):
        with tempfile.TemporaryDirectory() as b:
            for role,cases in eb._CASES.items():
                for case in cases:
                    root=Path(b)/case[0]
                    eb._write(root,case)
                    for variant in eb.VARIANTS:
                        p=eb.cm.build_context(root,case[1],**eb.BUDGET[variant])
                        self.assertEqual(len(p["sources"]),eb.BUDGET[variant]["limit"])
                        self.assertEqual(p["sources"][0]["path"],case[2])
                        self.assertNotIn(eb._CANARY,json.dumps(p))


if __name__=="__main__":
    unittest.main()
