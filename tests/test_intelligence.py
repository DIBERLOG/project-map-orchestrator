import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from studio import qwen, deepseek, sources
from studio.workspace import Workspace, StaleGoal
from studio.server import make_server

ROOT = Path(__file__).resolve().parents[1]

MODEL = 'qwen3:4b-instruct'
TAG = {'name': MODEL, 'details': {'family': 'qwen3', 'format': 'gguf'}}


class LocalReview(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        repo = self.root / 'repo'
        repo.mkdir()
        (repo / 'example.py').write_text('def parse(): pass', encoding='utf-8')
        (repo / '.env').write_text('parse=private', encoding='utf-8')
        self.repo = repo
        self.store = Workspace(self.root / 'test.db')
        self.project = self.store.add(str(repo))['id']
        self.args = {'query': 'parse', 'model': MODEL}

    @patch('studio.qwen._ollama')
    def test_only_installed_local_models(self, api):
        api.return_value = {'models': [TAG, TAG, TAG | {'name': 'qwen:cloud'},
            TAG | {'name': 'qwen:other', 'remote_host': 'remote'},
            TAG | {'name': 'embeddinggemma:latest'}, TAG | {'name': 'qwen:empty', 'details': {}}]}
        self.assertEqual(qwen.models(), [MODEL])
        with self.assertRaises(ValueError):
            qwen.audit(self.repo, **(self.args | {'model': 'qwen:cloud'}))
        self.assertTrue(all(call.args == ('tags',) for call in api.call_args_list))

    @patch('studio.qwen._ollama')
    def test_no_matches_no_inference(self, api):
        self.assertEqual(qwen.audit(self.repo, **(self.args | {'query': 'unknown'})),
                         {'sources': [], 'cards': []})
        api.assert_not_called()

    @patch('studio.qwen._ollama')
    def test_review_only_returns_grounded_drafts(self, api):
        response = {key: {'source': 1, 'proposal': '<img>', 'check': 'test'} for key in qwen.CATEGORIES}
        api.side_effect = [{'models': [TAG]}, {'capabilities': ['completion']},
                           {'done': True, 'message': {'content': json.dumps(response)}}]
        result = qwen.audit(self.repo, **self.args)
        self.assertEqual(len(result['cards']), 3)
        self.assertEqual(len(result['sources']), 1)
        self.assertEqual(result['sources'][0]['path'], 'example.py')
        self.assertNotIn('private', str(api.call_args))
        self.assertEqual(self.store.goals(self.project), [])

    @patch('studio.qwen._ollama')
    def test_remote_alias_rejected_and_lock_released(self, api):
        api.side_effect = [{'models': [TAG]}, {'capabilities': ['completion'], 'remote_model': 'outside'}]
        with self.assertRaises(ValueError):
            qwen.audit(self.repo, **self.args)
        self.assertEqual(api.call_count, 2)
        self.assertFalse(qwen._busy.locked())

    def test_reject_incomplete_or_invented_citations(self):
        for number in (True, 0, 2, '1'):
            data = {k: {'source': number, 'proposal': 'a', 'check': 'b'} for k in qwen.CATEGORIES}
            with self.assertRaises(ValueError):
                qwen._parse({'done': True, 'message': {'content': json.dumps(data)}}, [{}])
        with self.assertRaises(ValueError):
            qwen._parse({'done': True, 'message': {'content': 'not json'}}, [{}])

    def test_cached_hooks_and_installer_do_nothing(self):
        env = dict(os.environ, PROJECT_MAP_DB=str(self.root / 'forbidden.db'),
                   USERPROFILE=str(self.root), HOME=str(self.root))
        for filename in ('capture.py', 'install_capture.py'):
            run = subprocess.run([sys.executable, str(ROOT / filename)], env=env, input=b'invalid',
                                 check=True, capture_output=True)
            if filename == 'capture.py':
                self.assertEqual(json.loads(run.stdout), {})
        self.assertFalse((self.root / 'forbidden.db').exists())
        self.assertFalse((self.root / '.codex/hooks.json').exists())
        self.assertEqual(json.loads((ROOT / 'hooks/hooks.json').read_text())['hooks'], {})


class ExternalReview(unittest.TestCase):
    @patch('studio.deepseek.http.client.HTTPSConnection')
    def test_requests_require_key_consent_and_no_obvious_secrets(self, connection):
        for args in [('', 'text', True), ('key', 'text', 1), ('key', 'text', False),
                     ('key', 'TOKEN=secret', True), ('key', 'x'*4001, True)]:
            with self.assertRaises(ValueError):
                deepseek.review(*args)
        connection.assert_not_called()

    @patch('studio.deepseek.http.client.HTTPSConnection')
    def test_send_only_confirmed_text(self, connection):
        response = connection.return_value.getresponse.return_value
        response.status = 200
        response.read.return_value = json.dumps({'choices': [{'message': {'content': 'OK'}, 'finish_reason': 'stop'}],
                                                 'usage': {'total_tokens': 13}}).encode()
        result = deepseek.review('fixture-key', 'review', True)
        self.assertEqual(result['tokens'], 13)
        connection.assert_called_once_with('api.deepseek.com', timeout=60)
        method, path, body, headers = connection.return_value.request.call_args.args
        self.assertEqual((method, path), ('POST', '/chat/completions'))
        self.assertEqual(json.loads(body)['messages'], [{'role': 'user', 'content': 'review'}])
        self.assertNotIn(b'fixture-key', body)
        self.assertEqual(headers['Authorization'], 'Bearer fixture-key')

    @patch('studio.deepseek.http.client.HTTPSConnection')
    def test_no_retry_or_error_body_disclosure(self, connection):
        response = connection.return_value.getresponse.return_value
        response.status = 429
        with self.assertRaisesRegex(ValueError, '429'):
            deepseek.review('fixture-key', 'review', True)
        connection.return_value.request.assert_called_once()
        response.read.assert_not_called()
        connection.return_value.close.assert_called_once()


class StudioTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.database = self.root / 'workspace.sqlite3'
        self.ledger = Workspace(self.database)
        self.folder = self.ledger.add(str(self.root))['id']

    def test_goal_resume_across_restart_with_conflict_and_history(self):
        self.assertEqual(self.ledger.add(str(self.root))['id'], self.folder)
        goal = self.ledger.save(self.folder, 'Ship', 'Review', 'Tests pass')
        paused = self.ledger.save(self.folder, 'Ship', 'Verify', 'Tests pass', 'paused', goal['id'], 1)
        fresh = Workspace(self.database)
        self.assertEqual(fresh.goals(self.folder), [paused])
        with self.assertRaises(StaleGoal):
            fresh.save(self.folder, 'Ship', 'Overwrite', goal=goal['id'], version=1)
        fresh.save(self.folder, 'Ship', 'Verify', 'Tests pass', 'active', goal['id'], 2)
        rows = fresh.history(self.folder, goal['id'])
        self.assertEqual([r['state'] for r in rows], ['active', 'paused', 'active'])
        self.assertEqual([r['step'] for r in rows], ['Verify', 'Verify', 'Review'])

    def test_folder_isolation_and_validation(self):
        (self.root / 'second').mkdir()
        other = self.ledger.add(str(self.root / 'second'))['id']
        goal = self.ledger.save(self.folder, 'Ship', 'Review')
        self.assertEqual(self.ledger.history(other, goal['id']), [])
        self.assertEqual(self.ledger.goals(other), [])
        with self.assertRaises(StaleGoal):
            self.ledger.save(other, 'Other', 'Update', goal=goal['id'], version=1)
        for args in [('', 'Review'), ('Test', 'x'*3001), ('Test', 'ticket', '', 'invalid')]:
            with self.assertRaises(ValueError):
                self.ledger.save(other, *args)

    def test_architecture_skips_invalid_python_and_deduplicates(self):
        pkg = self.root / 'mod'
        pkg.mkdir()
        (pkg / '__init__.py').write_text('')
        (pkg / 'sub.py').write_text('def example(): pass')
        (pkg / 'helper.py').write_text('from . import sub\nfrom .sub import example')
        (self.root / 'main.py').write_text('import os\nfrom mod import helper')
        (self.root / 'bad.py').write_text('class %')
        graph = sources.architecture(self.root)
        self.assertEqual(len(graph['links']), 2)
        self.assertIn({'source':'mod/helper.py', 'target':'mod/sub.py', 'line':1}, graph['links'])
        self.assertEqual(graph['skipped'], ['bad.py'])
        self.assertEqual(graph['nodes']['mod/sub.py'][0]['name'], 'example')

    def test_loopback_endpoints_and_remote_guard(self):
        from http.client import HTTPConnection
        from threading import Thread
        server = make_server(self.ledger, 0)
        t = Thread(target=server.serve_forever, daemon=True)
        t.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        conn = HTTPConnection('127.0.0.1', server.server_port, timeout=5)
        self.addCleanup(conn.close)
        browser = {'X-Studio':'1', 'Origin':f'http://127.0.0.1:{server.server_port}',
                   'Sec-Fetch-Site':'same-origin'}
        for headers, status in [({},403),({'X-Studio':'1','Origin':'https://example.org'},403),
                                ({'X-Studio':'1','Host':'untrusted.invalid'},403),({'X-Studio':'1'},403),
                                (browser,400)]:
            conn.request('POST','/api/review',json.dumps({'text':'test','confirmed':True}),headers)
            res = conn.getresponse()
            self.assertEqual(res.status,status)
            res.read()
        conn.request('POST','/api/save',json.dumps({'folder':self.folder,'title':'Build','step':'test'}),browser)
        res = conn.getresponse()
        self.assertEqual(res.status,200)
        self.assertEqual(json.loads(res.read())['version'],1)
        self.assertEqual(self.ledger.goals(self.folder)[0]['title'],'Build')
