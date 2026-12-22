"""v0.8 browser API/MCP review flow on disposable clean Git repos, never live checkout."""
from pathlib import Path
from http.client import HTTPConnection
from unittest.mock import patch
import json
import os
import subprocess
import tempfile
import threading
import unittest
from studio.workspace import Workspace
from studio.server import make_server
from studio.mcp import Bridge

class WorktreeWorkflowTests(unittest.TestCase):
    def setUp(self):
        td=tempfile.TemporaryDirectory();self.addCleanup(td.cleanup);base=Path(td.name).resolve();self.root=base/'fixture';self.other_root=base/'other';self.root.mkdir();self.other_root.mkdir();self.hooks=base/'empty-hooks';self.hooks.mkdir()
        for path in (self.root,self.other_root):
            (path/'main.py').write_bytes(b'VALUE = 42\n');(path/'outside.py').write_bytes(b'OTHER = 84\n')
            self.git(path,'init','-q');self.git(path,'add','--','main.py','outside.py');self.git(path,'-c','user.name=Studio fixture','-c','user.email=fixture@example.invalid','commit','-qm','fixture')
        self.ws=Workspace(base/'workspace.sqlite3'); self.folder=self.ws.add(str(self.root))['id'];self.other=self.ws.add(str(self.other_root))['id'];self.start_server();self.addCleanup(self.stop_server)
    def git(self,path,*args):
        return subprocess.check_output(['git','-C',str(path),'-c','core.hooksPath='+str(self.hooks),'-c','core.autocrlf=false','-c','core.fsmonitor=false',*args],stderr=subprocess.PIPE,timeout=20)
    def start_server(self):
        self.server=make_server(Workspace(self.ws.path),0);self.thread=threading.Thread(target=self.server.serve_forever,daemon=True);self.thread.start();self.bridge=Bridge(self.server.server_port)
    def stop_server(self):
        if self.server is not None:self.server.shutdown();self.thread.join(5);self.server.server_close();self.server=None
    def call(self,ep,payload,browser=True):
        port=self.server.server_port;headers={'X-Studio':'1'}
        if browser:headers|={'Origin':f'http://127.0.0.1:{port}','Sec-Fetch-Site':'same-origin'}
        c=HTTPConnection('127.0.0.1',port,timeout=30)
        try:c.request('POST','/api/'+ep,json.dumps(payload),headers);r=c.getresponse();return r.status,json.loads(r.read())
        finally:c.close()
    def ok(self,ep,payload):
        status,value=self.call(ep,payload);self.assertEqual(status,200,value);return value
    def create(self):return self.ok('worktrees/create',dict(folder=self.folder,scope=['main.py']))
    def review(self,work):return self.ok('worktree-review/review',dict(folder=self.folder,worktree=work['id']))
    def args(self,work,review):return dict(folder=self.folder,worktree=work['id'],review_id=review['id'],digest=review['digest'])
    def prepare(self):
        work=self.create();(Path(work['path'])/'main.py').write_bytes(b'VALUE = 43\n');review=self.review(work);args=self.args(work,review);return work,review,args
    def test_exact_review_verify_approval_apply_and_no_auto_commit(self):
        before=self.git(self.root,'rev-parse','HEAD');index=self.git(self.root,'diff','--cached','--binary');self.assertEqual((self.root/'main.py').read_bytes(),b'VALUE = 42\n')
        work,review,args=self.prepare();self.assertEqual(self.git(self.root,'status','--porcelain'),b'');self.assertIn('VALUE = 43',review['diff']);self.assertEqual(review['files'],['main.py']);self.assertEqual(self.call('worktree-review/apply',args|{'confirmed':True})[0],400)
        self.assertEqual(self.call('worktree-review/verify',args,False)[0],403);self.assertEqual(self.call('worktree-review/verify',args|{'folder':self.other})[0],400)
        verified=self.ok('worktree-review/verify',args);self.assertEqual(verified['state'],'verified');self.assertNotEqual(self.call('worktree-review/approve',args|{'confirmed':False})[0],200)
        approved=self.ok('worktree-review/approve',args|{'confirmed':True});self.assertEqual(approved['state'],'approved');self.assertEqual((self.root/'main.py').read_bytes(),b'VALUE = 42\n')
        self.assertNotEqual(self.call('worktree-review/apply',args|{'confirmed':False})[0],200);self.assertEqual(self.call('worktree-review/apply',args|{'confirmed':True},False)[0],403)
        applied=self.ok('worktree-review/apply',args|{'confirmed':True});self.assertEqual(applied['state'],'applied');self.assertEqual((self.root/'main.py').read_bytes(),b'VALUE = 43\n');self.assertEqual(self.git(self.root,'rev-parse','HEAD'),before);self.assertEqual(self.git(self.root,'diff','--cached','--binary'),index);self.assertEqual((self.root/'outside.py').read_bytes(),b'OTHER = 84\n');self.assertEqual((self.other_root/'main.py').read_bytes(),b'VALUE = 42\n')
        again=self.ok('worktree-review/apply',args|{'confirmed':True});self.assertEqual(again['state'],'applied');self.assertEqual((self.root/'main.py').read_bytes(),b'VALUE = 43\n')
    def test_stale_base_scope_and_failed_syntax_block_apply(self):
        work=self.create();(Path(work['path'])/'outside.py').write_bytes(b'OTHER = 85\n');self.assertNotEqual(self.call('worktree-review/review',dict(folder=self.folder,worktree=work['id']))[0],200);self.assertEqual(self.git(self.root,'status','--porcelain'),b'')
        (Path(work['path'])/'outside.py').write_bytes(b'OTHER = 84\n');(Path(work['path'])/'main.py').write_bytes(b'def broken(\n');review=self.review(work);args=self.args(work,review);self.assertNotEqual(self.call('worktree-review/verify',args)[0],200);self.assertNotEqual(self.call('worktree-review/approve',args|{'confirmed':True})[0],200)
        (Path(work['path'])/'main.py').write_bytes(b'VALUE = 43\n');review=self.review(work);args=self.args(work,review);self.ok('worktree-review/verify',args);self.ok('worktree-review/approve',args|{'confirmed':True});(self.root/'outside.py').write_bytes(b'OTHER = 99\n');self.assertNotEqual(self.call('worktree-review/apply',args|{'confirmed':True})[0],200);self.assertEqual((self.root/'main.py').read_bytes(),b'VALUE = 42\n');self.assertEqual((self.root/'outside.py').read_bytes(),b'OTHER = 99\n')
    def test_active_plan_and_pending_disclosure_block_transfer(self):
        work,review,args=self.prepare();self.ok('worktree-review/verify',args);self.ok('worktree-review/approve',args|{'confirmed':True})
        goal=self.ws.save(self.folder,'Fixture goal','Check scope',state='active')
        plan=self.ok('engine/create',dict(folder=self.folder,goal=goal['id'],goal_version=goal['version'],mode='manual',auto=False,steps=[dict(key='read',kind='context',query='VALUE',depends=[])],budget=dict(max_steps=1,max_attempts=1,max_seconds=60,max_tokens=0)))
        plan=self.ok('engine/control',dict(folder=self.folder,run=plan['id'],version=plan['version'],action='start'))
        self.assertNotEqual(self.call('worktree-review/apply',args|{'confirmed':True})[0],200)
        self.ok('engine/control',dict(folder=self.folder,run=plan['id'],version=plan['version'],action='pause'))
        ticket=self.bridge.call('studio_worktrees',dict(folder=self.folder))['ticket']; self.assertNotEqual(self.call('worktree-review/apply',args|{'confirmed':True})[0],200)
        self.ok('disclosure/decide',dict(ticket=ticket,approved=False))
        self.assertEqual((self.root/'main.py').read_bytes(),b'VALUE = 42\n')
        self.assertEqual(self.ok('worktree-review/apply',args|{'confirmed':True})['state'],'applied')

    def test_approval_expires_at_restart_and_mcp_metadata_only(self):
        work,review,args=self.prepare();self.ok('worktree-review/verify',args);self.ok('worktree-review/approve',args|{'confirmed':True});self.stop_server();self.start_server();self.assertNotEqual(self.call('worktree-review/apply',args|{'confirmed':True})[0],200);self.assertEqual((self.root/'main.py').read_bytes(),b'VALUE = 42\n')
        ticket=self.bridge.call('studio_worktree_reviews',dict(folder=self.folder,worktree=work['id']))['ticket'];self.assertEqual(self.bridge.call('studio_collect_disclosure',dict(ticket=ticket)),{'status':'pending'});self.ok('disclosure/decide',dict(ticket=ticket,approved=True));payload=self.bridge.call('studio_collect_disclosure',dict(ticket=ticket));self.assertNotIn('VALUE = 43',json.dumps(payload));self.assertNotIn('diff"',json.dumps(payload));self.assertNotIn('path"',json.dumps(payload))
        self.assertEqual(self.call('worktrees/create',dict(folder=self.folder,scope=['main.py']),False)[0],403)
        self.assertEqual(self.call('worktrees/get',dict(folder=self.other,worktree=work['id']))[0],400)
if __name__=='__main__':unittest.main()
