"""End-to-end HTTP gates and durable audit flow, on an isolated local workspace."""
from http.client import HTTPConnection
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from studio.audit_queue import AuditQueue
from studio.server import make_server
from studio.workspace import Workspace


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        repo = root / 'fixture'
        repo.mkdir()
        (repo / 'main.py').write_text('MARKER_PRIVATE = "synthetic-only"\n', encoding='utf-8')
        self.ws = Workspace(root / 'studio.sqlite3')
        self.folder = self.ws.add(str(repo))['id']
        self.server = make_server(self.ws, 0)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def call(self, endpoint, payload=None, browser=False, origin=None):
        port = self.server.server_port
        headers = {'X-Studio': '1'}
        if browser:
            headers |= {'Origin': origin or f'http://127.0.0.1:{port}', 'Sec-Fetch-Site': 'same-origin'}
        client = HTTPConnection('127.0.0.1', port, timeout=5)
        try:
            client.request('GET' if payload is None else 'POST', '/api/' + endpoint,
                           None if payload is None else json.dumps(payload), headers)
            response = client.getresponse()
            return response.status, json.loads(response.read())
        finally:
            client.close()

    def test_old_direct_mcp_cannot_read_or_decide(self):
        self.assertEqual(self.call('folders')[0], 403)
        self.assertEqual(self.call('search', {'folder': self.folder, 'query': 'MARKER_PRIVATE'})[0], 403)
        self.assertEqual(self.call('disclosure/preview', {'ticket': 'does-not-exist'})[0], 403)
        self.assertEqual(self.call('disclosure/decide', {'ticket': 'does-not-exist', 'approved': True})[0], 403)
        self.assertEqual(self.call('mcp/request', {'name': 'studio_review', 'arguments': {} })[0], 400)

    def test_exact_release_once_from_browser(self):
        status, pending = self.call('mcp/request', {'name': 'studio_search',
                    'arguments': {'folder': self.folder, 'query': 'MARKER_PRIVATE'}})
        self.assertEqual(status, 200)
        self.assertEqual(pending['status'], 'approval_required')
        self.assertNotIn('synthetic-only', json.dumps(pending))
        ticket = pending['ticket']
        self.assertEqual(self.call('mcp/collect', {'ticket': ticket}), (200, {'status': 'pending'}))
        status, rows = self.call('disclosures', {}, True)
        self.assertEqual(status, 200)
        self.assertNotIn('synthetic-only', json.dumps(rows))
        self.assertEqual(self.call('disclosure/preview', {'ticket': ticket}, True, 'https://other.invalid')[0], 403)
        status, preview = self.call('disclosure/preview', {'ticket': ticket}, True)
        self.assertEqual(status, 200)
        self.assertIn('synthetic-only', json.dumps(preview['result']))
        self.assertEqual(self.call('disclosure/decide', {'ticket': ticket, 'approved': 'true'}, True)[0], 400)
        self.assertEqual(self.call('disclosure/decide', {'ticket': ticket, 'approved': True}, True)[0], 200)
        status, released = self.call('mcp/collect', {'ticket': ticket})
        self.assertEqual(status, 200)
        self.assertEqual(released, {'status': 'released', 'result': preview['result']})
        self.assertEqual(self.call('mcp/collect', {'ticket': ticket})[0], 400)

    def test_denial_and_idempotent_queue_local_only(self):
        _, ticket = self.call('mcp/request', {'name':'studio_folders','arguments':{}})
        self.assertEqual(self.call('disclosure/decide', {'ticket':ticket['ticket'],'approved':False}, True)[0], 200)
        self.assertEqual(self.call('mcp/collect', {'ticket':ticket['ticket']})[0], 400)
        expected = {'model':'qwen3:4b-instruct','sources':[],'cards':[]}
        with patch('studio.qwen.models', return_value=['qwen3:4b-instruct']), patch('studio.qwen.audit', return_value=expected) as local, patch('studio.deepseek.review') as cloud:
            args = {'folder':self.folder,'query':'example','model':'qwen3:4b-instruct','request_id':'fixture-01'}
            status, job = self.call('audit/enqueue', args, True)
            self.assertEqual(status, 200)
            _, same = self.call('audit/enqueue', args, True)
            self.assertEqual(job['id'], same['id'])
            for _ in range(50):
                _, jobs = self.call('audit/jobs', {'folder':self.folder}, True)
                if jobs[0]['state'] == 'result_ready':
                    break
                time.sleep(.1)
            self.assertEqual(jobs[0]['state'], 'result_ready')
            self.assertEqual(jobs[0]['result'], expected)
            self.assertEqual(AuditQueue(self.ws.path).get(self.folder, job['id'])['result'], expected)
            local.assert_called_once()
            cloud.assert_not_called()
            self.assertEqual(self.call('audit/jobs', {'folder':self.folder})[0], 403)
