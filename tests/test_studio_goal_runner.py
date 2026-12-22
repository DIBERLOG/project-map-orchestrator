"""Temporary production Router + GoalEngine integration; never contacts any model."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from studio import context_mode
from studio.audit_queue import AuditQueue
from studio.goal_engine import GoalEngine
from studio.goal_runner import GoalRunner, RESERVE, build_playbook, playbooks
from studio.router_service import RouterService
from studio.workspace import Workspace


class RunnerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        self.root = base / "fixture"
        self.root.mkdir()
        self.src = self.root / "example.py"
        self.src.write_text("LIMIT = 12\ndef example():\n    return LIMIT\n", encoding="utf-8")
        self.ws = Workspace(base / "fixture.sqlite3")
        self.f = self.ws.add(str(self.root))["id"]
        self.g = self.ws.save(self.f, "Fixture", "Review example", "Review the evidence.")
        self.jobs = AuditQueue(self.ws.path)
        self.router = RouterService(self.ws, self.jobs)
        self.engine = GoalEngine(self.ws)
        self.runner = GoalRunner(self.ws, self.router, self.engine)
        for target, options in [
            ("studio.qwen.models", {"return_value": ["qwen3:4b-instruct"]}),
            ("studio.qwen._ollama", {"side_effect": AssertionError("no sockets")}),
            ("studio.deepseek.review", {"side_effect": AssertionError("no external review")}),
        ]:
            p = patch(target, **options)
            p.start()
            self.addCleanup(p.stop)

    def plan(self, mode, auto=False, ops=None, budget=None):
        p = build_playbook(mode, "example")
        if ops:
            p["steps"] = [dict(key="s"+str(i), query="example", model="", kind=k,
                           depends=[] if i == 0 else ["s"+str(i-1)]) for i, k in enumerate(ops)]
            p["budget"] = dict(max_steps=len(ops), max_attempts=len(ops),
                               max_seconds=300, max_tokens=sum(RESERVE[k] for k in ops))
        p["auto"] = auto
        if budget is not None:
            p["budget"].update(budget)
        return self.engine.create(self.f, self.g["id"], self.g["version"], **p)

    def start(self, row):
        return self.runner.control(self.f, row["id"], row["version"], "start")

    def click(self, row):
        return self.runner.tick(self.f, row["id"], manual=True, version=row["version"])

    def count(self):
        with self.ws.transaction() as cx:
            return cx.execute("SELECT COUNT(*) FROM studio_router_runs").fetchone()[0]

    def test_templates_independent_and_local(self):
        self.assertEqual(len(playbooks()), 7)
        for t in playbooks():
            p = build_playbook(t["id"], "example", "qwen3:4b-instruct")
            self.assertFalse(p["auto"])
            self.assertEqual(p["budget"]["max_tokens"], sum(RESERVE[s["kind"]] for s in p["steps"]))
            self.assertTrue(all(s["query"] == "example" for s in p["steps"]))
            self.plan(t["id"])
        first = playbooks()
        first[0]["steps"].clear()
        self.assertTrue(playbooks()[0]["steps"])
        for args in [("other", "xx"), ("goal", "\n"), ("goal", "abc", "qwen3:cloud"),
                     ("goal", "example", "deepseek:latest"), ("goal", "password=secretvalue123")]:
            with self.assertRaises(ValueError):
                build_playbook(*args)
        self.assertEqual(self.count(), 0)

    def test_no_start_without_owner_and_no_worker_click_for_manual(self):
        row = self.plan("manual")
        self.runner.tick_active()
        self.assertEqual(self.click(row)["state"], "ready")
        row = self.start(row)
        self.runner.tick_active()
        self.assertEqual(self.count(), 0)
        row = self.click(row)
        self.assertEqual(row["state"], "completed")
        self.assertEqual(row["steps"][0]["state"], "completed")
        self.assertEqual(self.count(), 1)
        self.runner.tick_active()
        self.assertEqual(self.click(row)["state"], "completed")
        self.assertEqual(self.count(), 1)

    def test_concurrent_clicks_current_version_only_one_step(self):
        row = self.start(self.plan("goal"))
        def attempt(_):
            try:
                return self.click(row)
            except ValueError:
                return None
        with ThreadPoolExecutor(max_workers=5) as pool:
            outcomes = list(pool.map(attempt, range(5)))
        self.assertEqual(sum(r is not None for r in outcomes), 1)
        self.assertEqual(self.count(), 1)

    def test_prior_source_changed_blocks_next_step_without_submission(self):
        row = self.start(self.plan("economy", auto=True))
        self.runner.tick_active()
        self.assertEqual(self.count(), 1)
        self.src.write_text("LIMIT = 99\ndef example(): return LIMIT\n", encoding="utf-8")
        self.runner.tick_active()
        row = self.engine.get(self.f, row["id"])
        self.assertEqual(row["state"], "halted")
        self.assertEqual(row["steps"][1]["state"], "pending")
        self.assertEqual(self.count(), 1)

    def test_real_queue_single_submit_shared_worker_and_known_usage(self):
        row = self.start(self.plan("assisted", ops=["specialist_reader", "context"]))
        row = self.click(row)
        self.assertEqual(row["steps"][0]["state"], "linked")
        self.assertEqual(self.count(), 1)
        self.runner.tick_active()
        self.runner.tick_active()
        self.assertEqual(len(self.jobs.list(self.f)), 1)
        def local(folder, query, model, role):
            self.assertEqual((self.f, "example", "reader"), (folder, query, role))
            meta = context_mode.citation_manifest(context_mode.build_context(self.root, query))
            return {"role": role, "sources": meta["sources"], "context": meta, "notes": [],
                    "input_tokens": 23, "output_tokens": 7}
        self.jobs.run_next(None, specialist=local)
        self.runner.tick_active()
        row = self.engine.get(self.f, row["id"])
        self.assertEqual([s["state"] for s in row["steps"]], ["completed", "pending"])
        self.assertEqual(self.count(), 1)
        self.assertEqual(row["usage"]["known_tokens"], 30)
        self.assertEqual(row["state"], "paused")
        self.assertEqual(row["stop_reason"], "awaiting_approval")
        row = self.runner.control(self.f, row["id"], row["version"], "resume")
        self.assertEqual(self.click(row)["state"], "completed")

    def test_unknown_usage_after_gpu_stops_not_zero(self):
        row = self.click(self.start(self.plan("goal", ops=["specialist_reader", "context"])))
        def local(_folder, q, _model, role):
            meta = context_mode.citation_manifest(context_mode.build_context(self.root, q))
            return {"role": role, "sources": meta["sources"], "context": meta, "notes": [], "input_tokens": 7}
        self.jobs.run_next(None, specialist=local)
        self.runner.tick_active()
        row = self.engine.get(self.f, row["id"])
        self.assertEqual(row["state"], "halted")
        self.assertEqual(row["steps"][0]["state"], "ambiguous")
        self.assertEqual(row["usage"]["tokens"], 4646)
        self.assertEqual(row["usage"]["known_tokens"], 0)
        self.assertEqual(row["usage"]["unknown_attempts"], 1)
        self.assertEqual(row["steps"][1]["state"], "pending")
        self.assertEqual(self.count(), 1)

    def test_budget_preflight_never_reaches_queue(self):
        row = self.start(self.plan("goal", ops=["specialist_reader"], budget={"max_tokens": 4645}))
        row = self.click(row)
        self.assertEqual(row["state"], "halted")
        self.assertEqual(self.count(), 0)
        self.assertEqual(self.jobs.list(self.f), [])

    def test_pause_cancel_recover_cancel_only_owned_jobs(self):
        for command in ("pause", "cancel", "recover"):
            with self.subTest(command=command):
                row = self.click(self.start(self.plan("goal", ops=["specialist_reader"])))
                route_id = row["steps"][0]["route_id"]
                job = self.router.status(self.f, route_id)["job_id"]
                unrelated = self.jobs.enqueue(self.f, "separate", "qwen3:4b-instruct",
                                              "other-" + command, role="reader")
                if command == "recover":
                    self.assertGreaterEqual(GoalRunner(self.ws, self.router, self.engine).recover(), 1)
                else:
                    self.runner.control(self.f, row["id"], row["version"], command)
                self.assertEqual(self.jobs.get(self.f, job)["state"], "cancelled")
                self.assertEqual(self.jobs.get(self.f, unrelated["id"])["state"], "queued")
                self.runner.tick_active()
                after = self.engine.get(self.f, row["id"])
                self.assertNotEqual(after["steps"][0]["state"], "pending")
                self.assertEqual(self.router.status(self.f, route_id)["state"], "cancelled")

    def test_crash_without_receipt_never_replays_even_after_restart(self):
        row = self.start(self.plan("goal", auto=True))
        step = self.engine.claim(self.f, row["id"], row["version"], manual=True)
        self.assertEqual(step["state"], "reserved")
        restarted = GoalRunner(self.ws, self.router, GoalEngine(self.ws))
        restarted.recover()
        restarted.tick_active()
        row = self.engine.get(self.f, row["id"])
        self.assertEqual(row["steps"][0]["state"], "ambiguous")
        self.assertEqual(self.count(), 0)

    def test_crash_after_router_commit_reuses_receipt_without_resubmitting(self):
        row = self.start(self.plan("goal", auto=True))
        step = self.engine.claim(self.f, row["id"], row["version"], manual=True)
        receipt = self.router.local_submit(self.f, step["kind"], step["query"], step["model"], step["request_id"])
        restarted = GoalRunner(self.ws, self.router, GoalEngine(self.ws))
        restarted.recover()
        with patch.object(self.router, "local_submit", side_effect=AssertionError("replay")):
            restarted.tick_active()
        row = self.engine.get(self.f, row["id"])
        self.assertEqual(row["steps"][0]["route_id"], receipt["id"])
        self.assertEqual(row["steps"][0]["state"], "completed")
        self.assertEqual(row["state"], "paused")
        self.assertEqual(self.count(), 1)

    def test_forged_receipt_input_never_used_or_cancelled(self):
        row = self.start(self.plan("goal", auto=True, ops=["specialist_reader"]))
        step = self.engine.claim(self.f, row["id"], row["version"], manual=True)
        other = self.router.local_submit(self.f, step["kind"], "different topic", "", step["request_id"])
        restarted = GoalRunner(self.ws, self.router, GoalEngine(self.ws))
        restarted.recover()
        restarted.tick_active()
        row = self.engine.get(self.f, row["id"])
        self.assertEqual(row["steps"][0]["state"], "ambiguous")
        self.assertEqual(self.jobs.get(self.f, other["job_id"])["state"], "queued")
        self.assertEqual(self.count(), 1)


if __name__ == "__main__":
    unittest.main()
