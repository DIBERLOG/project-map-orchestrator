"""v0.3 acceptance: Router, one shared queue, stale evidence and the MCP disclosure boundary."""
from http.client import HTTPConnection
from contextlib import closing
from pathlib import Path
import json
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from studio.audit_queue import AuditQueue
from studio.context_mode import build_context, citation_manifest
from studio.router import choose_route, SPECIALIST_ROLES, SPECIALIST_KINDS
from studio.server import make_server
from studio.mcp import Bridge
from studio.workspace import Workspace

MODEL='qwen3:4b-instruct'

class ContextRoutes(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base=Path(temp.name)
        self.root=self.base/'repo'; self.root.mkdir()
        self.source=self.root/'fixture.py'; self.source.write_text('def invoice_total():\n    return 17\n',encoding='utf-8')
        self.ws=Workspace(self.base/'studio.db'); self.folder=self.ws.add(str(self.root))['id']
        self.server=make_server(self.ws,0,pmap_path=self.base/'unused.db')
        thread=threading.Thread(target=self.server.serve_forever,daemon=True)
        thread.start()
        def stop():
            self.server.shutdown(); thread.join(3); self.server.server_close()
        self.addCleanup(stop)
        self.bridge=Bridge(self.server.server_port)

    def call(self, endpoint, payload, browser=True):
        port=self.server.server_port
        h={'X-Studio':'1'}
        if browser: h.update({'Origin':f'http://127.0.0.1:{port}','Sec-Fetch-Site':'same-origin'})
        c=HTTPConnection('127.0.0.1',port,timeout=12)
        try:
            c.request('POST','/api/'+endpoint,json.dumps(payload),h)
            r=c.getresponse(); return r.status,json.loads(r.read())
        finally: c.close()

    def submit(self,kind,key):
        args=dict(folder=self.folder,kind=kind,mode='local',preference='auto',model='',query='invoice_total',external_calls=0)
        code,p=self.call('router/preview',args); self.assertEqual(code,200,p)
        code,row=self.call('router/submit',args|{'request_id':key,'approval_hash':p['approval_hash']})
        self.assertEqual(code,200,row); return row

    def status(self,run):
        code,value=self.call('router/status',{'folder':self.folder,'run_id':run})
        self.assertEqual(code,200,value); return value

    @patch('studio.deepseek.review')
    @patch('studio.qwen.models',return_value=[])
    def test_context_is_deterministic_and_stale_ticket_cannot_escape(self,models,cloud):
        row=self.submit('context','context-1'); self.assertEqual(row['state'],'result_ready',row)
        self.assertEqual(row['result']['sources'][0]['path'],'fixture.py')
        self.assertEqual(row['plan']['external_calls'],0)
        self.assertEqual(self.submit('context','context-1')['id'],row['id'])
        pending=self.bridge.call('studio_route_status',{'folder':self.folder,'run_id':row['id']})
        ticket=pending['ticket']; self.assertEqual(self.bridge.call('studio_collect_disclosure',{'ticket':ticket}),{'status':'pending'})
        self.assertEqual(self.call('disclosure/decide',{'ticket':ticket,'approved':True})[0],200)
        self.source.write_text('def invoice_total():\n    return 18\n',encoding='utf-8')
        stale=self.status(row['id']); self.assertTrue(stale['stale']); self.assertIsNone(stale['result'])
        with self.assertRaises(ValueError): self.bridge.call('studio_collect_disclosure',{'ticket':ticket})
        cloud.assert_not_called()

    @patch('studio.deepseek.review')
    @patch('studio.qwen.models',return_value=[MODEL])
    def test_specialists_share_one_durable_worker_and_local_only(self,models,cloud):
        calls=[]
        def pretend(root,query,model,role):
            pack=build_context(root,query); calls.append(role)
            manifest=citation_manifest(pack)
            return {'role':role,'model':model,'context':manifest,'sources':manifest['sources'],'notes':[], 'input_tokens':7,'output_tokens':8}
        with patch('studio.specialists.run_specialist',side_effect=pretend):
            rows=[self.submit(kind,kind) for kind in SPECIALIST_KINDS]
            for i,row in enumerate(rows):
                for _ in range(160):
                    final=self.status(row['id'])
                    if final['state'] not in ('planned','queued','running'):break
                    time.sleep(.05)
                self.assertEqual(final['state'],'result_ready',final)
                self.assertEqual(final['result']['role'],SPECIALIST_ROLES[i]); self.assertEqual(final['usage']['input_tokens'],7)
                self.assertNotIn('text',final['result']['context']['sources'][0])
                self.assertEqual(self.submit(SPECIALIST_KINDS[i],SPECIALIST_KINDS[i])['id'],row['id'])
            self.assertEqual(calls,list(SPECIALIST_ROLES))
            self.assertEqual(self.call('audit/jobs',{'folder':self.folder})[1],[])
            self.assertEqual(self.call('audit/job',{'folder':self.folder,'job_id':rows[0]['job_id']})[0],400)
        cloud.assert_not_called()

    @patch('studio.qwen.models',return_value=[MODEL])
    def test_likely_secret_is_rejected_before_any_queue_or_ledger_write(self,models):
        marker='sk-fixture-NOTREAL000000001'
        data=dict(folder=self.folder,kind='specialist_reader',mode='local',preference='auto',model='',query=marker,external_calls=0)
        self.assertEqual(self.call('router/preview',data)[0],400)
        self.assertEqual(self.call('router/runs',{'folder':self.folder})[1],[])
        self.assertEqual(AuditQueue(self.ws.path).list(self.folder),[])
        self.assertNotIn(marker.encode(),self.ws.path.read_bytes())

    @patch('studio.qwen.models',return_value=[])
    @patch('studio.embedding_context.available',return_value=True)
    @patch('studio.deepseek.review')
    def test_semantic_queue_and_private_usage_endpoint(self,cloud,available,models):
        def fake(root,query,model):
            pack=build_context(root,query)
            return {'mode':'lexical_then_embedding','model':model,'context':pack,'ranking':[{'id':i['id'],'score':0.8} for i in pack['sources']],'input_tokens':42,'output_tokens':0}
        with patch('studio.embedding_context.rerank',side_effect=fake) as embed:
            row=self.submit('context_semantic','semantic');self.assertEqual(row['plan']['provider'],'embedding')
            for _ in range(80):
                done=self.status(row['id'])
                if done['state'] not in ('planned','queued','running'):break
                time.sleep(.05)
            self.assertEqual(done['state'],'result_ready',done);self.assertEqual(done['result']['ranking'][0]['id'],1)
            self.assertEqual(done['usage']['input_tokens'],42);self.assertEqual(done['usage']['output_tokens'],0);embed.assert_called_once()
            self.assertEqual(self.call('usage',{'folder':self.folder},False)[0],403)
            code,usage=self.call('usage',{'folder':self.folder});self.assertEqual(code,200,usage)
            self.assertEqual(usage['metrics']['total_tokens']['sum'],42);self.assertEqual(usage['metrics']['external_calls']['sum'],0)
            self.assertNotIn('invoice_total',json.dumps(usage));self.assertNotIn('return 17',json.dumps(usage))
            self.source.write_text('def invoice_total(): return 18\n',encoding='utf-8');self.assertTrue(self.status(row['id'])['stale'])
        cloud.assert_not_called()

    def test_new_note_anchor_bound_to_exact_file_range(self):
        from studio.router_service import RouterService
        sources=[{'id':1,'line':2,'end_line':5},{'id':2,'line':1,'end_line':4}]
        valid={'source':1,'text':'test observation','anchor':'S1L3','line':3,'end_line':3}
        self.assertTrue(RouterService._note_valid(valid,sources))
        self.assertFalse(RouterService._note_valid(valid|{'anchor':'S2L3'},sources))
        self.assertFalse(RouterService._note_valid(valid|{'line':6,'end_line':6,'anchor':'S1L6'},sources))
        self.assertTrue(RouterService._note_valid({'source':1,'text':'old note'},sources))

    def test_role_policy_never_routes_to_cloud(self):
        for kind in ('context','context_semantic',*SPECIALIST_KINDS):
            for p in ('deepseek','codex'):
                plan=choose_route(kind,'hybrid',p,'',[MODEL],True,True,1)
                self.assertEqual((plan['state'],plan['provider'],plan['external_calls']),('blocked','none',0))
        for kind in SPECIALIST_KINDS:
            plan=choose_route(kind,'hybrid','auto','',[],True,True,1)
            self.assertEqual((plan['provider'],plan['state']),('none','unavailable'))

class QueueMigration(unittest.TestCase):
    def test_legacy_rows_preserved_and_roles_bound_to_idempotency(self):
        with tempfile.TemporaryDirectory() as td:
            root=Path(td); repo=root/'repo'; repo.mkdir(); ws=Workspace(root/'studio.db'); folder=ws.add(str(repo))['id']
            with closing(sqlite3.connect(ws.path)) as cx, cx:
                cx.executescript('''CREATE TABLE studio_audit_jobs (id INTEGER PRIMARY KEY, folder INTEGER NOT NULL REFERENCES folders(id), query TEXT NOT NULL, model TEXT NOT NULL, request_id TEXT NOT NULL,state TEXT NOT NULL,attempts INTEGER NOT NULL DEFAULT 0,result TEXT,error TEXT,created TEXT NOT NULL,updated TEXT NOT NULL,owner TEXT,expires REAL, UNIQUE(folder,request_id));''')
                cx.execute("INSERT INTO studio_audit_jobs(folder,query,model,request_id,state,created,updated) VALUES(?,?,?,?,'queued','now','now')",(folder,'fixture',MODEL,'old'))
            q=AuditQueue(ws.path); self.assertEqual(q.get(folder,1)['role'],'audit')
            q.enqueue(folder,'fixture',MODEL,'new',role='reader')
            with self.assertRaises(ValueError): q.enqueue(folder,'fixture',MODEL,'new',role='test')
            self.assertEqual(q.run_next(lambda f,q,m:{'old':True})['result'],{'old':True})
            self.assertEqual(q.run_next(lambda *a: self.fail(),lambda f,q,m,r:{'role':r})['result'],{'role':'reader'})
            self.assertEqual(AuditQueue(ws.path).get(folder,2)['role'],'reader')

if __name__=='__main__':unittest.main()
