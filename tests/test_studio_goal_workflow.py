"""End-to-end Goal Engine v0.7 on private synthetic fixtures, no external inference."""
from http.client import HTTPConnection
from pathlib import Path
import json
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from studio.workspace import Workspace
from studio.server import make_server
from studio.mcp import Bridge


class GoalEngineWorkflow(unittest.TestCase):
    def setUp(self):
        td=tempfile.TemporaryDirectory();self.addCleanup(td.cleanup)
        base=Path(td.name).resolve();self.root=base/'fixture';self.other_root=base/'other'
        self.root.mkdir();self.other_root.mkdir()
        self.source=self.root/'settings.py';self.source.write_text('MARKER = 42\n\ndef total(items):\n    if not items:\n        return 0\n    return sum(items)\n',encoding='utf-8')
        (self.other_root/'settings.py').write_text('MARKER = 84\n',encoding='utf-8')
        self.ws=Workspace(base/'test.db');self.folder=self.ws.add(str(self.root))['id'];self.other=self.ws.add(str(self.other_root))['id']
        self.goal=self.ws.save(self.folder,'Fixture goal','Check marker',state='active')
        self.start_server();self.addCleanup(self.stop_server)

    def start_server(self):
        self.server=make_server(Workspace(self.ws.path),0);self.thread=threading.Thread(target=self.server.serve_forever,daemon=True);self.thread.start();self.bridge=Bridge(self.server.server_port)

    def stop_server(self):
        if self.server is not None:
            self.server.shutdown();self.thread.join(5);self.server.server_close();self.server=None

    def call(self, endpoint,payload,browser=True):
        port=self.server.server_port;headers={'X-Studio':'1'}
        if browser:headers|={'Origin':f'http://127.0.0.1:{port}','Sec-Fetch-Site':'same-origin'}
        cx=HTTPConnection('127.0.0.1',port,timeout=20)
        try:cx.request('POST','/api/'+endpoint,json.dumps(payload),headers);resp=cx.getresponse();return resp.status,json.loads(resp.read())
        finally:cx.close()

    def ok(self,endpoint,payload):
        status,result=self.call(endpoint,payload);self.assertEqual(status,200,result);return result

    def create(self,mode='goal',auto=True,steps=None,budget=None):
        steps=steps or [dict(key='read',kind='context',query='MARKER',depends=[],model=''),dict(key='review',kind='recommendations',query='',depends=['read'],model='')]
        budget=budget or dict(max_steps=4,max_attempts=4,max_seconds=60,max_tokens=9000)
        return self.ok('engine/create',dict(folder=self.folder,goal=self.goal['id'],goal_version=self.goal['version'],mode=mode,steps=steps,budget=budget,auto=auto))

    def get(self,run):return self.ok('engine/get',dict(folder=self.folder,run=run))
    def control(self,row,action):return self.ok('engine/control',dict(folder=self.folder,run=row['id'],version=row['version'],action=action))
    def step(self,row):return self.ok('engine/step',dict(folder=self.folder,run=row['id'],version=row['version']))
    def routes(self):return self.ok('router/runs',dict(folder=self.folder))
    def wait(self,run,predicate):
        for _ in range(120):
            row=self.get(run)
            if predicate(row):return row
            time.sleep(.1)
        self.fail(f'Goal did not reach expected state: {row}')

    @patch('studio.qwen.models',return_value=[])
    @patch('studio.deepseek.review')
    def test_autonomous_dag_requires_explicit_activation_and_gated_read(self,cloud,models):
        row=self.create();time.sleep(.6);self.assertEqual(self.routes(),[])
        self.assertEqual(self.call('engine/control',dict(folder=self.folder,run=row['id'],version=row['version'],action='start'),False)[0],403)
        self.assertEqual(self.call('engine/get',dict(folder=self.other,run=row['id']))[0],400)
        active=self.control(row,'start');self.assertEqual(active['id'],row['id'])
        result=self.wait(row['id'],lambda r:r['state']=='completed')
        self.assertEqual(len(self.routes()),2);self.assertEqual({r['plan']['kind'] for r in self.routes()},{'context','recommendations'})
        self.assertTrue(all(r['plan']['external_calls']==0 for r in self.routes()))
        self.assertEqual(self.ws.goals(self.folder),[self.goal]);self.assertEqual(self.source.read_text(encoding='utf-8').splitlines()[0],'MARKER = 42')
        gated=self.bridge.call('studio_goal_run',{'folder':self.folder,'run':row['id']});ticket=gated['ticket'];self.assertEqual(self.bridge.call('studio_collect_disclosure',{'ticket':ticket}),{'status':'pending'});self.ok('disclosure/decide',dict(ticket=ticket,approved=True));self.assertEqual(self.bridge.call('studio_collect_disclosure',{'ticket':ticket})['status'],'released')
        self.stop_server();self.start_server();time.sleep(.5);self.assertEqual(self.get(row['id'])['state'],'completed');self.assertEqual(len(self.routes()),2);cloud.assert_not_called()

    @patch('studio.qwen.models',return_value=[])
    @patch('studio.deepseek.review')
    def test_manual_step_no_auto_cancel_terminal(self,cloud,models):
        row=self.create('manual',False);row=self.control(row,'start');time.sleep(.5);self.assertEqual(self.routes(),[])
        self.step(row);self.wait(row['id'],lambda r:len(self.routes())==1);time.sleep(.5);self.assertEqual(len(self.routes()),1)
        current=self.get(row['id']);cancelled=self.control(current,'cancel');self.assertEqual(cancelled['state'],'cancelled');self.assertNotEqual(self.call('engine/control',dict(folder=self.folder,run=row['id'],version=cancelled['version'],action='resume'))[0],200)
        self.stop_server();self.start_server();time.sleep(.5);self.assertEqual(self.get(row['id'])['state'],'cancelled');self.assertEqual(len(self.routes()),1);cloud.assert_not_called()

    @patch('studio.qwen.models',return_value=[])
    @patch('studio.deepseek.review')
    def test_stale_completed_context_blocks_next_manual_step(self,cloud,models):
        row=self.create('manual',False);row=self.control(row,'start');self.step(row)
        first=self.wait(row['id'],lambda r:r['steps'][0]['state']=='completed')
        self.assertEqual(len(self.routes()),1)
        self.source.write_text('MARKER = 43\n',encoding='utf-8')
        if first['state']=='paused':first=self.control(first,'resume')
        self.step(first)
        halted=self.wait(row['id'],lambda r:r['state']=='halted')
        self.assertEqual(len(self.routes()),1);self.assertEqual(halted['steps'][1]['state'],'pending');cloud.assert_not_called()

    @patch('studio.qwen.models',return_value=[])
    @patch('studio.deepseek.review')
    def test_playbooks_and_no_paid_actions(self,cloud,models):
        books=self.ok('engine/playbooks',{});self.assertEqual({b['id'] for b in books},{'manual','assisted','goal','persistent','audit','economy','local_only'})
        self.assertTrue(all(not b['auto_default'] for b in books))
        for kind in ('review','implement','plan','context_semantic'):
            args=dict(folder=self.folder,goal=self.goal['id'],goal_version=self.goal['version'],mode='goal',auto=True,steps=[dict(key='bad',kind=kind,query='MARKER',depends=[],model='')],budget=dict(max_steps=2,max_attempts=2,max_seconds=60,max_tokens=10000))
            self.assertNotEqual(self.call('engine/create',args)[0],200)
        self.assertEqual(self.routes(),[]);cloud.assert_not_called()

if __name__=='__main__':unittest.main()
