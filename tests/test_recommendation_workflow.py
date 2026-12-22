"""v0.5 integration on a synthetic workspace; no real user data/external provider."""
from http.client import HTTPConnection
from pathlib import Path
import json,tempfile,threading,time,unittest
from unittest.mock import patch
from studio.workspace import Workspace
from studio.server import make_server
from studio.mcp import Bridge
from studio.router import choose_route

class RecommendationWorkflow(unittest.TestCase):
 def setUp(self):
  td=tempfile.TemporaryDirectory();self.addCleanup(td.cleanup);base=Path(td.name).resolve();self.root=base/'fixture';self.root.mkdir();self.source=self.root/'issues.py';self.source.write_text('import math\nimport math\n\ndef collect(items=[]):\n    return items\n\ndef export_data():\n    raise NotImplementedError\n',encoding='utf-8');self.orders=self.root/'orders.py';self.orders.write_text('def order_total(items):\n    if not items:\n        return 0\n    return sum(items)\n',encoding='utf-8');other=base/'other';other.mkdir();(other/'clean.py').write_text('def square(n): return n*n\n',encoding='utf-8');self.ws=Workspace(base/'test.db');self.folder=self.ws.add(str(self.root))['id'];self.other=self.ws.add(str(other))['id'];self.server=make_server(self.ws,0,pmap_path=base/'unused.db');t=threading.Thread(target=self.server.serve_forever,daemon=True);t.start()
  def stop():self.server.shutdown();t.join(4);self.server.server_close()
  self.addCleanup(stop);self.bridge=Bridge(self.server.server_port)
 def call(self,endpoint,payload,browser=True):
  port=self.server.server_port;headers={'X-Studio':'1'}
  if browser:headers|={'Origin':f'http://127.0.0.1:{port}','Sec-Fetch-Site':'same-origin'}
  c=HTTPConnection('127.0.0.1',port,timeout=20)
  try:c.request('POST','/api/'+endpoint,json.dumps(payload),headers);r=c.getresponse();return r.status,json.loads(r.read())
  finally:c.close()
 def ok(self,endpoint,payload):
  code,data=self.call(endpoint,payload);self.assertEqual(code,200,data);return data
 def submit(self,kind='recommendations',folder=None,query='',request='fixture-run'):
  args=dict(folder=folder or self.folder,kind=kind,mode='local',preference='auto',model='',query=query,external_calls=0);p=self.ok('router/preview',args);self.assertEqual(p['plan']['state'],'ready',p)
  row=self.ok('router/submit',args|{'request_id':request,'approval_hash':p['approval_hash']})
  for _ in range(100):
   if row['state'] not in ('planned','queued','running'):break
   time.sleep(.05);row=self.ok('router/status',{'folder':args['folder'],'run_id':row['id']})
  return row
 @patch('studio.qwen.models',return_value=[])
 @patch('studio.deepseek.review')
 def test_static_three_categories_and_manual_idempotent_paused_goal(self,cloud,models):
  before=self.source.read_bytes();row=self.submit();self.assertEqual(row['state'],'result_ready',row);report=row['result'];self.assertEqual({c['category'] for c in report['cards']},{'change','addition','improvement'});self.assertEqual(len(report['cards']),3);self.assertEqual(self.source.read_bytes(),before);self.assertEqual(self.ws.goals(self.folder),[])
  for card in report['cards']:
   self.assertTrue(card['evidence']);self.assertEqual(card['kind'],'suggestion' if card['category']=='addition' else 'observed');self.assertNotIn('text',card['evidence'][0]);self.assertEqual(card['evidence'][0]['path'],'issues.py')
  card=report['cards'][0];args={'folder':self.folder,'run_id':row['id'],'report_hash':report['report_hash'],'card_id':card['id']}
  self.assertEqual(self.call('recommendations/select',args,False)[0],403);self.assertEqual(self.call('recommendations/select',args|{'card_id':'forged'})[0],400);self.assertEqual(self.call('recommendations/select',args|{'folder':self.other})[0],400)
  selected=self.ok('recommendations/select',args);self.assertTrue(selected['created']);self.assertEqual(selected['goal']['state'],'paused');again=self.ok('recommendations/select',args);self.assertFalse(again['created']);self.assertEqual(again['goal']['id'],selected['goal']['id']);self.assertEqual(len(self.ws.goals(self.folder)),1);self.assertEqual(self.ws.goals(self.other),[]);self.assertEqual(self.source.read_bytes(),before)
  history=self.ok('recommendations/history',{'folder':self.folder});self.assertEqual(len(history['selected']),1);self.assertEqual(history['selected'][0]['card_id'],card['id']);self.assertEqual(history['runs'][0]['id'],row['id']);cloud.assert_not_called()
  clean=self.submit(folder=self.other,request='clean');self.assertEqual(clean['state'],'result_ready');self.assertEqual(clean['result']['cards'],[])
 @patch('studio.qwen.models',return_value=[])
 def test_stale_ticket_and_selection_rejected(self,models):
  row=self.submit();report=row['result'];card=report['cards'][0];receipt=self.bridge.call('studio_route_status',{'folder':self.folder,'run_id':row['id']});ticket=receipt['ticket'];self.assertEqual(self.bridge.call('studio_collect_disclosure',{'ticket':ticket}),{'status':'pending'});self.ok('disclosure/decide',{'ticket':ticket,'approved':True});self.source.write_text('def good(): return 1\n',encoding='utf-8')
  status=self.ok('router/status',{'folder':self.folder,'run_id':row['id']});self.assertTrue(status['stale']);self.assertIsNone(status['result']);self.assertEqual(self.call('recommendations/select',{'folder':self.folder,'run_id':row['id'],'report_hash':report['report_hash'],'card_id':card['id']})[0],400);self.assertEqual(self.ws.goals(self.folder),[])
  with self.assertRaises(ValueError):self.bridge.call('studio_collect_disclosure',{'ticket':ticket})
 @patch('studio.qwen.models',return_value=['qwen3:8b'])
 @patch('studio.deepseek.review')
 @patch('studio.qwen._ollama')
 def test_ai_shared_worker_and_manual_plan(self,ollama,cloud,models):
  def fake(path,payload=None):
   if path=='show':return {'capabilities':['completion']}
   if path=='chat':
    options=json.loads(payload['messages'][1]['content'])['options'];assert options
    return {'done':True,'done_reason':'stop','model':payload['model'],'message':{'role':'assistant','content':json.dumps({'anchors':[options[0]['anchor']]})},'prompt_eval_count':21,'eval_count':8}
   raise AssertionError(path)
  ollama.side_effect=fake
  row=self.submit('recommendation_ai',query='order_total',request='ai-fixture');self.assertEqual(row['state'],'result_ready',row);r=row['result'];self.assertEqual(r['model'],'qwen3:8b');self.assertEqual(len(r['cards']),1);self.assertEqual(r['cards'][0]['kind'],'suggestion');self.assertEqual(row['usage']['input_tokens'],21);self.assertEqual(row['usage']['output_tokens'],8)
  selected=self.ok('recommendations/select',{'folder':self.folder,'run_id':row['id'],'report_hash':r['report_hash'],'card_id':r['cards'][0]['id']});self.assertEqual(selected['goal']['state'],'paused');cloud.assert_not_called()
  receipt=self.bridge.call('studio_recommendations_history',{'folder':self.folder});self.assertEqual(receipt['status'],'approval_required')
 def test_recommendation_routes_never_cloud(self):
  for kind in ('recommendations','recommendation_ai'):
   for provider in ('deepseek','codex','embedding'):
    plan=choose_route(kind,'hybrid',provider,'',['qwen3:8b'],True,True,1,True);self.assertEqual(plan['state'],'blocked');self.assertEqual(plan['external_calls'],0)
  plan=choose_route('recommendation_ai','hybrid','auto','',[],True,True,1);self.assertEqual(plan['provider'],'none');self.assertEqual(plan['state'],'unavailable')
if __name__=='__main__':unittest.main()
