"""Full v0.4 boundary on synthetic registered projects; no real code or API key."""
from http.client import HTTPConnection
from pathlib import Path
import json, tempfile,threading,unittest
from unittest.mock import patch
from studio.workspace import Workspace
from studio.server import make_server
from studio.mcp import Bridge

class ArchitectureWorkflow(unittest.TestCase):
 def setUp(self):
  td=tempfile.TemporaryDirectory();self.addCleanup(td.cleanup);base=Path(td.name).resolve();self.root=base/'project';self.root.mkdir();pkg=self.root/'pkg';pkg.mkdir();(pkg/'__init__.py').write_text('',encoding='utf-8');self.a=pkg/'a.py';self.b=pkg/'b.py';self.a.write_text('from pkg import b\n',encoding='utf-8');self.b.write_text('def work(): return 1\n',encoding='utf-8');other=base/'other';other.mkdir();(other/'x.py').write_text('x=1\n',encoding='utf-8');self.ws=Workspace(base/'test.db');self.folder=self.ws.add(str(self.root))['id'];self.other=self.ws.add(str(other))['id'];self.server=make_server(self.ws,0,pmap_path=base/'unused.db');t=threading.Thread(target=self.server.serve_forever,daemon=True);t.start()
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
 def test_current_proposal_actual_delta_diagram_and_isolation(self):
  g=self.ok('architecture',{'folder':self.folder});self.assertEqual(len(g['edges']),1);edge=g['edges'][0];self.assertEqual((edge['source'],edge['target']),('pkg/a.py','pkg/b.py'))
  self.ok('architecture',{'folder':self.folder});cache=self.ok('architecture/cache',{'folder':self.folder});self.assertGreater(cache['hits'],0);self.assertEqual(cache['misses'],0)
  current=self.ok('architecture/capture',{'folder':self.folder,'kind':'current'});self.assertEqual(self.ok('architecture/capture',{'folder':self.folder,'kind':'current'})['id'],current['id'])
  proposed=self.ok('architecture/propose',{'folder':self.folder,'base_id':current['id'],'title':'Move direction','add_edges':[{'source':'pkg/b.py','target':'pkg/a.py','kind':'python_import'}],'remove_edges':[edge['id']]});self.assertEqual(proposed['kind'],'proposed');planned=proposed['graph']['edges'][0];self.assertTrue(planned['planned']);self.assertEqual(planned['evidence'],[])
  self.assertEqual(self.call('architecture/version',{'folder':self.other,'version_id':current['id']})[0],400)
  self.assertEqual(self.a.read_text(encoding='utf-8'),'from pkg import b\n')
  diagram_args={'folder':self.folder,'version_id':proposed['id'],'graph_hash':proposed['graph_hash'],'focus':'pkg/b.py','page':1}
  d=self.ok('architecture/diagram',diagram_args);self.assertTrue(d['layout']['ok']);self.assertEqual(d['snapshot_kind'],'proposed');self.assertIn(planned['id'],d['shown_edge_ids']);self.assertNotIn('<script',d['html'].lower());self.assertNotIn('https://fonts',d['html']);self.assertEqual(self.call('architecture/diagram',diagram_args|{'graph_hash':'wrong'})[0],400)
  self.a.write_text('def work(): return 2\n',encoding='utf-8');self.b.write_text('from pkg import a\n',encoding='utf-8');actual=self.ok('architecture/capture',{'folder':self.folder,'kind':'actual'});compare=self.ok('architecture/compare',{'folder':self.folder,'before_id':current['id'],'after_id':actual['id']});self.assertEqual(compare['counts']['edges']['added'],1);self.assertEqual(compare['counts']['edges']['removed'],1);self.assertEqual(compare['counts']['edges']['changed'],0)
  pcompare=self.ok('architecture/compare',{'folder':self.folder,'before_id':proposed['id'],'after_id':actual['id']});self.assertEqual(pcompare['proposal_verification']['added_confirmed'],[planned['id']]);self.assertEqual(pcompare['proposal_verification']['removed_confirmed'],[edge['id']]);self.assertEqual(self.ok('architecture/version',{'folder':self.folder,'version_id':current['id']})['graph'],current['graph'])
  diagnosis=self.ok('architecture/diagnosis',{'folder':self.folder,'version_id':actual['id'],'graph_hash':actual['graph_hash']});self.assertEqual(diagnosis['cycle_count'],0);self.assertIn('archify',diagnosis)
  self.assertEqual(self.call('architecture/capture',{'folder':self.folder,'kind':'current'},False)[0],403)
 def test_selected_package_root_has_relative_import_graph_and_diagram(self):
  self.a.write_text('from . import b\n',encoding='utf-8')
  folder=self.ws.add(str(self.root/'pkg'))['id']
  graph=self.ok('architecture',{'folder':folder});self.assertEqual([(r['source'],r['target']) for r in graph['edges']],[('a.py','b.py')])
  view=self.ok('architecture/diagram',{'folder':folder,'version_id':None,'graph_hash':graph['graph_hash'],'focus':None,'page':1});self.assertEqual(view['counts']['shown_edges'],1);self.assertEqual(view['shown_edge_ids'],[graph['edges'][0]['id']]);self.assertTrue(view['layout']['ok'])
  snapshot=self.ok('architecture/capture',{'folder':folder,'kind':'current'});self.assertEqual(snapshot['graph_hash'],graph['graph_hash'])

 def test_mcp_stale_current_graph_disclosure_fails(self):
  receipt=self.bridge.call('studio_architecture_focus',{'folder':self.folder,'focus':'pkg/a.py'});ticket=receipt['ticket'];self.assertEqual(self.bridge.call('studio_collect_disclosure',{'ticket':ticket}),{'status':'pending'});self.ok('disclosure/decide',{'ticket':ticket,'approved':True});self.a.write_text('x=2\n',encoding='utf-8')
  with self.assertRaises(ValueError):self.bridge.call('studio_collect_disclosure',{'ticket':ticket})
  receipt=self.bridge.call('studio_architecture_versions',{'folder':self.folder});self.assertEqual(receipt['status'],'approval_required')
 @patch('studio.qwen.models',return_value=[])
 def test_router_uses_same_canonical_hash(self,models):
  g=self.ok('architecture',{'folder':self.folder});args={'folder':self.folder,'kind':'architecture','mode':'local','preference':'auto','model':'','query':'','external_calls':0};p=self.ok('router/preview',args);row=self.ok('router/submit',args|{'request_id':'architecture-fixture','approval_hash':p['approval_hash']});self.assertEqual(row['state'],'result_ready',row);self.assertEqual(row['result']['graph_hash'],g['graph_hash']);self.assertEqual(row['result']['counts']['edges'],1)
  self.a.write_text('x=2\n',encoding='utf-8');stale=self.ok('router/status',{'folder':self.folder,'run_id':row['id']});self.assertTrue(stale['stale']);self.assertIsNone(stale['result'])
if __name__=='__main__':unittest.main()
