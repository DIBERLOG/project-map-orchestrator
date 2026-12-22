"""End-to-end Evolution gates, with synthetic fixtures and mocked evaluation metering."""
from pathlib import Path
from http.client import HTTPConnection
import json
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from studio.workspace import Workspace
from studio.server import make_server
from studio.mcp import Bridge
from studio import evolution_benchmark as b, specialists

MODEL='qwen3:8b'; MD='a'*64

def receipt(role,model,*,weak=False):
    cases=[]
    for i,case in enumerate(b._CASES[role]):
        cid=case[0];path,line,fact=b._GOLD[cid]
        good=dict(path=path,line=line,fact=fact)
        method='deterministic_literal' if cid=='r-limit' else 'local_qwen_anchors'
        counts=(0,0) if method=='deterministic_literal' else (600,30)
        smaller=(0,0) if method=='deterministic_literal' else (400,20)
        old=dict(state='scored',method=method,observations=[good],input_tokens=counts[0],output_tokens=counts[1])
        new=dict(state='scored',method=method,observations=[good|{'fact':'other'}] if weak and i==1 else [good],input_tokens=smaller[0],output_tokens=smaller[1])
        cases.append(dict(id=cid,baseline=old,compact=new))
    out=dict(version=b.EVAL_VERSION,role=role,model=model,model_digest=MD,policy_digest=specialists.profile_policy_digest(),cases=cases,comparison=b._comparison(cases));out['report_hash']=b._digest(out)
    assert b.verify_report(out);return out

class EvolutionWorkflowTests(unittest.TestCase):
    def setUp(self):
        td=tempfile.TemporaryDirectory();self.addCleanup(td.cleanup);base=Path(td.name).resolve();self.root=base/'project';self.other_root=base/'other';self.root.mkdir();self.other_root.mkdir();self.file=self.root/'main.py';self.file.write_text('MARKER = 42\n',encoding='utf-8');(self.other_root/'main.py').write_text('MARKER = 99\n',encoding='utf-8')
        self.ws=Workspace(base/'test.db');self.folder=self.ws.add(str(self.root))['id'];self.other=self.ws.add(str(self.other_root))['id'];self.start_server();self.addCleanup(self.stop_server)
    def start_server(self):
        self.server=make_server(Workspace(self.ws.path),0);self.thread=threading.Thread(target=self.server.serve_forever,daemon=True);self.thread.start();self.bridge=Bridge(self.server.server_port)
    def stop_server(self):
        if self.server is not None:self.server.shutdown();self.thread.join(5);self.server.server_close();self.server=None
    def call(self,ep,payload,browser=True):
        port=self.server.server_port;headers={'X-Studio':'1'}
        if browser:headers|={'Origin':f'http://127.0.0.1:{port}','Sec-Fetch-Site':'same-origin'}
        c=HTTPConnection('127.0.0.1',port,timeout=20)
        try:c.request('POST','/api/'+ep,json.dumps(payload),headers);r=c.getresponse();return r.status,json.loads(r.read())
        finally:c.close()
    def ok(self,ep,payload):
        status,result=self.call(ep,payload);self.assertEqual(status,200,result);return result
    def submit(self,key):
        a=dict(folder=self.folder,kind='specialist_reader',mode='local',preference='qwen',model=MODEL,query='MARKER',external_calls=0);p=self.ok('router/preview',a);row=self.ok('router/submit',a|dict(request_id=key,approval_hash=p['approval_hash']))
        for _ in range(120):
            if row['state'] not in ('planned','queued','running'):break
            time.sleep(.05);row=self.ok('router/status',dict(folder=self.folder,run_id=row['id']))
        self.assertEqual(row['state'],'result_ready',row);return row
    def candidate(self,run):
        args=dict(folder=self.folder,run=run['id'],role='reader',rating='needs_review')
        self.assertEqual(self.call('evolution/feedback',args,False)[0],403);self.assertEqual(self.call('evolution/feedback',args|{'folder':self.other})[0],400)
        feedback=self.ok('evolution/feedback',args);candidate=self.ok('evolution/candidate',dict(folder=self.folder,role='reader',feedback_ids=[feedback['id']],revision=0));return feedback,candidate
    def evaluate(self,candidate):
        a=dict(folder=self.folder,candidate=candidate['id'],version=candidate['version'],model=MODEL)
        self.ok('evolution/evaluate',a);self.assertNotEqual(self.call('evolution/evaluate',a)[0],200)
        for _ in range(120):
            row=self.ok('evolution/refresh',dict(folder=self.folder,candidate=candidate['id']))
            if row['state'] not in ('queued','running'):return row
            time.sleep(.05)
        self.fail('Benchmark not completed')
    def profile(self):return next(p for p in self.ok('evolution/overview',dict(folder=self.folder))['profiles'] if p['role']=='reader')
    @patch('studio.qwen.local_model_digest',return_value=MD)
    @patch('studio.qwen.models',return_value=[MODEL])
    @patch('studio.deepseek.review')
    def test_explicit_queue_activation_exact_model_and_rollback(self,cloud,models,model_digest):
        run=self.submit('baseline');self.assertEqual(run['result']['profile_revision'],0)
        feedback,c=self.candidate(run);self.assertEqual(c['state'],'draft')
        with patch('studio.evolution_benchmark.evaluate',side_effect=lambda role,model,should_stop=None:receipt(role,model)) as ev:
            time.sleep(.5);ev.assert_not_called();row=self.evaluate(c);ev.assert_called_once()
        self.assertEqual(row['state'],'passed',row);self.assertEqual(self.profile()['variant'],'baseline')
        args=dict(folder=self.folder,candidate=c['id'],version=row['version'],revision=0,confirmed=True)
        self.assertEqual(self.call('evolution/activate',args,False)[0],403);self.assertNotEqual(self.call('evolution/activate',args|{'confirmed':False})[0],200)
        model_digest.return_value='b'*64;self.assertNotEqual(self.call('evolution/activate',args)[0],200);model_digest.return_value=MD
        activated=self.ok('evolution/activate',args);self.assertEqual(activated['variant'],'compact');self.assertEqual(activated['revision'],1)
        variant=self.submit('compact');self.assertEqual(variant['result']['profile_variant'],'compact');self.assertEqual(variant['result']['profile_revision'],1);self.assertEqual(variant['result']['context']['budget']['max_chars'],2000)
        model_digest.return_value='b'*64;fallback=self.submit('digest-changed');self.assertEqual(fallback['result']['profile_variant'],'baseline');self.assertEqual(fallback['result']['profile_revision'],0);model_digest.return_value=MD
        self.stop_server();self.start_server();self.assertEqual(self.profile()['variant'],'compact')
        reverted=self.ok('evolution/rollback',dict(folder=self.folder,role='reader',revision=1,confirmed=True));self.assertEqual(reverted['variant'],'baseline');self.assertEqual(reverted['revision'],2);self.assertEqual(self.submit('rollback')['result']['profile_revision'],2)
        skill=self.ok('evolution/suggest',dict(folder=self.folder,role='reader',feedback_ids=[feedback['id']]));decided=self.ok('evolution/decide',dict(folder=self.folder,suggestion=skill['id'],version=skill['version'],decision='accept'));self.assertEqual(decided['state'],'accepted');self.assertEqual(self.profile()['variant'],'baseline')
        t=self.bridge.call('studio_evolution',dict(folder=self.folder))['ticket'];self.assertEqual(self.bridge.call('studio_collect_disclosure',dict(ticket=t)),{'status':'pending'});self.ok('disclosure/decide',dict(ticket=t,approved=True));payload=self.bridge.call('studio_collect_disclosure',dict(ticket=t));self.assertNotIn('MARKER',json.dumps(payload));cloud.assert_not_called()
    @patch('studio.qwen.local_model_digest',return_value=MD)
    @patch('studio.qwen.models',return_value=[MODEL])
    @patch('studio.deepseek.review')
    def test_weak_candidate_and_stale_feedback_refused(self,cloud,models,model_digest):
        run=self.submit('baseline');feedback,c=self.candidate(run)
        with patch('studio.evolution_benchmark.evaluate',side_effect=lambda role,model,should_stop=None:receipt(role,model,weak=True)):
            row=self.evaluate(c)
        self.assertEqual(row['state'],'rejected');self.assertFalse(row['benchmark']['gate']);self.assertNotEqual(self.call('evolution/activate',dict(folder=self.folder,candidate=c['id'],version=row['version'],revision=0,confirmed=True))[0],200);self.assertEqual(self.profile()['variant'],'baseline')
        next_run=self.submit('stale');self.file.write_text('MARKER = 43\n',encoding='utf-8');self.assertNotEqual(self.call('evolution/feedback',dict(folder=self.folder,run=next_run['id'],role='reader',rating='useful'))[0],200);self.assertEqual(len(self.ok('evolution/overview',dict(folder=self.other))['feedback']),0);cloud.assert_not_called()
if __name__=='__main__':unittest.main()
