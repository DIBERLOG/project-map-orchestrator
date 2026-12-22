"""Matrix for the pure Studio planner; the tests require no models, commands or keys."""
from itertools import product
import unittest

from studio.router import choose_route


class RouterTests(unittest.TestCase):
    def plan(self, **kw):
        base = dict(kind="audit", mode="local", preference="auto", model="",
                    models=["qwen3:8b", "qwen3:4b-instruct"],
                    deepseek_ready=True, codex_ready=True, external_calls=1)
        return choose_route(**(base | kw))

    def test_contract_matrix_safety_invariants(self):
        providers = ("auto", "deterministic", "qwen", "deepseek", "codex")
        for kind, mode, pref, budget, ds, cx in product(
                ("search","architecture","audit","review","implement","plan"),
                ("local","hybrid"), providers, (0,1), (False,True), (False,True)):
            with self.subTest(kind=kind, mode=mode, pref=pref, budget=budget, ds=ds, cx=cx):
                r = self.plan(kind=kind, mode=mode, preference=pref, external_calls=budget,
                              deepseek_ready=ds, codex_ready=cx)
                self.assertEqual(set(r), {"kind","mode","preference","provider","action","state",
                                          "reason","code","model","requires_approval","external_calls","alternatives"})
                self.assertEqual((r["kind"], r["mode"], r["preference"]), (kind, mode, pref))
                self.assertEqual(r["requires_approval"], r["state"] == "needs_approval")
                self.assertTrue(r["code"] and r["reason"])
                self.assertLessEqual(r["external_calls"], budget)
                self.assertTrue(all(set(alt) == {"provider","action","state","reason","code"}
                                    and alt["reason"] and alt["code"] for alt in r["alternatives"]))
                if r["state"] in ("blocked", "unavailable"):
                    self.assertEqual((r["provider"], r["action"], r["model"], r["external_calls"]),
                                     ("none", "none", "", 0))
                if r["provider"] in ("codex","deepseek"):
                    self.assertEqual((mode,pref,r["state"]), ("hybrid",r["provider"],"needs_approval"))
                if r["provider"] == "deepseek":
                    self.assertTrue(ds)
                    self.assertEqual((r["action"],r["external_calls"]), ("review",1))
                if r["provider"] == "codex":
                    self.assertTrue(cx)
                    self.assertEqual((r["action"],r["external_calls"]), ("handoff",0))
                if r["state"] == "ready":
                    self.assertIn(r["provider"], ("deterministic","qwen"))
                    self.assertEqual(r["external_calls"], 0)

    def test_search_and_architecture_never_require_models(self):
        for kind in ("search", "architecture"):
            for mode in ("local","hybrid"):
                for pref in ("auto","deterministic"):
                    r = self.plan(kind=kind, mode=mode, preference=pref, models=[], external_calls=0)
                    self.assertEqual((r["provider"],r["action"],r["state"]), ("deterministic",kind,"ready"))
                for cloud in ("deepseek","codex"):
                    self.assertEqual(self.plan(kind=kind, mode=mode, preference=cloud)["state"],"blocked")

    def test_auto_audit_and_review_are_local_deterministic_choices(self):
        for kind in ("audit","review"):
            r = self.plan(kind=kind, mode="hybrid", models=["qwen3:8b","qwen3:4b-instruct","qwen3:8b"])
            self.assertEqual((r["provider"],r["action"],r["model"]), ("qwen","audit","qwen3:4b-instruct"))
            other = self.plan(kind=kind, mode="hybrid", models=["qwen3:4b-instruct","qwen3:8b"])
            self.assertEqual(r, other)
            r = self.plan(kind=kind, mode="hybrid", model="qwen3:8b")
            self.assertEqual(r["model"], "qwen3:8b")

    def test_missing_model_never_substitutes_local_or_remote_model(self):
        for pref in ("qwen","auto"):
            for mode in ("local","hybrid"):
                r = self.plan(preference=pref, mode=mode, model="qwen2.5-coder:7b")
                self.assertEqual((r["state"],r["code"],r["external_calls"]),
                                 ("unavailable","model_unavailable",0))
                r = self.plan(preference=pref, mode=mode,
                              models=["embeddinggemma:latest","qwen3-embedding:4b","qwen-reranker:2b"])
                self.assertEqual((r["state"],r["code"],r["provider"]), ("unavailable","no_local_qwen","none"))

    def test_deepseek_needs_requested_mode_provider_budget_and_review_of_text(self):
        for kind in ("audit", "review"):
            r = self.plan(kind=kind, mode="hybrid", preference="deepseek", models=[])
            self.assertEqual((r["provider"],r["state"],r["external_calls"]), ("deepseek","needs_approval",1))
            self.assertTrue(r["model"])
            for kw, code in (({"external_calls":0},"external_budget_zero"),
                             ({"deepseek_ready":False},"deepseek_unavailable"),
                             ({"mode":"local"},"local_only")):
                args = dict(kind=kind, mode="hybrid", preference="deepseek") | kw
                blocked = self.plan(**args)
                self.assertEqual((blocked["code"],blocked["provider"],blocked["external_calls"]), (code,"none",0))

    def test_handoff_is_manual_does_not_spend_or_claim_model_execution(self):
        for kind in ("implement","plan","review"):
            r = self.plan(kind=kind, mode="hybrid", preference="codex", external_calls=0)
            self.assertEqual((r["provider"],r["action"],r["model"],r["state"],r["external_calls"]),
                             ("codex","handoff","","needs_approval",0))
            r = self.plan(kind=kind, mode="hybrid", preference="codex", codex_ready=False)
            self.assertEqual((r["state"],r["provider"]), ("unavailable","none"))
        for kind in ("implement","plan"):
            r = self.plan(kind=kind, mode="hybrid")
            self.assertEqual((r["code"],r["state"]), ("manual_choice_required","blocked"))
            self.assertTrue(any(x["provider"] == "codex" and x["state"] == "needs_approval"
                                for x in r["alternatives"]))
            self.assertEqual(self.plan(kind=kind)["code"],"no_local_executor")

    def test_invalid_or_remote_tags_types_and_budgets_are_rejected(self):
        bad = {"kind": ("", {}, []), "mode": ("cloud",False),
               "preference": ("Auto",None), "model": (None,False,"qwen3:cloud","qwen3:8b\n","/model"),
               "models": (None,(),[{}],["qwen3:cloud"],["qwen3:8b "] ,["qwen3:8b"]*257,
                          ["qwen3:8b", "https://example.test/a"]),
               "external_calls": (True,False,-1,2,"1",1.0), "deepseek_ready":(0,1,"yes"),
               "codex_ready": (None, "false")}
        for key, values in bad.items():
            for value in values:
                with self.subTest(key=key, val=repr(value)[:40]), self.assertRaises(ValueError):
                    self.plan(**{key:value})
