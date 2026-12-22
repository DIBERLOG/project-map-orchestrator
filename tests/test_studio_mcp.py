"""Privacy contract for the stdio bridge; no real checkout data or providers required."""
import http.server
import json
from pathlib import Path
import subprocess
import sys
import threading
import unittest
from unittest.mock import call, patch

from studio import mcp
from studio.disclosure import DisclosureGate


HEALTH = {"app": "intelligence-studio", "root": str(mcp.ROOT)}
TICKET = "token_for_unit_tests"
PRIVATE = "PRIVATE_CONTENT_MUST_NOT_LEAVE_STUDIO"
PMAP_CASES = {
    "studio_pmap_projects": {},
    "studio_pmap_snapshot": {"folder": 1, "project_id": "02468ace13579bdf"},
    "studio_pmap_check": {"folder": 1, "snapshot_id": 1},
}
ROUTER_CASES = {
    "studio_route": {"kind": "review", "mode": "hybrid", "preference": "deepseek", "model": "", "external_calls": 1},
    "studio_route_submit": {"folder": 1, "kind": "architecture", "query": "", "model": "", "request_id": "unit.01:arch"},
    "studio_route_status": {"folder": 1, "run_id": 10},
}
ARCH_CASES = {
    "studio_architecture_focus": {"folder":1,"focus":"src/main.py"},
    "studio_architecture_versions": {"folder":1},
    "studio_architecture_compare": {"folder":1,"before_id":1,"after_id":2},
}
GATED_CASES = {**PMAP_CASES, **ROUTER_CASES, **ARCH_CASES,"studio_recommendations_history":{"folder":1},
               "studio_memory_recall":{"folder":1,"agent":"reader","query":"example"},
               "studio_sessions":{"folder":1}, "studio_session":{"folder":1,"session_id":1},
               "studio_goal_runs":{"folder":1}, "studio_goal_run":{"folder":1,"run":1},
               "studio_worktrees":{"folder":1}, "studio_worktree_reviews":{"folder":1,"worktree":1},
               "studio_evolution":{"folder":1}, "studio_evolution_candidate":{"folder":1,"candidate":1}}
CASES = {
    **GATED_CASES,
    "studio_folders": {},
    "studio_goals": {"folder": 1},
    "studio_history": {"folder": 1, "goal": 9},
    "studio_search": {"folder": 1, "query": "example"},
    "studio_architecture": {"folder": 1},
    "studio_audit": {"folder": 1, "query": "example", "model": "qwen3:4b-instruct"},
}


def request(name, args, ident=1):
    return {"jsonrpc": "2.0", "id": ident, "method": "tools/call",
            "params": {"name": name, "arguments": args}}


class StudioMCPTests(unittest.TestCase):
    def setUp(self):
        self.bridge = mcp.Bridge(4321)

    def test_protocol_and_advertised_tools(self):
        base = {"jsonrpc": "2.0", "id": 1}
        init = mcp.rpc(self.bridge, base | {"method": "initialize", "params": {"protocolVersion": "2025-06-18"}})
        self.assertEqual(init["result"]["protocolVersion"], "2025-06-18")
        self.assertIsNone(mcp.rpc(self.bridge, {"jsonrpc": "2.0", "method": "notifications/initialized"}))
        items = mcp.rpc(self.bridge, base | {"method": "tools/list"})["result"]["tools"]
        self.assertEqual({t["name"] for t in items}, set(CASES) | {"studio_status", "studio_collect_disclosure"})
        self.assertEqual(len(items), 27)
        self.assertFalse(any(t["annotations"]["openWorldHint"] for t in items))

    def test_all_project_tools_request_only(self):
        envelope = {"status": "approval_required", "ticket": TICKET, "message": PRIVATE}
        for name, args in CASES.items():
            with self.subTest(tool=name), patch.object(self.bridge, "request", side_effect=[HEALTH, envelope]) as http:
                self.assertEqual(self.bridge.call(name, args),
                                 {"status": "approval_required", "ticket": TICKET, "message": mcp.APPROVAL_MESSAGE})
                self.assertEqual(http.call_args_list, [call("health"), call("mcp/request", {"name": name, "arguments": args})])

    def test_malformed_request_responses_never_release(self):
        good = {"status": "approval_required", "ticket": TICKET, "message": "review locally"}
        for data in ([{"excerpt": PRIVATE}], {"status": "released", "result": PRIVATE},
                     good | {"result": PRIVATE}, good | {"ticket": "../" + PRIVATE},
                     good | {"ticket": "a" * 129}, good | {"message": [PRIVATE]}, {"error": PRIVATE},
                     ValueError(PRIVATE)):
            for name in ("studio_search", "studio_audit", *GATED_CASES):
                with self.subTest(tool=name, data=type(data)), patch.object(self.bridge, "request", side_effect=[HEALTH, data]) as http:
                    result = mcp.rpc(self.bridge, request(name, CASES[name]))["result"]
                    self.assertTrue(result["isError"])
                    self.assertNotIn(PRIVATE, json.dumps(result))
                    self.assertEqual(http.call_args_list, [call("health"), call("mcp/request", {"name": name, "arguments": CASES[name]})])

    def test_collect_accepts_only_pending_or_exact_released_envelope(self):
        approved = {"status": "released", "result": {"approved_excerpt": "example", "items": [1, 2]}}
        for value in ({"status": "pending"}, approved):
            with patch.object(self.bridge, "request", side_effect=[HEALTH, value]) as http:
                self.assertEqual(self.bridge.call("studio_collect_disclosure", {"ticket": TICKET}), value)
                self.assertEqual(http.call_args_list, [call("health"), call("mcp/collect", {"ticket": TICKET})])
        for bad in ({"status": "pending", "result": PRIVATE}, {"status": "approved", "result": PRIVATE},
                    {"status": "released", "preview": PRIVATE}, approved | {"debug": PRIVATE},
                    {"status": "expired", "error": PRIVATE}, {"status": "denied", "result": PRIVATE},
                    [PRIVATE], ValueError(PRIVATE)):
            with self.subTest(kind=type(bad)), patch.object(self.bridge, "request", side_effect=[HEALTH, bad]):
                reply = mcp.rpc(self.bridge, request("studio_collect_disclosure", {"ticket": TICKET}))["result"]
                self.assertTrue(reply["isError"])
                self.assertNotIn(PRIVATE, json.dumps(reply))

    def test_router_constraints_enforced_before_any_http(self):
        plan = ROUTER_CASES["studio_route"]
        submit = ROUTER_CASES["studio_route_submit"]
        status = ROUTER_CASES["studio_route_status"]
        invalid = [("studio_route", plan | {"external_calls": n}) for n in (False, True, 0.0, -1, 2, "1")]
        invalid += [("studio_route", plan | {k: v}) for k, v in
                    (("kind", "upload"), ("mode", "remote"), ("preference", "online"), ("model", "x" * 161))]
        invalid += [("studio_route_submit", submit | {k: v}) for k, v in (
                    ("kind", "plan"), ("kind", "implement"), ("query", "x" * 301),
                    ("model", "deepseek-flash"), ("model", "qwen3:4b-cloud"), ("model", " "),
                    ("request_id", "../route"), ("request_id", ""), ("request_id", "x" * 129),
                    ("preference", "deepseek"), ("mode", "hybrid"), ("confirmed", True), ("external_calls", 1))]
        invalid += [("studio_route_submit", submit | {"kind": kind, "query": query})
                    for kind in ("search", "audit", "review") for query in ("", " ")]
        invalid += [("studio_route_status", status | {"run_id": n}) for n in (True, 0, -1, 1 << 63)]
        invalid += [("studio_route_approve", {}), ("studio_route_pay", {})]
        for name, args in invalid:
            with self.subTest(name=name, args=args), patch.object(self.bridge, "request") as http:
                self.assertTrue(mcp.rpc(self.bridge, request(name, args))["result"]["isError"])
                http.assert_not_called()
        ok = {"status": "approval_required", "ticket": TICKET, "message": "review"}
        for name, args in (
                ("studio_route", plan | {"external_calls": 0, "kind": "plan", "preference": "codex"}),
                ("studio_route", plan | {"kind": "implement", "mode": "local", "preference": "deterministic"}),
                ("studio_route_submit", submit | {"kind": "audit", "query": "x" * 300,
                                                   "model": "qwen3:4b-instruct", "request_id": "x" * 128})):
            with self.subTest(name=name), patch.object(self.bridge, "request", side_effect=[HEALTH, ok]) as http:
                self.assertEqual(self.bridge.call(name, args)["status"], "approval_required")
                self.assertEqual(http.call_args_list, [call("health"), call("mcp/request", {"name": name, "arguments": args})])

    def test_status_returns_only_whitelisted_provider_models_and_flag(self):
        values = {"models": ["qwen3:4b-instruct"], "deepseek": True, "error": PRIVATE, "remote_model": PRIVATE}
        with patch.object(self.bridge, "request", side_effect=[HEALTH, values]) as http:
            self.assertEqual(self.bridge.call("studio_status", {}), {"models": values["models"], "deepseek": True})
            self.assertEqual(http.call_args_list, [call("health"), call("providers")])
        for bad in (values | {"models": [PRIVATE]}, values | {"deepseek": PRIVATE}, []):
            with patch.object(self.bridge, "request", side_effect=[HEALTH, bad]):
                reply = mcp.rpc(self.bridge, request("studio_status", {}))["result"]
                self.assertTrue(reply["isError"])
                self.assertNotIn(PRIVATE, json.dumps(reply))

    def test_no_approval_preview_or_incorrect_inputs(self):
        for name, args in (("studio_approve", {}), ("studio_preview", {}), ("studio_review", {}),
                           ("studio_goals", {"folder": True}), ("studio_goals", {"folder": -1}),
                           ("studio_search", {"folder": 1, "query": "  " * 200 + "ab"}),
                           ("studio_pmap_projects", {"include_content": True}),
                           ("studio_pmap_snapshot", {"folder": 1, "project_id": "../path"}),
                           ("studio_pmap_snapshot", {"folder": 1, "project_id": ""}),
                           ("studio_pmap_snapshot", {"folder": 1, "project_id": "x" * 129}),
                           ("studio_pmap_snapshot", {"folder": 0, "project_id": "project"}),
                           ("studio_pmap_check", {"folder": 1, "snapshot_id": False}),
                           ("studio_pmap_check", {"folder": 1, "snapshot_id": -1}),
                           ("studio_pmap_approve", {"ticket": TICKET}),
                           ("studio_collect_disclosure", {"ticket": ""}),
                           ("studio_collect_disclosure", {"ticket": "a" * 129}),
                           ("studio_collect_disclosure", {"ticket": "../" + TICKET}),
                           ("studio_collect_disclosure", {"ticket": TICKET, "confirmed": True})):
            with self.subTest(tool=name), patch.object(self.bridge, "request") as http:
                self.assertTrue(mcp.rpc(self.bridge, request(name, args))["result"]["isError"])
                http.assert_not_called()
        with patch.object(self.bridge, "request", return_value={"app": PRIVATE}) as http:
            reply = mcp.rpc(self.bridge, request("studio_folders", {}))["result"]
            self.assertTrue(reply["isError"])
            self.assertNotIn(PRIVATE, json.dumps(reply))
            http.assert_called_once_with("health")

    def test_stdio_entrypoint_and_loopback_http(self):
        seen = []
        # Fixture deliberately requests every gated tool before collection.
        # Production retains its independently tested 16-ticket bound.
        gate = DisclosureGate(max_pending=max(16, len(GATED_CASES)))
        private_result = {"origin": PRIVATE, "nodes": [{"title": "Synthetic example"}]}

        class FakeStudio(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def answer(self, status, value):
                body = json.dumps(value).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                seen.append(("GET", self.path, None))
                self.answer(200, HEALTH if self.path == "/api/health" else {"private": PRIVATE})

            def do_POST(self):
                payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                seen.append(("POST", self.path, payload))
                if self.path == "/api/mcp/request" and payload.get("name") in GATED_CASES:
                    self.answer(200, gate.request(payload["name"], private_result))
                elif self.path == "/api/mcp/collect" and payload["ticket"] != TICKET:
                    try:
                        self.answer(200, gate.collect(payload["ticket"]))
                    except ValueError:
                        self.answer(400, {"error": PRIVATE})
                elif self.path == "/api/mcp/request":
                    self.answer(200, {"status": "approval_required", "ticket": TICKET, "message": PRIVATE})
                else:
                    # An older server may return a verbose error or a 404 for this route.
                    self.answer(404, {"error": PRIVATE})

        with http.server.HTTPServer(("127.0.0.1", 0), FakeStudio) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            def run(calls):
                proc = subprocess.run(
                    [sys.executable, "-B", "-m", "studio.mcp", "--port", str(server.server_port)],
                    cwd=Path(mcp.ROOT).parent, input="".join(json.dumps(x) + "\n" for x in calls),
                    text=True, capture_output=True, timeout=15, check=True)
                self.assertEqual(proc.stderr, "")
                return [json.loads(line)["result"] for line in proc.stdout.splitlines()]

            def read_ok(result):
                self.assertFalse(result.get("isError"), result)
                return json.loads(result["content"][0]["text"])

            try:
                calls = [request("studio_search", CASES["studio_search"]),
                         request("studio_collect_disclosure", {"ticket": TICKET}, 2)]
                calls += [request(name, args, index) for index, (name, args) in enumerate(GATED_CASES.items(), 3)]
                first, second, *receipts = run(calls)
                self.assertEqual(read_ok(first)["status"], "approval_required")
                self.assertTrue(second["isError"])
                self.assertNotIn(PRIVATE, json.dumps([first, second, receipts]))
                tickets = [read_ok(r)["ticket"] for r in receipts]
                collect = [request("studio_collect_disclosure", {"ticket": ticket}, i)
                           for i, ticket in enumerate(tickets, 1)]
                self.assertEqual(list(map(read_ok, run(collect))), [{"status": "pending"}] * len(tickets))
                # Simulate the human-only UI outside MCP. No MCP operation can grant approval.
                for ticket in tickets:
                    self.assertEqual(gate.preview(ticket)["result"], private_result)
                    gate.decide(ticket, True)
                self.assertEqual(list(map(read_ok, run(collect))),
                                 [{"status": "released", "result": private_result}] * len(tickets))
                reused = run(collect)
                self.assertTrue(all(r["isError"] for r in reused))
                self.assertNotIn(PRIVATE, json.dumps(reused))
            finally:
                server.shutdown()
                thread.join(timeout=3)
        posts = [("POST", "/api/mcp/request", {"name": "studio_search", "arguments": CASES["studio_search"]}),
                 ("POST", "/api/mcp/collect", {"ticket": TICKET})]
        posts += [("POST", "/api/mcp/request", {"name": name, "arguments": args}) for name, args in GATED_CASES.items()]
        posts += [("POST", "/api/mcp/collect", {"ticket": ticket}) for ticket in tickets] * 3
        self.assertEqual(seen, [event for post in posts for event in (("GET", "/api/health", None), post)])
