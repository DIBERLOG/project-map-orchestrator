"""End-to-end Router: local queue, exact paid consent, and gated MCP tools."""
from http.client import HTTPConnection
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from studio.mcp import Bridge
from studio.server import make_server
from studio.workspace import Workspace


class RouterWorkflow(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base=Path(tmp.name)
        repo=base/'fixture'
        repo.mkdir()
        (repo/'main.py').write_text('def example(): return 1\n',encoding='utf-8')
        self.ws=Workspace(base/'test.sqlite3')
        self.folder=self.ws.add(str(repo))['id']
        self.server=make_server(self.ws,0,key='fixture-key',pmap_path=base/'unused.sqlite')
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

    def input(self, kind='audit',mode='local',preference='auto',query='example',external_calls=0,model=''):
        return dict(folder=self.folder,kind=kind,mode=mode,preference=preference,model=model,query=query,external_calls=external_calls)

    def prepare(self, data, request_id='r1', confirmed=False):
        status,preview=self.call('router/preview',data)
        self.assertEqual(status,200,preview)
        return preview, data|{'request_id':request_id,'approval_hash':preview['approval_hash'],'confirmed':confirmed}

    def wait_result(self, run_id):
        for _ in range(60):
            status,row=self.call('router/status',{'folder':self.folder,'run_id':run_id})
            self.assertEqual(status,200,row)
            if row['state'] not in ('planned','queued','running'):
                return row
            time.sleep(.1)
        self.fail('Router job did not finish in time.')

    @patch('studio.qwen.models',return_value=['qwen3:4b-instruct'])
    @patch('studio.deepseek.review')
    @patch('studio.qwen.audit',return_value={'model':'qwen3:4b-instruct','sources':[],'cards':[],'input_tokens':7,'output_tokens':9})
    def test_one_queue_for_web_and_mcp_local_requests(self, local, cloud, models):
        p,args=self.prepare(self.input())
        self.assertEqual(p['plan']['provider'],'qwen')
        status,route=self.call('router/submit',args)
        self.assertEqual(status,200,route)
        result=self.wait_result(route['id'])
        self.assertEqual(result['state'],'result_ready')
        self.assertEqual(result['usage']['input_tokens'],7)
        self.assertEqual(result['result']['output_tokens'],9)
        self.assertEqual(self.call('router/submit',args)[1]['id'],route['id'])
        local.assert_called_once()
        cloud.assert_not_called()
        status,rows=self.call('router/runs',{'folder':self.folder})
        self.assertEqual(status,200)
        self.assertNotIn('result',rows[0])
        self.assertNotIn('example',json.dumps(rows))
        bridge=Bridge(self.server.server_port)
        ticket=bridge.call('studio_route_submit',{'folder':self.folder,'kind':'audit','query':'example','model':'','request_id':'mcp-local'})
        self.assertEqual(ticket['status'],'approval_required')
        self.assertEqual(bridge.call('studio_collect_disclosure',{'ticket':ticket['ticket']}),{'status':'pending'})
        self.assertEqual(self.call('router/submit',args,False)[0],403)
        with self.assertRaises(ValueError):
            bridge.call('studio_route_submit',{'folder':self.folder,'kind':'implement','query':'example','model':'','request_id':'no-external'})
        # Poll journal for second local task so worker completes before mock is released.
        for _ in range(50):
            _,rows=self.call('router/runs',{'folder':self.folder})
            if len(rows)==2 and rows[0]['state']=='result_ready':
                break
            time.sleep(.1)
        self.assertEqual(rows[0]['state'],'result_ready')
        self.assertEqual(local.call_count,2)
        cloud.assert_not_called()

    @patch('studio.qwen.models',return_value=[])
    @patch('studio.deepseek.review',return_value={'model':'deepseek-flash','answer':'Fixture answer','tokens':17})
    def test_paid_budget_confirmation_hash_and_exact_once(self, external, models):
        query='Synthetic review text'
        data=self.input(kind='review',mode='hybrid',preference='deepseek',query=query,external_calls=0)
        p,args=self.prepare(data,confirmed=True)
        self.assertEqual(p['plan']['state'],'blocked')
        self.assertEqual(self.call('router/submit',args)[0],400)
        p,args=self.prepare(data|{'external_calls':1},confirmed=False)
        self.assertEqual(p['plan']['state'],'needs_approval')
        self.assertEqual(self.call('router/submit',args)[0],400)
        self.assertEqual(self.call('router/submit',args|{'confirmed':True,'query':'changed'})[0],400)
        external.assert_not_called()
        status,row=self.call('router/submit',args|{'confirmed':True})
        self.assertEqual(status,200,row)
        self.assertEqual(row['state'],'result_ready')
        self.assertEqual(row['usage']['total_tokens'],17)
        self.assertEqual(row['usage']['external_calls'],1)
        self.assertEqual(self.call('router/submit',args|{'confirmed':True})[1]['id'],row['id'])
        external.assert_called_once_with('fixture-key',query,confirmed=True)
        self.assertEqual(self.call('review',{'text':query,'confirmed':True})[0],400)
        self.assertNotIn(query,json.dumps(self.call('router/runs',{'folder':self.folder})[1]))

    @patch('studio.qwen.models',return_value=[])
    @patch('studio.deepseek.review',side_effect=ValueError('network failure sensitive details'))
    def test_uncertain_paid_call_never_retries(self, external, models):
        data=self.input(kind='review',mode='hybrid',preference='deepseek',query='Fixture external',external_calls=1)
        _,args=self.prepare(data,confirmed=True)
        status,row=self.call('router/submit',args)
        self.assertEqual(status,200,row)
        self.assertEqual(row['state'],'interrupted')
        self.assertNotIn('sensitive details',json.dumps(row))
        self.assertEqual(self.call('router/submit',args)[1]['state'],'interrupted')
        external.assert_called_once()

    @patch('studio.qwen.models',return_value=[])
    @patch('studio.router_service.shutil.which',return_value='mock-codex')
    @patch('studio.deepseek.review')
    def test_deterministic_without_models_and_codex_handoff(self, external, executable, models):
        _,args=self.prepare(self.input(kind='search',query='example'))
        status,row=self.call('router/submit',args)
        self.assertEqual(status,200,row)
        self.assertEqual(row['state'],'result_ready')
        self.assertEqual(row['plan']['provider'],'deterministic')
        self.assertEqual(row['result']['sources'][0]['path'],'main.py')
        _,args=self.prepare(self.input(kind='implement',mode='hybrid',preference='codex',query='Manual fixture'),request_id='handoff',confirmed=True)
        status,row=self.call('router/submit',args)
        self.assertEqual(status,200,row)
        self.assertEqual(row['state'],'handoff_ready')
        self.assertEqual(row['handoff_text'],'Manual fixture')
        self.assertNotIn('handoff_text',self.call('router/status',{'folder':self.folder,'run_id':row['id']})[1])
        external.assert_not_called()


    @patch('studio.qwen.models',return_value=[])
    @patch('studio.deepseek.review')
    def test_key_only_in_memory_and_rotation_invalidates_approval(self, external, models):
        data=self.input(kind='review',mode='hybrid',preference='deepseek',query='Fixture review',external_calls=1)
        _,before=self.prepare(data,confirmed=True)
        # Synthetic token; never the user's real credential.
        dummy='sk-fixture-rotate-1234567890'
        self.assertEqual(self.call('providers/deepseek-key',{'key':dummy},False)[0],403)
        status,result=self.call('providers/deepseek-key',{'key':dummy})
        self.assertEqual((status,result),(200,{'configured':True}))
        self.assertEqual(self.call('router/submit',before)[0],400)
        _,after=self.prepare(data,confirmed=True)
        self.assertNotEqual(before['approval_hash'],after['approval_hash'])
        self.assertNotIn(dummy.encode(),self.ws.path.read_bytes())
        self.assertEqual(self.call('providers/deepseek-clear',{})[1],{'configured':False})
        self.assertEqual(self.call('router/submit',after)[0],400)
        external.assert_not_called()
