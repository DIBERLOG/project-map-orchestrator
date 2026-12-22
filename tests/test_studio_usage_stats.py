"""Temporary telemetry fixtures only; no live workspaces, model calls, raw user input, or HTTP."""
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from studio import usage_stats as u


class UsageStatsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.path = self.root / "sample.sqlite3"
        self.cx = sqlite3.connect(self.path)
        self.addCleanup(self.cx.close)
        self.cx.executescript("""
            CREATE TABLE folders(id INTEGER PRIMARY KEY, root TEXT, name TEXT);
            INSERT INTO folders VALUES(1,'PRIVATE_PATH','PRIVATE_NAME'),(2,'OTHER_PATH','OTHER_NAME');
            CREATE TABLE studio_router_runs(id INTEGER PRIMARY KEY,folder INTEGER,state TEXT,job_id INTEGER,
                plan TEXT,usage TEXT,result TEXT,query TEXT);
            CREATE TABLE studio_audit_jobs(id INTEGER PRIMARY KEY,folder INTEGER,state TEXT,role TEXT,
                attempts INTEGER,model TEXT,result TEXT,query TEXT);
        """)
        self.hidden = "SYNTHETIC_PRIVATE_RAW_BODY"

    def runrow(self, provider="qwen", action="audit", state="result_ready", usage=None, result=None,
               folder=1, job=None, model="qwen3:4b-instruct", kind=None):
        plan = dict(provider=provider,action=action,kind=kind or action,model=model,reason=self.hidden)
        with self.cx:
            return self.cx.execute("INSERT INTO studio_router_runs(folder,state,plan,usage,result,job_id,query) "
                                   "VALUES(?,?,?,?,?,?,?)", (folder,state,json.dumps(plan),json.dumps(usage),
                                   json.dumps(result),job,self.hidden)).lastrowid

    def job(self, result, *, folder=1, role="reader", state="result_ready", attempts=1, model="qwen3:4b-instruct"):
        with self.cx:
            return self.cx.execute("INSERT INTO studio_audit_jobs(folder,state,role,attempts,model,result,query) "
                                   "VALUES(?,?,?,?,?,?,?)", (folder,state,role,attempts,model,
                                   json.dumps(result),self.hidden)).lastrowid

    def pack(self):
        return dict(version=u.CONTEXT_VERSION, query=self.hidden,sources=[{"text":self.hidden}],
                    source_hash="a"*64, inventory_hash="b"*64, budget={"max_chars":100,"limit":8},
                    metrics={"source_chars":300,"packed_chars":27,"method":"fts5"})

    def test_empty_missing_and_out_of_scope(self):
        self.assertEqual(u.usage_summary(self.path,1)["metrics"]["total_tokens"], dict(sum=None,known=0,unknown=0))
        self.assertIsNone(u.usage_summary(self.path,1)["context"]["packed_chars"])
        for bad in (True,0,3,"1"):
            with self.assertRaises(ValueError):
                u.usage_summary(self.path,bad)
        missing = self.root / "not-present.sqlite3"
        with self.assertRaises(ValueError):
            u.usage_summary(missing,1)
        self.assertFalse(missing.exists())

    def test_linked_jobs_authoritative_and_no_duplicate_or_private_data(self):
        j = self.job(dict(input_tokens=12,output_tokens=4,context=self.pack(),notes=[self.hidden]), attempts=2)
        r1 = self.runrow(job=j,state="queued",usage={"input_tokens":99999,"total_tokens":99999})
        self.runrow(provider="deterministic",action="context",result=self.pack())
        result = u.usage_summary(self.path,1)
        self.assertEqual(result["window"],{"limit":50,"runs":2,"has_more":False})
        self.assertEqual(result["metrics"]["total_tokens"],{"sum":16,"known":2,"unknown":0})
        self.assertEqual(result["metrics"]["input_tokens"]["sum"],12)
        self.assertEqual(result["metrics"]["output_tokens"]["sum"],4)
        self.assertEqual(result["context"],{"packs":2,"source_chars":600,"packed_chars":54,"max_chars":200})
        self.assertEqual(result["prior_attempts_without_counters"],1)
        row = next(r for r in result["recent"] if r["id"] == r1)
        self.assertEqual((row["state"],row["role"],row["total_basis"]),("result_ready","reader","input_plus_output"))
        self.assertEqual({r["name"] for r in result["by_provider"]},{"qwen","deterministic"})
        for value in (self.hidden,"PRIVATE_PATH","PRIVATE_NAME","99999","fingerprint"):
            self.assertNotIn(value,json.dumps(result))

    def test_missing_is_not_zero_and_budget_is_not_a_call(self):
        self.runrow(provider="deepseek",action="review",state="interrupted",usage={"external_calls":None},
                    model="deepseek-flash")
        self.runrow(provider="deepseek",action="review",usage={"total_tokens":56,"external_calls":1},
                    model="deepseek-flash")
        self.runrow(provider="codex",action="handoff",state="handoff_ready")
        self.runrow(provider="qwen",job=self.job({"input_tokens":True,"output_tokens":None}))
        d = u.usage_summary(self.path,1)
        self.assertEqual(d["metrics"]["total_tokens"],dict(sum=56,known=2,unknown=2))
        self.assertEqual(d["metrics"]["input_tokens"],dict(sum=0,known=1,unknown=3))
        self.assertEqual(d["metrics"]["external_calls"],dict(sum=1,known=3,unknown=1))
        self.assertFalse(any("sav" in k for k in d))

    def test_embedding_counts_zero_output_and_linked_canonical_nested_pack(self):
        j = self.job({"input_tokens":19,"context":self.pack()},role="semantic_context",model="embeddinggemma:latest")
        self.runrow(provider="embedding",action="context_semantic",job=j,model="embeddinggemma:latest")
        d = u.usage_summary(self.path,1)
        self.assertEqual((d["recent"][0]["input_tokens"],d["recent"][0]["output_tokens"],d["recent"][0]["total_tokens"]),
                         (19,0,19))
        self.assertEqual(d["recent"][0]["model"],"embeddinggemma:latest")
        self.assertEqual((d["context"]["packs"],d["metrics"]["external_calls"]["sum"]),(1,0))

    def test_foreign_job_and_queued_previous_attempt_never_supply_metrics(self):
        foreign = self.job({"input_tokens":234567,"output_tokens":42,"context":self.pack()}, folder=2)
        self.runrow(job=foreign,usage={"input_tokens":5678,"total_tokens":5678})
        self.runrow(job=self.job({"input_tokens":1111,"context":self.pack()},state="queued"),
                    usage={"total_tokens":1111})
        self.runrow(folder=2,provider="deepseek",action="review",usage={"total_tokens":987654})
        d = u.usage_summary(self.path,1)
        self.assertEqual(d["metrics"]["total_tokens"],dict(sum=None,known=0,unknown=2))
        self.assertEqual(d["context"]["packs"],0)
        self.assertNotIn("234567",json.dumps(d))
        self.assertNotIn("987654",json.dumps(d))

    def test_latest_window_only_and_does_not_change_storage(self):
        for i in range(60):
            self.runrow(provider="deepseek",action="review",usage={"total_tokens":i,"external_calls":1})
        main = self.path.read_bytes()
        result = u.usage_summary(self.path,1)
        self.assertEqual(result["window"],dict(runs=50,limit=50,has_more=True))
        self.assertEqual(result["metrics"]["total_tokens"]["sum"],sum(range(10,60)))
        self.assertEqual([r["id"] for r in result["recent"]],list(range(60,10,-1)))
        self.assertEqual(main,self.path.read_bytes())

    def test_malformed_json_bad_shapes_do_not_return_arbitrary_labels(self):
        j = self.job({"input_tokens": False, "output_tokens": "9", "context":self.pack()|{"version":"future"}},
                     role=self.hidden,model=self.hidden)
        self.runrow(job=j)
        with self.cx:
            self.cx.execute("INSERT INTO studio_router_runs(folder,state,plan,usage,result) "
                            "VALUES(1,'not-a-state','{broken','bad','?')")
        d = u.usage_summary(self.path,1)
        self.assertNotIn(self.hidden,json.dumps(d))
        self.assertEqual(d["metrics"]["input_tokens"]["sum"],None)
        self.assertEqual(d["context"]["packs"],0)
        self.assertTrue(any(x["name"]=="unknown" for x in d["by_model"]))

    def test_only_safe_numeric_benchmark_fields_and_strict_fixture_delta(self):
        folder = self.root / "reports"
        folder.mkdir()
        def fixture(version=3):
            arm = dict(tasks=3,passed=3,completed=3,blocked=0,failed=0,review_input_chars=456,
                       total_observed_tokens=300,quality=[self.hidden]*3)
            return dict(fixture_version="studio-context-abc-v3-anchor-selection" if version==3 else "studio-context-abc-v1",
                        report_version=version,evaluation_status="complete",mode="local_ollama",model="qwen3:4b-instruct",
                        cases=[self.hidden],totals={"A":arm,"B":arm,"C":arm|{"total_observed_tokens":330}},
                        comparison={"strict_fixture_quality_and_metering_gate":True,
                                    "observed_A_minus_C_tokens_on_these_tasks":-30,"savings_claim":True})
        with patch.object(u,"REPORT_DIR",folder):
            (folder/"arbitrary-data.json").write_text(json.dumps(fixture()),encoding="utf-8")
            self.assertIsNone(u.benchmark_summary())
            (folder/"context-abc-real-20261222-000000Z.json").write_text(json.dumps(fixture(2)),encoding="utf-8")
            report = folder/"context-abc-real-v3-20261222-010000Z.json"
            report.write_text(json.dumps(fixture()),encoding="utf-8")
            summary = u.benchmark_summary()
            self.assertTrue(summary["strict_fixture_quality_and_metering_gate"])
            self.assertEqual(summary["observed_A_minus_C_tokens_on_these_tasks"],-30)
            self.assertEqual(summary["report_version"],3)
            self.assertFalse(summary["savings_claim"])
            self.assertNotIn(self.hidden,json.dumps(summary))
            partial = fixture()
            partial["evaluation_status"]="partial"
            partial["totals"]["C"] = partial["totals"]["C"] | dict(completed=2,passed=2,blocked=1)
            report.write_text(json.dumps(partial),encoding="utf-8")
            self.assertFalse(u.benchmark_summary()["strict_fixture_quality_and_metering_gate"])
            self.assertIsNone(u.benchmark_summary()["observed_A_minus_C_tokens_on_these_tasks"])

    def test_independent_bc_gate_requires_same_per_task_quality_and_measured_usage(self):
        quality = ["supported","supported","correct_abstention"]
        arm = dict(tasks=3,completed=3,blocked=0,failed=0,passed=3,quality=quality,
                   total_observed_tokens=1835,review_input_chars=6000)
        data = {"fixture_version":"studio-context-abc-v3-anchor-selection","report_version":3,
                "evaluation_status":"complete","mode":"local_ollama","model":"qwen3:8b",
                "totals":{"A":arm|{"passed":2,"total_observed_tokens":1396},
                          "B":dict(arm),"C":arm|{"total_observed_tokens":1131}},
                "comparison":{"strict_fixture_quality_and_metering_gate":False,
                              "observed_A_minus_C_tokens_on_these_tasks":None}}
        summary = lambda obj: u._benchmark_numbers(obj,"fixture")
        checked = summary(data)
        self.assertFalse(checked["strict_fixture_quality_and_metering_gate"])
        self.assertIsNone(checked["observed_A_minus_C_tokens_on_these_tasks"])
        self.assertTrue(checked["strict_BC_quality_and_metering_gate"])
        self.assertEqual(checked["observed_B_minus_C_tokens_on_these_tasks"],704)
        self.assertFalse(checked["savings_claim"])
        for bad in ({"quality":None}, {"quality":quality[::-1]}, {"quality":["supported"]},
                    {"total_observed_tokens":None}, {"passed":2}):
            changed = data | {"totals":data["totals"] | {"B":arm | bad}}
            self.assertFalse(summary(changed)["strict_BC_quality_and_metering_gate"])
            self.assertIsNone(summary(changed)["observed_B_minus_C_tokens_on_these_tasks"])
        for explicit in ({"strict_BC_quality_and_metering_gate":False},
                         {"observed_B_minus_C_tokens_on_these_tasks":705},
                         {"observed_B_minus_C_tokens_on_these_tasks":True}):
            changed = data | {"comparison":data["comparison"] | explicit}
            self.assertFalse(summary(changed)["strict_BC_quality_and_metering_gate"])
        changed = data | {"comparison":data["comparison"] | {
            "strict_BC_quality_and_metering_gate":True,"observed_B_minus_C_tokens_on_these_tasks":704}}
        self.assertEqual(summary(changed)["observed_B_minus_C_tokens_on_these_tasks"],704)
        for override in ({"mode":"deterministic_fixture"}, {"evaluation_status":"partial"}):
            self.assertIsNone(summary(data | override)["observed_B_minus_C_tokens_on_these_tasks"])
