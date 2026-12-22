"""Execution journal invariants. No live workspace, model calls, or network."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from studio import router_runs as journal
from studio.audit_queue import AuditQueue
from studio.router_runs import RouterRuns
from studio.workspace import Workspace


HASH = hashlib.sha256(b'raw private fixture input').hexdigest()
MODEL = 'qwen3:4b-instruct'


def plan():
    return dict(kind='review', mode='hybrid', preference='deepseek', provider='deepseek',
                action='review', state='needs_approval', reason='Exact text confirmed.', code='approval',
                model='deepseek-fixture', requires_approval=True, external_calls=1,
                alternatives=[dict(provider='codex', action='none', state='blocked', reason='Manual only.',
                                   code='manual')])


class RouterRunsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.path = root / 'studio.sqlite3'
        ws = Workspace(self.path)
        for label in ('a', 'b'):
            (root / label).mkdir()
            setattr(self, label, ws.add(str(root / label))['id'])
        self.runs = RouterRuns(self.path)
        self.jobs = AuditQueue(self.path)

    def put(self, key='req', folder=None):
        return self.runs.create(self.a if folder is None else folder, key, plan(), HASH)

    def test_exact_dedup_plan_hash_scope_and_no_raw_request(self):
        a = self.put()
        restarted = RouterRuns(self.path)
        reordered = dict(reversed(list(plan().items())))
        self.assertEqual(restarted.create(self.a, 'req', reordered, HASH), a)
        for p, h in ((dict(plan(), reason='Changed.'), HASH), (plan(), '0' * 64)):
            with self.assertRaises(ValueError):
                restarted.create(self.a, 'req', p, h)
        self.assertNotEqual(self.put(folder=self.b)['id'], a['id'])
        for fn in (restarted.get, restarted.begin):
            with self.assertRaises(ValueError):
                fn(self.b, a['id'])
        self.assertNotIn(b'raw private fixture input', self.path.read_bytes())
        with self.assertRaises(ValueError):
            self.runs.create(self.a, 'extra', dict(plan(), query='raw private fixture input'), HASH)
        with self.assertRaises(ValueError):
            self.runs.create(self.a, 'key with spaces', plan(), HASH)

    def test_parallel_create_and_begin_dispatch_once_across_independent_instances(self):
        barrier = threading.Barrier(6)
        def request(_):
            runs = RouterRuns(self.path)
            row = runs.create(self.a, 'same', plan(), HASH)
            barrier.wait(timeout=10)
            began = runs.begin(self.a, row['id'])
            if began:
                runs.finish(self.a, row['id'], 'result_ready', {'answer': 'one'}, usage={'external_calls': 1})
            return row['id'], began
        with ThreadPoolExecutor(6) as pool:
            outcomes = list(pool.map(request, range(6)))
        ids = {i for i, _ in outcomes}
        self.assertEqual(len(ids), 1)
        self.assertEqual(sum(b for _, b in outcomes), 1)
        self.assertFalse(self.runs.begin(self.a, next(iter(ids))))
        self.assertEqual(self.runs.get(self.a, next(iter(ids)))['usage'], {'external_calls': 1})

    def test_claim_is_fenced_to_winning_thread_and_instance(self):
        row = self.put()
        self.assertTrue(self.runs.begin(self.a, row['id']))
        other = RouterRuns(self.path)
        with self.assertRaises(ValueError):
            other.finish(self.a, row['id'], 'result_ready', {'fake': True})
        with ThreadPoolExecutor(1) as pool, self.assertRaises(ValueError):
            pool.submit(self.runs.finish, self.a, row['id'], 'result_ready', {'fake': True}).result()
        self.assertEqual(self.runs.finish(self.a, row['id'], 'handoff_ready', {'message': 'prepared'})['state'],
                         'handoff_ready')

    def test_expired_unknown_external_outcome_never_replays_even_after_restart(self):
        row = self.put()
        self.assertTrue(self.runs.begin(self.a, row['id']))
        with patch.object(journal.time, 'time', return_value=time.time() + journal.LEASE_SECONDS + 1):
            restarted = RouterRuns(self.path)
            recovered = restarted.get(self.a, row['id'])
            self.assertEqual(recovered['state'], 'interrupted')
            self.assertFalse(restarted.begin(self.a, row['id']))
            self.assertEqual(self.runs.finish(self.a, row['id'], 'result_ready', {'late': True}), recovered)
        self.assertEqual(self.put(), recovered)
        self.assertIsNone(self.put()['result'])
        self.assertFalse(self.runs.begin(self.a, row['id']))

    def test_result_is_bounded_redacted_and_absent_from_history(self):
        row = self.put()
        self.runs.begin(self.a, row['id'])
        for result, usage in (({'large': 'я' * journal.MAX_RESULT}, None), ({'n': float('nan')}, None),
                              ({}, {'token': 'secret'}), ({}, {'elapsed_ms': -1}), ({}, {'input_tokens': True}),
                              ({}, {'external_calls': 2**60})):
            with self.assertRaises(ValueError):
                self.runs.finish(self.a, row['id'], 'result_ready', result, usage=usage)
        report = {'answer': 'output-only fixture', 'tokens': 8, 'api_key': 'never-store-this-fixture',
                  'nested': [{'sample': 'Bearer 0fakecredential12345'}]}
        stats = {'total_tokens': 8, 'input_tokens': None, 'external_calls': 1}
        end = self.runs.finish(self.a, row['id'], 'result_ready', report, usage=stats)
        self.assertEqual(end['usage'], stats)
        self.assertEqual(end['result']['answer'], report['answer'])
        history = self.runs.list(self.a)
        self.assertNotIn('result', history[0])
        self.assertNotIn('output-only fixture', json.dumps(history))
        for secret in (b'never-store-this-fixture', b'0fakecredential12345'):
            self.assertNotIn(secret, self.path.read_bytes())

    def test_errors_are_safe_and_failure_never_redispatches(self):
        for state in ('failed', 'blocked', 'interrupted'):
            row = self.put(state)
            self.runs.begin(self.a, row['id'])
            end = self.runs.finish(self.a, row['id'], state, result={'raw': 'secret-fixture'},
                                   error=RuntimeError('secret-fixture'))
            self.assertNotIn('secret-fixture', json.dumps(end))
            self.assertIsNone(end['result'])
            self.assertTrue(end['error'])
            self.assertFalse(self.runs.begin(self.a, row['id']))
        self.assertNotIn(b'secret-fixture', self.path.read_bytes())

    def test_linked_jobs_require_scope_and_only_queue_can_resume(self):
        row = self.put()
        self.runs.begin(self.a, row['id'])
        foreign = self.jobs.enqueue(self.b, 'fixture', MODEL, 'other')
        with self.assertRaises(ValueError):
            self.runs.link_audit(self.a, row['id'], foreign['id'])
        self.jobs.cancel(self.b, foreign['id'])
        job = self.jobs.enqueue(self.a, 'fixture', MODEL, 'local')
        linked = self.runs.link_audit(self.a, row['id'], job['id'])
        self.assertEqual(linked['state'], 'queued')
        self.assertEqual(linked['job_id'], job['id'])
        observed = []
        def fail(*args):
            observed.append(self.runs.sync_audit(self.a, row['id'], 'running')['state'])
            raise RuntimeError('error-not-for-history')
        self.jobs.run_next(fail)
        self.assertEqual(observed, ['running'])
        marked = self.runs.sync_audit(self.a, row['id'], 'queued', error='error-not-for-history')
        self.assertEqual(marked['state'], 'failed')
        self.assertNotIn('error-not-for-history', marked['error'])
        self.assertFalse(self.runs.begin(self.a, row['id']))
        self.jobs.resume(self.a, job['id'])
        self.assertEqual(self.runs.sync_audit(self.a, row['id'], 'failed')['state'], 'queued')
        self.jobs.run_next(lambda *_: {'answer': 'local-only-result', 'input_tokens': 8})
        self.assertEqual(self.runs.sync_audit(self.a, row['id'], 'running')['state'], 'result_ready')
        end = self.runs.sync_audit(self.a, row['id'], 'result_ready', usage={'input_tokens': 8})
        self.assertEqual(end['usage'], {'input_tokens': 8})
        self.assertIsNone(end['result'])
        self.assertNotIn('local-only-result', json.dumps(self.runs.list(self.a)))

    def test_cancelled_audit_and_ledger_scope(self):
        row = self.put()
        self.runs.begin(self.a, row['id'])
        job = self.jobs.enqueue(self.a, 'fixture', MODEL, 'local')
        self.runs.link_audit(self.a, row['id'], job['id'])
        self.jobs.cancel(self.a, job['id'])
        self.assertEqual(self.runs.sync_audit(self.a, row['id'], 'queued')['state'], 'cancelled')
        for action in (lambda: self.runs.sync_audit(self.b, row['id'], 'cancelled'),
                       lambda: self.runs.finish(self.a, row['id'], 'result_ready')):
            with self.assertRaises(ValueError):
                action()

    def test_reject_legacy_or_missing_db_leave_bytes_and_schema_alone(self):
        path = self.path.with_name('legacy.sqlite3')
        with closing(sqlite3.connect(path)) as db:
            db.execute('CREATE TABLE projects(id TEXT PRIMARY KEY, name TEXT)')
            db.commit()
        before = path.read_bytes()
        with self.assertRaises(ValueError):
            RouterRuns(path)
        self.assertEqual(before, path.read_bytes())
        absent = path.with_name('absent.sqlite3')
        with self.assertRaises(sqlite3.OperationalError):
            RouterRuns(absent)
        self.assertFalse(absent.exists())
