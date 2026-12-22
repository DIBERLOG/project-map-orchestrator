import json,unittest
from unittest.mock import patch
from types import SimpleNamespace
from pathlib import Path
from studio.archify_adapter import diagnose,build_ir,validate_archify

class ArchifyAdapterTests(unittest.TestCase):
 def fixture(self):
  nodes=[{'id':n} for n in ['a.py','b.py','c.py','isolated.py']];edges=[{'id':k,'source':a,'target':b} for k,a,b in [('ab','a.py','b.py'),('ba','b.py','a.py'),('bc','b.py','c.py')]];return {'graph_hash':'fixture','nodes':nodes,'edges':edges,'unresolved':[{'reason':'dynamic'}]}
 def test_no_graph_mutation_and_scc(self):
  g=self.fixture();original=json.dumps(g,sort_keys=True);d=diagnose(g);self.assertEqual(d['cycle_count'],1);self.assertEqual(d['cycles'][0]['members'],['a.py','b.py']);self.assertEqual(d['isolated'],1);self.assertEqual(d['unresolved_by_reason'],{'dynamic':1});r=build_ir(g,'b.py');self.assertEqual(r['shown_nodes'],3);self.assertEqual(r['shown_connections'],3);self.assertEqual(json.dumps(g,sort_keys=True),original)
 def test_unknown_focus(self):
  with self.assertRaises(ValueError):build_ir(self.fixture(),'outside')
 @patch('studio.archify_adapter._safe_install',return_value=None)
 def test_unavailable_not_pass(self,_):self.assertEqual(validate_archify(self.fixture())['state'],'unavailable')
 @patch('studio.archify_adapter._safe_install',return_value=(Path('node.exe'),Path('archify.mjs'),'3.2.0'))
 @patch('studio.archify_adapter.subprocess.run')
 def test_only_fixed_cli_and_verified_receipt(self,run,_):
  run.return_value=SimpleNamespace(stdout=b'{"ok":true}',returncode=0);self.assertEqual(validate_archify(self.fixture())['state'],'validated');args=run.call_args.args[0];self.assertEqual(args[2:4],['validate','architecture']);self.assertNotIn('--open',args);self.assertNotIn('--repo-root',args)
  run.return_value=SimpleNamespace(stdout=b'{"status":"unknown"}',returncode=0);self.assertEqual(validate_archify(self.fixture())['state'],'rejected')
if __name__=='__main__':unittest.main()
