"""Studio PMAP integration: scoped read-only snapshots, disclosure, and stale detection."""
from http.client import HTTPConnection
import json
from pathlib import Path
import tempfile
import threading
import unittest

from core import Store
from studio.mcp import Bridge
from studio.server import make_server
from studio.workspace import Workspace


class PMAPWorkflowTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base=Path(tmp.name)
        self.repo=base/'repo'
        self.repo.mkdir()
        (self.repo/'main.py').write_text('def example(): return 1\n',encoding='utf-8')
        self.original=base/'legacy.sqlite3'
        self.legacy=Store(self.original)
        self.project=self.legacy.create_project('Legacy fixture',str(self.repo))['id']
        self.node=self.legacy.create_node(self.project,'task','Private legacy fixture','synthetic task body',criteria='fixture check')
        other=base/'elsewhere'
        other.mkdir()
        self.other=self.legacy.create_project('Other legacy fixture',str(other))['id']
        self.ws=Workspace(base/'studio.sqlite3')
        self.folder=self.ws.add(str(self.repo))['id']
        self.other_folder=self.ws.add(str(other))['id']
        self.server=make_server(self.ws,0,pmap_path=self.original)
        threading.Thread(target=self.server.serve_forever,daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def call(self, endpoint, payload, browser=True):
        port=self.server.server_port
        headers={'X-Studio':'1'}
        if browser:
            headers|={'Origin':f'http://127.0.0.1:{port}','Sec-Fetch-Site':'same-origin'}
        client=HTTPConnection('127.0.0.1',port,timeout=10)
        try:
            client.request('POST','/api/'+endpoint,json.dumps(payload),headers)
            res=client.getresponse()
            return res.status,json.loads(res.read())
        finally:
            client.close()

    def test_saved_snapshot_dedup_and_legacy_unchanged(self):
        existing=self.legacy.snapshot(self.project)
        status,result=self.call('pmap/projects',{})
        self.assertEqual(status,200)
        self.assertIn(self.project,[p['id'] for p in result])
        self.assertEqual(self.call('pmap/projects',{},False)[0],403)
        status,linked=self.call('pmap/add',{'project_id':self.project})
        self.assertEqual(status,200)
        self.assertEqual(linked['id'],self.folder)
        status,record=self.call('pmap/snapshot',{'folder':self.folder,'project_id':self.project})
        self.assertEqual(status,200,record)
        self.assertEqual(record['payload']['project']['id'],self.project)
        self.assertEqual(record['payload']['nodes'][0]['title'],'Private legacy fixture')
        self.assertEqual(self.call('pmap/snapshot',{'folder':self.folder,'project_id':self.project})[1]['id'],record['id'])
        self.assertEqual(self.call('pmap/snapshot',{'folder':self.other_folder,'project_id':self.project})[0],400)
        self.assertEqual(self.call('pmap/open',{'folder':self.other_folder,'snapshot_id':record['id']})[0],400)
        self.assertTrue(self.call('pmap/check',{'folder':self.folder,'snapshot_id':record['id']})[1]['fresh'])
        self.assertEqual(self.legacy.snapshot(self.project),existing)

    def test_freshness_source_and_legacy_independent(self):
        _,record=self.call('pmap/snapshot',{'folder':self.folder,'project_id':self.project})
        (self.repo/'main.py').write_text('def example(): return 2\n',encoding='utf-8')
        status,stale=self.call('pmap/check',{'folder':self.folder,'snapshot_id':record['id']})
        self.assertEqual(status,200,stale)
        self.assertFalse(stale['fresh'])
        self.assertFalse(stale['source_fresh'])
        self.assertTrue(stale['payload_fresh'])
        _,new=self.call('pmap/snapshot',{'folder':self.folder,'project_id':self.project})
        self.assertNotEqual(new['id'],record['id'])
        self.legacy.update_node(self.node['id'],self.node['version'],title='Changed legacy task')
        _,stale=self.call('pmap/check',{'folder':self.folder,'snapshot_id':new['id']})
        self.assertTrue(stale['source_fresh'])
        self.assertFalse(stale['payload_fresh'])
        _,old=self.call('pmap/open',{'folder':self.folder,'snapshot_id':record['id']})
        self.assertEqual(old['payload']['nodes'][0]['title'],'Private legacy fixture')

    def test_mcp_snapshot_summary_requires_exact_disclosure(self):
        bridge=Bridge(self.server.server_port)
        pending=bridge.call('studio_pmap_snapshot',{'folder':self.folder,'project_id':self.project})
        self.assertEqual(pending['status'],'approval_required')
        self.assertNotIn('Private legacy fixture',json.dumps(pending))
        ticket=pending['ticket']
        self.assertEqual(bridge.call('studio_collect_disclosure',{'ticket':ticket}),{'status':'pending'})
        status,preview=self.call('disclosure/preview',{'ticket':ticket})
        self.assertEqual(status,200)
        self.assertIn('Private legacy fixture',json.dumps(preview['result']))
        self.assertNotIn('synthetic task body',json.dumps(preview['result']))
        self.assertEqual(self.call('disclosure/decide',{'ticket':ticket,'approved':True})[0],200)
        self.assertEqual(bridge.call('studio_collect_disclosure',{'ticket':ticket})['result'],preview['result'])
        with self.assertRaises(ValueError):
            bridge.call('studio_collect_disclosure',{'ticket':ticket})
