"""Temporary-ledger recovery tests. No network, provider, source scan, or live database."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from studio import session_recovery as recover
from studio.audit_queue import AuditQueue
from studio.router import choose_route
from studio.router_runs import RouterRuns
from studio.workspace import Workspace


PRIVATE = 'PRIVATE_FIXTURE_DATA_DO_NOT_COPY'


class SessionRecoveryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.path = self.root / 'studio.sqlite3'
        self.ws = Workspace(self.path)
        self.a, self.b = self._folder('a'), self._folder('b')
        self.goal = self.ws.save(self.a, PRIVATE+' title', PRIVATE+' step', PRIVATE+' criteria')
        self.other = self.ws.save(self.b, PRIVATE+' foreign', 'other','other')
        self.sessions = recover.SessionRecovery(self.ws)

    def _folder(self, name):
        (self.root/name).mkdir()
        return self.ws.add(str(self.root/name))['id']

    def _ledgers(self):
        jobs, runs = AuditQueue(self.path), RouterRuns(self.path)
        job = jobs.enqueue(self.a,PRIVATE+' query','qwen3:4b-instruct','local-id')
        route_plan = choose_route('review','hybrid','deepseek','',[],True,False,1)
        route = runs.create(self.a,'request-sensitive',route_plan,'a'*64)
        self.assertTrue(runs.begin(self.a,route['id']))
        local_plan = choose_route('audit','local','qwen','qwen3:4b-instruct',['qwen3:4b-instruct'],False,False,0)
        local = runs.create(self.a,'local-sensitive',local_plan,'b'*64)
        self.assertTrue(runs.begin(self.a,local['id']))
        runs.link_audit(self.a,local['id'],job['id'])
        return jobs, runs, job['id'], route['id'], local['id']

    def test_explicit_bookmarks_reopen_with_timeline_but_constructor_never_autostarts(self):
        self.assertEqual(self.sessions.list(self.a), [])
        first = self.sessions.start(self.a,self.goal['id'])
        self.assertEqual((first['event'],first['version'],first['checkpoint_version']),('start',1,1))
        self.assertIsNone(first['restore'])
        self.assertEqual(first['snapshot']['focus'],dict(id=self.goal['id'],state='active',version=1,checkpoint_version=1))
        second = self.sessions.checkpoint(self.a,first['id'],1)
        self.assertEqual((second['version'],second['checkpoint_version']), (2,2))
        reopened = recover.SessionRecovery(self.path)
        self.assertEqual(reopened.get(self.a,first['id']),second)
        self.assertEqual([x['event'] for x in reopened.timeline(self.a,first['id'])], ['checkpoint','start'])
        self.assertEqual([row['id'] for row in reopened.list(self.a)], [first['id']])
        self.assertNotIn('snapshot', reopened.list(self.a)[0])
        self.assertEqual(first['snapshot']['runs'],[])  # v0.1 workspace has no Router or Audit ledger
        self.assertNotIn(PRIVATE,json.dumps(first))

    def test_preview_and_restore_compare_current_goal_versions_not_old_content_or_grants(self):
        row = self.sessions.start(self.a,self.goal['id'])
        sid = row['id']
        replacement = self.ws.save(self.a,PRIVATE+' revised title',PRIVATE+' new step',PRIVATE+' new criteria',
                                   state='paused',goal=self.goal['id'],version=1)
        preview = self.sessions.preview(self.a,sid,1)
        self.assertEqual(preview['event'],'preview')
        self.assertEqual(len(self.sessions.timeline(self.a,sid)),1)
        self.assertEqual(preview['restore']['changes']['goals']['changed'],[self.goal['id']])
        self.assertEqual(preview['restore']['focus'],dict(status='changed',saved_goal_id=self.goal['id'],
                         saved_version=1,current_goal_id=self.goal['id'],current_version=2))
        restored = self.sessions.restore(self.a,sid,1,1)
        self.assertEqual(restored['event'],'restore')
        self.assertEqual(restored['restore'], preview['restore'])
        self.assertEqual(restored['snapshot']['focus']['state'],'paused')
        self.assertEqual(restored['snapshot']['focus']['version'],2)
        self.assertEqual(self.ws.goals(self.a),[replacement])
        self.assertEqual(len(self.ws.history(self.a,self.goal['id'])),2)
        self.assertTrue(restored['restore']['review_required'])
        self.assertFalse(restored['restore']['evidence_reused'])
        self.assertFalse(restored['restore']['permissions_restored'])
        self.assertEqual(restored['restore']['replayed'],0)
        self.assertNotIn(PRIVATE,json.dumps(restored))
        self.assertEqual(recover.SessionRecovery(self.path).get(self.a,sid),restored)

    def test_expired_running_jobs_display_only_and_private_ledgers_byte_values_unchanged(self):
        _, _, job, paid, linked = self._ledgers()
        first = self.sessions.start(self.a,self.goal['id'])
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE studio_audit_jobs SET state='running',attempts=1,owner=?,expires=0,error=? WHERE id=?",
                       (PRIVATE+' owner',PRIVATE+' error',job))
            db.execute("UPDATE studio_router_runs SET expires=0,error=?,result=? WHERE id=?",
                       (PRIVATE+' failure',json.dumps({'answer':PRIVATE+' result'}),paid))
        def actual():
            with closing(sqlite3.connect(self.path)) as cx:
                return {t:cx.execute(f'SELECT * FROM {t} ORDER BY 1').fetchall()
                        for t in ('goals','checkpoints','studio_router_runs','studio_audit_jobs')}
        before = actual()
        restored = self.sessions.restore(self.a,first['id'],1,1)
        self.assertEqual(before,actual())  # absolutely no re-claim, sync, retry or goal mutation
        states = {r['id']:r for r in restored['snapshot']['runs']}
        self.assertEqual((states[paid]['state'],states[paid]['stored_state']),('interrupted','running'))
        self.assertEqual((states[linked]['state'],states[linked]['stored_state']),('interrupted','queued'))
        self.assertTrue(states[paid]['lease_expired'])
        self.assertEqual(restored['restore']['interrupted']['jobs'], [job])
        self.assertEqual(set(restored['restore']['interrupted']['runs']), {paid,linked})
        self.assertNotIn(PRIVATE,json.dumps(restored))
        with closing(sqlite3.connect(self.path)) as db:
            raw = b' '.join(x[0] for x in db.execute('SELECT snapshot FROM studio_recovery_events'))
        for marker in (PRIVATE,'request-sensitive','local-sensitive','deepseek','qwen3:4b-instruct','approved','payload_hash'):
            self.assertNotIn(marker.encode(),raw)

    def test_history_default_checkpoint_and_restore_does_not_restore_from_a_restore(self):
        a = self.sessions.start(self.a,self.goal['id'])
        another = self.ws.save(self.a,'Different goal','plan')
        b = self.sessions.checkpoint(self.a,a['id'],1,another['id'])
        self.assertEqual(b['goal_id'],another['id'])
        c = self.sessions.restore(self.a,a['id'],2,1)
        self.assertEqual(c['goal_id'],self.goal['id'])
        self.assertEqual(c['checkpoint_version'],1)
        preview = self.sessions.preview(self.a,a['id'])
        self.assertEqual((preview['checkpoint_version'],preview['goal_id']),(2,another['id']))
        with self.assertRaises(ValueError):
            self.sessions.restore(self.a,a['id'],3,3)
        self.assertEqual([r['version'] for r in self.sessions.timeline(self.a,a['id'])],[3,2,1])
        with patch.object(recover,'MAX_HISTORY',2):
            self.assertEqual([r['version'] for r in self.sessions.timeline(self.a,a['id'])],[3,2])

    def test_concurrent_expected_version_wins_once_and_event_insert_failure_rolls_back(self):
        first = self.sessions.start(self.a)
        def save(_):
            try:
                return self.sessions.checkpoint(self.a,first['id'],1)['version']
            except recover.SessionConflict:
                return None
        with ThreadPoolExecutor(5) as pool:
            result = list(pool.map(save,range(7)))
        self.assertEqual(result.count(2),1)
        self.assertEqual(result.count(None),6)
        with self.assertRaises(recover.SessionConflict):
            self.sessions.restore(self.a,first['id'],1)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("""CREATE TRIGGER reject_test_event BEFORE INSERT ON studio_recovery_events
                       BEGIN SELECT RAISE(ABORT,'fixture failure'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.sessions.restore(self.a,first['id'],2)
        self.assertEqual(self.sessions.get(self.a,first['id'])['version'],2)
        self.assertEqual(len(self.sessions.timeline(self.a,first['id'])),2)

    def test_foreign_sessions_goals_and_missing_focus_are_not_exposed(self):
        sid = self.sessions.start(self.a,self.goal['id'])['id']
        for action in (lambda:self.sessions.start(self.a,self.other['id']),
                       lambda:self.sessions.checkpoint(self.a,sid,1,self.other['id']),
                       lambda:self.sessions.preview(self.b,sid),
                       lambda:self.sessions.get(self.b,sid),
                       lambda:self.sessions.timeline(self.b,sid),
                       lambda:self.sessions.restore(self.b,sid,1),
                       lambda:self.sessions.checkpoint(self.a,sid,True),
                       lambda:self.sessions.restore(self.a,sid,None)):
            with self.assertRaises(ValueError):
                action()
        self.assertEqual(self.sessions.list(self.b),[])
        # Reassignment is simulated in this private fixture; no read from the foreign goal.
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE goals SET folder=?,title=? WHERE id=?",(self.b,'OTHER PROJECT PRIVATE',self.goal['id']))
        restored = self.sessions.restore(self.a,sid,1)
        self.assertIsNone(restored['goal_id'])
        self.assertIsNone(restored['snapshot']['focus'])
        self.assertEqual(restored['restore']['focus']['status'],'missing')
        self.assertNotIn('OTHER PROJECT PRIVATE',json.dumps(restored))

    def test_truncated_views_are_bounded_focus_retained_and_window_changes_not_deletions(self):
        for i in range(4):
            self.ws.save(self.a,f'fixture {i}','step')
        with patch.object(recover,'MAX_ITEMS',2):
            first = self.sessions.start(self.a,self.goal['id'])
            self.assertEqual(len(first['snapshot']['goals']),2)
            self.assertEqual(first['snapshot']['counts']['goals'],5)
            self.assertTrue(first['snapshot']['truncated']['goals'])
            self.assertEqual(first['snapshot']['focus']['id'],self.goal['id'])
            newest = self.ws.save(self.a,'new','step')
            diff = self.sessions.preview(self.a,first['id'])['restore']['changes']['goals']
            self.assertEqual(diff['entered_view'],[newest['id']])
            self.assertEqual(len(diff['left_view']),1)
            self.assertEqual(len(self.ws.goals(self.a)),6)

    def test_reject_legacy_db_and_corrupt_snapshot_without_exposing_raw_bytes(self):
        missing = self.root/'missing.sqlite3'
        with self.assertRaises(sqlite3.OperationalError):
            recover.SessionRecovery(missing)
        self.assertFalse(missing.exists())
        legacy = self.root/'old.sqlite3'
        with closing(sqlite3.connect(legacy)) as db, db:
            db.execute('CREATE TABLE projects(id TEXT PRIMARY KEY, name TEXT)')
        initial = legacy.read_bytes()
        with self.assertRaises(ValueError):
            recover.SessionRecovery(legacy)
        self.assertEqual(legacy.read_bytes(),initial)
        sid = self.sessions.start(self.a)['id']
        bad = b'{"irrelevant":"PRIVATE_FIXTURE_DATA_DO_NOT_COPY"}'
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('UPDATE studio_recovery_events SET snapshot=? WHERE session_id=?',(bad,sid))
        with self.assertRaises(ValueError) as error:
            self.sessions.get(self.a,sid)
        self.assertNotIn(PRIVATE,str(error.exception))
