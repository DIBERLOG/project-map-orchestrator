"""v1.0 release invariants: one database owner, consistent version, safe doctor."""
from pathlib import Path
from contextlib import closing
from http.client import HTTPConnection
from unittest.mock import patch
import json
import subprocess
import sqlite3
import sys
import tempfile
import threading
import unittest
from studio import __version__, mcp, doctor
from studio.__main__ import running
from studio.workspace import Workspace
from studio.server import make_server

class ReleasePlatformTests(unittest.TestCase):
    def test_foreign_or_legacy_database_unchanged(self):
        with tempfile.TemporaryDirectory() as td:
            path=Path(td).resolve()/'legacy.sqlite3'
            with closing(sqlite3.connect(path)) as db:
                db.execute('create table projects(id text primary key,name text)');db.execute("insert into projects values ('fixture','test')");db.commit()
            before=path.read_bytes()
            with self.assertRaises(ValueError):Workspace(path)
            self.assertEqual(path.read_bytes(),before)
            with closing(sqlite3.connect(path.as_uri()+'?mode=ro',uri=True)) as db:
                self.assertEqual(db.execute('select name from sqlite_schema where type=\'table\'').fetchall(),[('projects',)])

    def test_sealed_backup_cannot_be_opened_as_live_workspace(self):
        with tempfile.TemporaryDirectory() as td:
            path=Path(td).resolve()/'studio.sqlite3';Workspace(path)
            before=path.read_bytes();(path.parent/'manifest.json').write_text('{"format":"studio-backup-1"}',encoding='utf-8')
            with self.assertRaises(ValueError):Workspace(path)
            self.assertEqual(path.read_bytes(),before)

    def test_owner_lock_excludes_distinct_port_and_releases(self):
        with tempfile.TemporaryDirectory() as td:
            base=Path(td).resolve();root=base/'project';root.mkdir();ws=Workspace(base/'test.db');folder=ws.add(str(root))['id']
            first=make_server(ws,0)
            try:
                with self.assertRaises(ValueError):make_server(Workspace(ws.path),0)
                self.assertEqual(ws.folders()[0]['id'],folder)
                # A second database is independent, a second port alone is not.
                second=make_server(Workspace(base/'other.db'),0);second.server_close()
            finally:first.server_close()
            next_server=make_server(Workspace(ws.path),0);next_server.server_close()
    def test_version_health_and_relative_isolated_service(self):
        with tempfile.TemporaryDirectory() as td:
            ws=Workspace(Path(td).resolve()/'test.db');srv=make_server(ws,0);thread=threading.Thread(target=srv.serve_forever,daemon=True);thread.start()
            try:
                with closing(HTTPConnection('127.0.0.1',srv.server_port,timeout=5)) as cx:
                    cx.request('GET','/api/version');r=cx.getresponse();self.assertEqual(r.status,200);self.assertEqual(json.loads(r.read()),{'app':'intelligence-studio','version':__version__,'workspace':'isolated'})
                self.assertTrue(running(srv.server_port));self.assertFalse(running(srv.server_port,require_default=True))
                v=mcp.rpc(mcp.Bridge(srv.server_port),{'jsonrpc':'2.0','id':1,'method':'initialize','params':{'protocolVersion':'2025-11-25'}})['result']['serverInfo']['version'];self.assertEqual(v,__version__)
            finally:srv.shutdown();thread.join(5);srv.server_close()
        p=subprocess.run([sys.executable,'-B','-m','studio','--version'],capture_output=True,check=True,timeout=15,text=True);self.assertEqual(p.stdout.strip(),'Intelligence Studio '+__version__)
    @patch('studio.doctor.qwen.models',side_effect=ValueError('not reachable'))
    @patch('studio.doctor.embedding_context.available')
    @patch('studio.doctor.archify_adapter.status',return_value={'available':False})
    @patch('studio.doctor.gpu_metrics',return_value={'available':False,'gpus':[]})
    @patch('studio.doctor._git_version',return_value=None)
    def test_offline_doctor_truthful_unknowns_no_downloads(self,git,gpu,archify,embedding,models):
        data=doctor.report();self.assertEqual(data['version'],__version__);self.assertFalse(data['ollama_reachable']);self.assertEqual(data['local_qwen'],[]);self.assertFalse(data['embeddinggemma_available']);self.assertIsNone(data['git']);self.assertFalse(data['gpu']['available']);embedding.assert_not_called();self.assertNotIn('key',json.dumps(data).lower())
if __name__=='__main__':unittest.main()
