"""Exercise the gate without a model, network, persistent store or real project data."""
from concurrent.futures import ThreadPoolExecutor
import json
from threading import Barrier
import unittest
from unittest.mock import patch

from studio.disclosure import DisclosureGate


class DisclosureTests(unittest.TestCase):
    def setUp(self):
        self.gate = DisclosureGate()
        self.secret = "SYNTHETIC-only-123"
        self.payload = {"query": self.secret, "path": "example/file",
                        "source": [1, False, None, {"tokens": 7}], "label": "Пример"}

    def ticket(self):
        return self.gate.request("studio_search", self.payload)["ticket"]

    def unavailable(self, method, *args):
        with self.assertRaises(ValueError) as error:
            method(*args)
        self.assertEqual(str(error.exception), "Disclosure ticket is unavailable.")
        return str(error.exception)

    def test_request_list_and_pending_disclose_only_allowlisted_metadata(self):
        receipt = self.gate.request("studio_search", self.payload)
        self.assertEqual(set(receipt), {"status", "ticket", "message"})
        self.assertEqual(receipt["status"], "approval_required")
        ticket = receipt["ticket"]
        self.assertRegex(ticket, r"^[A-Za-z0-9_-]{43}$")
        rows = self.gate.list()
        self.assertEqual(len(rows), 1)
        self.assertEqual(set(rows[0]), {"ticket", "action", "state", "created", "expires", "size"})
        self.assertEqual(rows[0]["state"], "pending")
        self.assertEqual(rows[0]["action"], "studio_search")
        self.assertGreater(rows[0]["expires"], rows[0]["created"])
        pending = self.gate.collect(ticket)
        self.assertEqual(pending, {"status": "pending"})
        for value in (self.secret, "example/file", '"source"', '"query"', '"tokens"'):
            self.assertNotIn(value, json.dumps([receipt, rows, pending], ensure_ascii=False))
        self.assertNotEqual(ticket, self.ticket())

    def test_legacy_map_actions_require_preview_approval_and_single_use(self):
        for action in ("studio_pmap_projects", "studio_pmap_snapshot", "studio_pmap_check"):
            with self.subTest(action=action):
                item = {"project_id": self.secret, "links": ["legacy/edge"], "current": False}
                receipt = self.gate.request(action, item)
                ticket = receipt["ticket"]
                self.assertNotIn(self.secret, json.dumps([receipt, self.gate.list()]))
                self.assertEqual(self.gate.collect(ticket), {"status": "pending"})
                preview = self.gate.preview(ticket)
                self.assertEqual(preview["metadata"]["action"], action)
                self.assertEqual(preview["result"], item)
                item["links"].clear()
                self.gate.decide(ticket, True)
                self.assertEqual(self.gate.collect(ticket), {"status": "released", "result": preview["result"]})
                self.unavailable(self.gate.collect, ticket)

    def test_router_actions_disclose_only_the_decided_payload(self):
        for action in ("studio_route", "studio_route_submit", "studio_route_status"):
            with self.subTest(action=action):
                item = {"run_id": 41, "explanation": self.secret, "result": ["local report"]}
                keep = json.loads(json.dumps(item))
                ticket = self.gate.request(action, item)["ticket"]
                self.assertEqual(self.gate.collect(ticket), {"status": "pending"})
                self.assertNotIn(self.secret, json.dumps(self.gate.list()))
                self.gate.decide(ticket, False)
                self.unavailable(self.gate.collect, ticket)
                ticket = self.gate.request(action, item)["ticket"]
                item["result"].clear()
                self.assertEqual(self.gate.preview(ticket)["result"], keep)
                self.gate.decide(ticket, True)
                self.assertEqual(self.gate.collect(ticket), {"status": "released", "result": keep})
                self.unavailable(self.gate.collect, ticket)

    def test_exact_immutable_preview_and_single_collection(self):
        expected = json.loads(json.dumps(self.payload))
        ticket = self.ticket()
        self.payload["source"].clear()
        preview = self.gate.preview(ticket)
        self.assertEqual(preview["metadata"], self.gate.list()[0])
        self.assertEqual(preview["result"], expected)
        size = len(json.dumps(expected, ensure_ascii=False, sort_keys=True,
                              separators=(",", ":")).encode())
        self.assertEqual(preview["metadata"]["size"], size)
        preview["result"]["source"].clear()
        self.assertEqual(self.gate.decide(ticket, True), {"status": "approved"})
        self.assertEqual(self.gate.list()[0]["state"], "approved")
        self.unavailable(self.gate.decide, ticket, True)
        self.assertEqual(self.gate.collect(ticket), {"status": "released", "result": expected})
        self.assertEqual(self.gate.list(), [])
        self.unavailable(self.gate.collect, ticket)
        self.unavailable(self.gate.preview, ticket)

    def test_deny_and_withdraw_forget_payload_and_match_unknown_ticket(self):
        for approved in (False, True):
            ticket = self.ticket()
            if approved:
                self.gate.decide(ticket, True)
            self.assertEqual(self.gate.decide(ticket, False), {"status": "denied"})
            self.assertEqual(self.gate.list(), [])
            for method in (self.gate.collect, self.gate.preview):
                self.assertEqual(self.unavailable(method, ticket),
                                 self.unavailable(method, "x" * 43))
            self.unavailable(self.gate.decide, ticket, True)

    def test_expiry_applies_to_pending_and_approved_despite_wall_clock_rollback(self):
        gate = DisclosureGate(ttl_seconds=0.25, max_pending=2)
        with patch("studio.disclosure.monotonic", return_value=10) as clock:
            a = gate.request("studio_search", self.payload)["ticket"]
            b = gate.request("studio_search", self.payload)["ticket"]
            gate.decide(b, True)
            clock.return_value = 10.25
            with patch("studio.disclosure.time", return_value=0):
                self.assertEqual(gate.list(), [])
                for ticket in (a, b):
                    self.unavailable(gate.collect, ticket)
                    self.unavailable(gate.preview, ticket)
                    self.unavailable(gate.decide, ticket, True)
                self.assertEqual(gate.request("studio_audit", None)["status"], "approval_required")

    def test_capacity_cannot_evict_or_bypass_approved_result(self):
        gate = DisclosureGate(max_pending=1)
        ticket = gate.request("studio_search", "first")["ticket"]
        gate.decide(ticket, True)
        with self.assertRaisesRegex(ValueError, "Too many pending"):
            gate.request("studio_audit", self.payload)
        self.assertEqual(gate.collect(ticket)["result"], "first")
        self.assertEqual(gate.request("studio_audit", self.payload)["status"], "approval_required")

    def test_size_bound_is_utf8_json_bytes_and_is_inclusive(self):
        gate = DisclosureGate(max_bytes=6)
        for value in ("яя!", "яяя", "12345", "\n\n\n", ["12345"], "x" * 200000):
            with self.subTest(value=repr(value)[:20]):
                with self.assertRaisesRegex(ValueError, "size limit"):
                    gate.request("studio_search", value)
        self.assertEqual(gate.list(), [])
        ticket = gate.request("studio_search", "яя")["ticket"]
        self.assertEqual(gate.preview(ticket)["metadata"]["size"], 6)
        self.assertEqual(gate.preview(ticket)["result"], "яя")

    def test_invalid_decisions_actions_and_non_json_cannot_leak_or_grant(self):
        ticket = self.ticket()
        for value in ("true", "false", 1, 0, None, [], {}, self.secret):
            with self.assertRaisesRegex(ValueError, "Decision must"):
                self.gate.decide(ticket, value)
            self.assertEqual(self.gate.collect(ticket), {"status": "pending"})
        for action in (self.secret, "search", [], None):
            with self.assertRaises(ValueError) as exc:
                self.gate.request(action, self.payload)
            self.assertNotIn(self.secret, str(exc.exception))
        cycle = []
        cycle.append(cycle)
        for invalid in ({1: "not a JSON key"}, float("nan"), {1, 2}, cycle, "\ud800"):
            with self.assertRaises(ValueError):
                self.gate.request("studio_audit", invalid)
        self.assertEqual(len(self.gate.list()), 1)
        for unseen in ([], 1, None, self.secret, "", "x" * 4096):
            self.unavailable(self.gate.collect, unseen)

    def test_concurrent_collection_releases_to_exactly_one_caller(self):
        ticket = self.ticket()
        self.gate.decide(ticket, True)
        barrier = Barrier(8)
        def collect(_):
            barrier.wait(timeout=10)
            try:
                return self.gate.collect(ticket)
            except ValueError as exc:
                return str(exc)
        with ThreadPoolExecutor(max_workers=8) as pool:
            outcomes = list(pool.map(collect, range(8)))
        self.assertEqual(outcomes.count({"status": "released", "result": self.payload}), 1)
        self.assertEqual(outcomes.count("Disclosure ticket is unavailable."), 7)

    def test_new_process_store_has_no_old_approvals(self):
        ticket = self.ticket()
        self.gate.decide(ticket, True)
        fresh = DisclosureGate()
        self.assertEqual(fresh.list(), [])
        self.unavailable(fresh.collect, ticket)
