"""Temporary databases: real static scan, mocked local queue, no provider or live Studio."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from copy import deepcopy
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from studio import recommendations as rules
from studio import recommendation_selection as sel
from studio.audit_queue import AuditQueue
from studio.router import choose_route
from studio.router_runs import RouterRuns
from studio.workspace import Workspace


MODEL = 'qwen3:4b-instruct'


class RecommendationSelectionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.temp = Path(tmp.name).resolve()
        self.path = self.temp/'studio.sqlite3'
        self.ws = Workspace(self.path)
        self.root = self.temp/'one'
        self.root.mkdir()
        (self.temp/'two').mkdir()
        self.a = self.ws.add(str(self.root))['id']
        self.b = self.ws.add(str(self.temp/'two'))['id']
        self.original = self.ws.save(self.a,'Original','Do not alter','Existing criteria')
        # Upgrade a workspace with pre-existing goals and no selection or Router table.
        self.store = sel.RecommendationSelections(self.ws)
        self.jobs, self.runs = AuditQueue(self.path), RouterRuns(self.path)
        self.fixture = self.root/'sample.py'
        self.body = b'# LOCAL_SOURCE_SENTINEL_STAYS_IN_FIXTURE\ndef collect(entries=[]):\n    return entries\n'
        self.fixture.write_bytes(self.body)
        self.report = rules.scan(self.root)
        self.assertTrue(rules.verify_report(self.root, self.report))
        self.card = self.report['cards'][0]
        self.seq = 0

    def route(self, kind='recommendations', folder=None):
        self.seq += 1
        folder = self.a if folder is None else folder
        plan = choose_route(kind,'local','auto','', [MODEL], False,False,0)
        row = self.runs.create(folder,f'req-{self.seq}',plan,'0'*64)
        self.assertTrue(self.runs.begin(folder,row['id']))
        return row['id']

    def complete(self, report=None, **kw):
        report = self.report if report is None else report
        run = self.route(**kw)
        self.runs.finish(kw.get('folder',self.a),run,'result_ready',result=report)
        return run

    def test_select_real_card_atomically_with_preview_values_paused_checkpoint_and_metadata(self):
        run = self.complete()
        result = self.store.select(self.a,run,self.report['report_hash'],self.card)
        self.assertTrue(result['created'])
        goal, link = result['goal'], result['selection']
        self.assertEqual((goal['state'],goal['version']), ('paused',1))
        self.assertEqual((goal['title'],goal['step'],goal['criteria']),
                         (self.card['title'],self.card['proposal'],self.card['check']))
        self.assertEqual((link['run_id'],link['report_hash'],link['goal_id'],link['goal_version']),
                         (run,self.report['report_hash'],goal['id'],1))
        self.assertEqual((link['card_id'],link['affected_files'],link['evidence']),
                         (self.card['id'],self.card['affected_files'],self.card['evidence']))
        history = self.ws.history(self.a,goal['id'])
        self.assertEqual(len(history),1)
        for key in ('title','state','step','criteria','version','changed'):
            self.assertEqual(history[0][key],goal[key])
        self.assertEqual(len(self.ws.history(self.a,self.original['id'])),1)
        self.assertIn(self.original,self.ws.goals(self.a))
        self.assertEqual(self.fixture.read_bytes(), self.body)
        self.assertNotIn('LOCAL_SOURCE_SENTINEL',json.dumps(result))
        self.assertNotIn('report',link)
        self.assertNotIn('query',link)
        self.assertEqual(sel.RecommendationSelections(self.path).list(self.a), [link])

    def test_concurrent_clicks_create_one_goal_checkpoint_and_link(self):
        run = self.complete()
        def choose(_):
            return sel.RecommendationSelections(self.path).select(self.a,run,self.report['report_hash'],self.card)
        with ThreadPoolExecutor(6) as pool:
            outcomes = list(pool.map(choose,range(8)))
        self.assertEqual(sum(r['created'] for r in outcomes),1)
        ids = {r['goal']['id'] for r in outcomes}
        self.assertEqual(len(ids),1)
        self.assertEqual(len(self.ws.goals(self.a)),2)
        self.assertEqual(len(self.ws.history(self.a,next(iter(ids)))),1)
        self.assertEqual(len(self.store.list(self.a)),1)

    def test_repeat_in_later_report_preserves_original_provenance_and_edited_goal(self):
        run1 = self.complete()
        first = self.store.select(self.a,run1,self.report['report_hash'],self.card)
        goal = first['goal']
        edited = self.ws.save(self.a,'Owner changed title','Manual next step','Manual check',
                              state='active',goal=goal['id'],version=1)
        (self.root/'another.py').write_bytes(b'INDEPENDENT = 4\n')
        new = rules.scan(self.root)
        self.assertNotEqual(new['report_hash'], self.report['report_hash'])
        self.assertIn(self.card,new['cards'])
        run2 = self.complete(new)
        second = self.store.select(self.a,run2,new['report_hash'],self.card)
        self.assertFalse(second['created'])
        self.assertEqual(second['goal'],edited)
        self.assertEqual(second['selection'],first['selection'])
        self.assertEqual(len(self.ws.history(self.a,goal['id'])),2)

    def test_only_completed_owned_router_result_and_exact_unchanged_card_allowed(self):
        valid = self.complete()
        in_progress = self.route()
        unrelated = self.complete(kind='architecture')
        for folder,run,report_hash,card in (
                (self.b,valid,self.report['report_hash'],self.card),
                (self.a,in_progress,self.report['report_hash'],self.card),
                (self.a,unrelated,self.report['report_hash'],self.card),
                (self.a,valid,'1'*64,self.card),
                (self.a,valid,self.report['report_hash'],dict(self.card,title='Altered'))):
            with self.assertRaises(ValueError):
                self.store.select(folder,run,report_hash,card)
        altered = dict(self.card,check='Different but self-consistent')
        altered['id'] = rules.card_id({k:v for k,v in altered.items() if k != 'id'})
        with self.assertRaises(ValueError):
            self.store.select(self.a,valid,self.report['report_hash'],altered)
        bad = dict(self.report,cards=[self.card,self.card])
        bad['report_hash'] = rules.report_digest({k:v for k,v in bad.items() if k != 'report_hash'})
        dup = self.complete(bad)
        with self.assertRaises(ValueError):
            self.store.select(self.a,dup,bad['report_hash'],self.card)
        self.assertEqual(self.store.list(self.a),[])
        self.assertEqual(self.ws.goals(self.a),[self.original])

    def test_ai_selection_requires_real_link_to_ready_job_of_correct_role_in_same_folder(self):
        ai_card = dict(self.card, kind='suggestion', rule='local_qwen_anchors')
        ai_card['id'] = rules.card_id({k:v for k,v in ai_card.items() if k != 'id'})
        ai = dict(version=rules.VERSION, method='local_qwen_anchors', model=MODEL, cards=[ai_card],
                  metrics={}, context={'fixture':True}, input_tokens=12, output_tokens=4)
        ai['report_hash'] = rules.report_digest(ai)  # mock local model output, not a live inference
        def linked(role, report):
            run = self.route(kind='recommendation_ai')
            job = self.jobs.enqueue(self.a,'Local request sentinel',MODEL,f'job-{run}',role=role)
            self.runs.link_audit(self.a,run,job['id'])
            for folder in (self.a,self.b):
                with self.assertRaises(ValueError):
                    self.store.select(folder,run,report['report_hash'],report['cards'][0])
            result = self.jobs.run_next(lambda *_: report, specialist=lambda *_: report)
            self.runs.sync_audit(self.a,run,result['state'])
            return run
        wrong = linked('audit', ai)
        with self.assertRaises(ValueError):
            self.store.select(self.a,wrong,ai['report_hash'],ai_card)
        wrong_method = linked('recommendation_ai', self.report)
        with self.assertRaises(ValueError):
            self.store.select(self.a,wrong_method,self.report['report_hash'],self.card)
        right = linked('recommendation_ai', ai)
        chosen = self.store.select(self.a,right,ai['report_hash'],ai_card)
        self.assertEqual(chosen['selection']['run_id'],right)
        self.assertNotIn('Local request sentinel',json.dumps(chosen))
        self.assertEqual(self.store.list(self.b),[])

    def test_transaction_rolls_back_even_when_checkpoint_or_link_insert_fails(self):
        run = self.complete()
        for table in ('checkpoints','studio_recommendation_selections'):
            with closing(sqlite3.connect(self.path)) as db, db:
                db.execute(f"""CREATE TRIGGER reject_selection BEFORE INSERT ON {table}
                               BEGIN SELECT RAISE(ABORT,'fixture fault'); END""")
            with self.assertRaises(sqlite3.IntegrityError):
                self.store.select(self.a,run,self.report['report_hash'],self.card)
            with closing(sqlite3.connect(self.path)) as db, db:
                self.assertEqual(db.execute('SELECT count(*) FROM goals').fetchone()[0],1)
                self.assertEqual(db.execute('SELECT count(*) FROM checkpoints').fetchone()[0],1)
                self.assertEqual(db.execute('SELECT count(*) FROM studio_recommendation_selections').fetchone()[0],0)
                db.execute('DROP TRIGGER reject_selection')
        self.assertTrue(self.store.select(self.a,run,self.report['report_hash'],self.card)['created'])

    def test_reject_unsafe_paths_size_range_hash_unknown_keys_even_in_stored_report(self):
        invalid = []
        for field,value in (('affected_files',['../other.py']),('affected_files',['x:/escape']),
                            ('affected_files',['.git/config']),('affected_files',['nul.py']),
                            ('affected_files',['a/b/../c']),('title','x'*181),('proposal','line\nraw'),
                            ('category','unknown'),('unknown','opaque')):
            invalid.append(dict(self.card,**{field:value}))
        for fields in (dict(line=True),dict(end_line=0),dict(sha256='x'*64),dict(text='raw source')):
            source = dict(self.card['evidence'][0],**fields)
            invalid.append(dict(self.card,evidence=[source]))
        for card in invalid:
            card['id'] = rules.card_id({k:v for k,v in card.items() if k != 'id'})
            report = dict(self.report,cards=[card])
            report['report_hash'] = rules.report_digest({k:v for k,v in report.items() if k != 'report_hash'})
            run = self.complete(report)
            with self.assertRaises(ValueError):
                self.store.select(self.a,run,report['report_hash'],card)
        self.assertEqual(self.store.list(self.a),[])

    def test_legacy_or_absent_db_untouched_and_old_goals_survive_migration(self):
        f = self.temp/'legacy.sqlite3'
        with closing(sqlite3.connect(f)) as db, db:
            db.execute('CREATE TABLE projects(id TEXT PRIMARY KEY, name TEXT)')
        before = f.read_bytes()
        with self.assertRaises(ValueError):
            sel.RecommendationSelections(f)
        self.assertEqual(f.read_bytes(),before)
        missing = self.temp/'missing.sqlite3'
        with self.assertRaises(sqlite3.OperationalError):
            sel.RecommendationSelections(missing)
        self.assertFalse(missing.exists())
        self.assertEqual(self.ws.goals(self.a),[self.original])
        self.assertEqual(self.store.list(self.a),[])
