"""v0.6 end-to-end gates with two synthetic projects and fresh server process state."""
from http.client import HTTPConnection
from pathlib import Path
import hashlib
import json
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from studio.workspace import Workspace
from studio.server import make_server
from studio.mcp import Bridge


class MemoryRecoveryWorkflow(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name).resolve()
        self.ws = Workspace(base / 'studio.sqlite3')
        self.root, self.other_root = base / 'first', base / 'second'
        self.root.mkdir(); self.other_root.mkdir()
        self.source = self.root / 'settings.py'
        self.source.write_text('MARKER = 42\n', encoding='utf-8')
        (self.other_root / 'settings.py').write_text('MARKER = 84\n', encoding='utf-8')
        self.folder = self.ws.add(str(self.root))['id']
        self.other = self.ws.add(str(self.other_root))['id']
        self.start_server()
        self.addCleanup(self.stop_server)

    def start_server(self):
        self.server = make_server(Workspace(self.ws.path), 0)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.bridge = Bridge(self.server.server_port)

    def stop_server(self):
        if self.server is not None:
            self.server.shutdown(); self.thread.join(5); self.server.server_close()
            self.server = None

    def call(self, endpoint, payload, browser=True):
        port = self.server.server_port
        headers = {'X-Studio': '1'}
        if browser:
            headers |= {'Origin':f'http://127.0.0.1:{port}', 'Sec-Fetch-Site':'same-origin'}
        cx = HTTPConnection('127.0.0.1', port, timeout=20)
        try:
            cx.request('POST','/api/'+endpoint,json.dumps(payload),headers)
            r=cx.getresponse()
            return r.status,json.loads(r.read())
        finally:
            cx.close()

    def ok(self, endpoint, payload):
        status, value = self.call(endpoint, payload)
        self.assertEqual(status, 200, value)
        return value

    def record(self, **kw):
        args=dict(folder=self.folder,kind='semantic',scope='project',agent='',title='MARKER observation',body='MARKER is 42',evidence=[dict(path='settings.py',line=1,end_line=1,sha256=hashlib.sha256(self.source.read_bytes()).hexdigest())])
        return self.ok('memory/create',args|kw)

    def test_isolation_and_fresh_disclosure(self):
        current=self.record()
        self.record(scope='agent',agent='reader',title='MARKER private reader',body='MARKER reader note',evidence=[])
        self.record(scope='agent',agent='test',title='MARKER private tester',body='MARKER tester note',evidence=[])
        self.record(folder=self.other,title='MARKER other folder',body='MARKER is 84',evidence=[])
        args={'folder':self.folder,'agent':'reader','query':'MARKER'}
        self.assertEqual(self.call('memory/recall',args,False)[0],403)
        recall=self.ok('memory/recall',args)
        blob=json.dumps(recall)
        self.assertIn('MARKER is 42',blob); self.assertIn('MARKER reader note',blob)
        self.assertNotIn('MARKER tester note',blob);self.assertNotIn('MARKER is 84',blob)
        receipt=self.bridge.call('studio_memory_recall',args)
        self.assertNotIn('MARKER is 42',json.dumps(receipt))
        ticket=receipt['ticket']
        self.assertEqual(self.bridge.call('studio_collect_disclosure',{'ticket':ticket}),{'status':'pending'})
        self.ok('disclosure/decide',{'ticket':ticket,'approved':True})
        self.source.write_text('MARKER = 43\n',encoding='utf-8')
        with self.assertRaises(ValueError):
            self.bridge.call('studio_collect_disclosure',{'ticket':ticket})
        new=self.ok('memory/recall',args)
        self.assertNotIn('MARKER is 42',json.dumps(new))
        rows=self.ok('memory/list',{'folder':self.folder})
        self.assertEqual(next(r for r in rows if r['id']==current['id'])['freshness'],'stale')
        self.assertEqual(self.call('memory/create',dict(folder=self.folder,kind='semantic',scope='project',agent='',title='x',body='x'),False)[0],403)

    @patch('studio.deepseek.review')
    @patch('studio.qwen.models',return_value=['qwen3:8b'])
    def test_import_verified_specialist_note(self,models,cloud):
        args=dict(folder=self.folder,kind='specialist_reader',mode='local',preference='qwen',model='qwen3:8b',query='MARKER',external_calls=0)
        preview=self.ok('router/preview',args)
        row=self.ok('router/submit',args|{'request_id':'memory-fixture','approval_hash':preview['approval_hash']})
        for _ in range(120):
            if row['state'] not in ('planned','queued','running'):break
            time.sleep(.05);row=self.ok('router/status',{'folder':self.folder,'run_id':row['id']})
        self.assertEqual(row['state'],'result_ready',row)
        self.assertTrue(row['result']['notes'])
        selection=dict(folder=self.folder,run_id=row['id'],note_index=0,kind='semantic',scope='agent',agent='reader',title='MARKER source note')
        self.assertEqual(self.call('memory/from-run',selection|{'folder':self.other})[0],400)
        self.assertEqual(self.call('memory/from-run',selection,False)[0],403)
        self.assertEqual(self.ok('memory/list',{'folder':self.folder,'scope':'agent','agent':'reader'}),[])
        saved=self.ok('memory/from-run',selection)
        self.assertEqual(saved['freshness'],'current');self.assertEqual(saved['body'],row['result']['notes'][0]['text'])
        self.source.write_text('MARKER = 45\n',encoding='utf-8')
        self.assertEqual(self.call('memory/from-run',selection)[0],400)
        cloud.assert_not_called()

    @patch('studio.deepseek.review')
    def test_restart_goal_session_no_ticket_reuse(self,cloud):
        goal=self.ws.save(self.folder,'Fixture goal','Check marker',state='paused')
        saved=self.ok('sessions/start',{'folder':self.folder,'goal_id':goal['id']})
        self.record()
        ticket=self.bridge.call('studio_session',{'folder':self.folder,'session_id':saved['id']})['ticket']
        self.ok('disclosure/decide',{'ticket':ticket,'approved':True})
        self.stop_server();self.start_server()
        self.assertEqual(self.ws.goals(self.folder),[goal])
        current=self.ok('sessions/get',{'folder':self.folder,'session_id':saved['id']})
        self.assertEqual(current['version'],saved['version'])
        with self.assertRaises(ValueError):
            self.bridge.call('studio_collect_disclosure',{'ticket':ticket})
        self.assertEqual(self.call('sessions/get',{'folder':self.other,'session_id':saved['id']})[0],400)
        self.assertTrue(self.ok('memory/list',{'folder':self.folder}))
        self.ok('sessions/restore',{'folder':self.folder,'session_id':saved['id'],'expected_version':current['version']})
        self.assertEqual(self.ws.goals(self.folder),[goal])
        self.assertEqual(self.ok('router/runs',{'folder':self.folder}),[])
        cloud.assert_not_called()

if __name__ == '__main__':
    unittest.main()
