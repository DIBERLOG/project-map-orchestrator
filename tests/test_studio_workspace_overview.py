"""Read-only telemetry, separate project scopes, and trustworthy unknown GPU fields."""
from contextlib import closing
from pathlib import Path
import hashlib
import json
import sqlite3
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from studio.workspace import Workspace
from studio.audit_queue import AuditQueue
from studio.router_service import RouterService
from studio.goal_engine import GoalEngine
from studio.workspace_overview import workspace_overview, _read_gpu

class WorkspaceOverviewTests(unittest.TestCase):
    def setUp(self):
        td=tempfile.TemporaryDirectory();self.addCleanup(td.cleanup);base=Path(td.name).resolve();a=base/'a';b=base/'b';a.mkdir();b.mkdir();(a/'main.py').write_text('MARKER=42\n');(b/'main.py').write_text('OTHER=84\n')
        self.ws=Workspace(base/'workspace.sqlite3');self.a=self.ws.add(str(a))['id'];self.b=self.ws.add(str(b))['id'];self.jobs=AuditQueue(self.ws.path);self.router=RouterService(self.ws,self.jobs);self.engine=GoalEngine(self.ws)
    @patch('studio.workspace_overview.gpu_metrics',return_value={'available':False,'gpus':[],'observed_at':'fixture'})
    @patch('studio.qwen.models',return_value=[])
    def test_scoped_overview_no_raw_queries_or_billing_guess(self,models,gpu):
        ga=self.ws.save(self.a,'Project A','Current step',state='active');self.ws.save(self.b,'PRIVATE_OTHER_TITLE','PRIVATE_OTHER_STEP',state='paused')
        self.router.local_submit(self.a,'context','MARKER','','fixture-a');self.router.local_submit(self.b,'context','OTHER','','fixture-b')
        run=self.engine.create(self.a,ga['id'],ga['version'],'manual',[{'key':'s','kind':'context','query':'MARKER','depends':[]}],dict(max_steps=1,max_attempts=1,max_seconds=60,max_tokens=0))
        before=hashlib.sha256(self.ws.path.read_bytes()).hexdigest()
        v=workspace_overview(self.ws,self.a);self.assertEqual(hashlib.sha256(self.ws.path.read_bytes()).hexdigest(),before)
        self.assertEqual(v['goal_counts']['active'],1);self.assertEqual(len(v['runs']),1);self.assertEqual(len(v['scenarios']),1);self.assertEqual(v['scenarios'][0]['id'],run['id'])
        raw=json.dumps(v);self.assertNotIn('PRIVATE_OTHER',raw);self.assertNotIn('MARKER',raw);self.assertNotIn('OTHER',raw);self.assertIsNone(v['costs']['amount']);self.assertIsNone(v['costs']['currency']);self.assertEqual(v['costs']['external_calls'],0)
        with self.assertRaises(ValueError):workspace_overview(self.ws,99999)
    @patch('studio.workspace_overview._gpu_executable',return_value=Path('C:/Windows/System32/nvidia-smi.exe'))
    @patch('studio.workspace_overview.subprocess.run')
    def test_gpu_fields_from_fixed_command_only(self,run,exe):
        run.return_value=subprocess.CompletedProcess([],0,b'NVIDIA Fixture, 8192, 1024, 17\n',b'')
        v=_read_gpu();self.assertTrue(v['available']);self.assertEqual(v['gpus'][0]['memory_used_mib'],1024);self.assertEqual(v['gpus'][0]['utilization_percent'],17)
        self.assertIn('--query-gpu=name,memory.total,memory.used,utilization.gpu',run.call_args.args[0]);self.assertNotIn('shell',run.call_args.kwargs)
        run.return_value=subprocess.CompletedProcess([],0,b'NVIDIA Fixture, N/A, N/A, N/A\n',b'');self.assertIsNone(_read_gpu()['gpus'][0]['memory_total_mib'])
        run.return_value=subprocess.CompletedProcess([],0,b'NVIDIA Fixture, 100, 200, 17\n',b'');self.assertFalse(_read_gpu()['available'])
        run.side_effect=subprocess.TimeoutExpired('fixture',3);self.assertFalse(_read_gpu()['available'])
if __name__=='__main__':unittest.main()
