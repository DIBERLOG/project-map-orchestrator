"""AuditQueue entry-point tests; only synthetic callbacks and temporary Studio DBs."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

from studio import audit_queue as module
from studio.audit_queue import AuditQueue
from studio.workspace import Workspace


MODEL = 'qwen3:4b-instruct'


class AuditQueueTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root / 'workspace.sqlite3'
        ws = Workspace(self.path)
        self.folders = []
        for name in ('one', 'two'):
            repo = self.root / name
            repo.mkdir()
            self.folders.append(ws.add(str(repo))['id'])
        self.folder, self.other = self.folders
        self.queue = AuditQueue(self.path)

    def put(self, key='key', folder=None, query='fixture'):
        return self.queue.enqueue(self.folder if folder is None else folder, query, MODEL, key)

    def test_request_id_is_scoped_exactly_once_even_across_restarts(self):
        with ThreadPoolExecutor(4) as pool:
            jobs = list(pool.map(lambda _: self.put(), range(8)))
        self.assertEqual(len({j['id'] for j in jobs}), 1)
        self.assertNotEqual(jobs[0]['id'], self.put(folder=self.other)['id'])
        self.assertEqual(len(self.queue.list(self.folder)), 1)
        with self.assertRaises(ValueError):
            self.put(query='different')
        with self.assertRaises(ValueError):
            self.queue.enqueue(self.folder, 'fixture', 'qwen3:8b', 'key')
        result = self.queue.run_next(lambda f, q, m: {'example': f})
        self.assertEqual(result['state'], 'result_ready')
        self.assertEqual(result['result'], {'example': self.folder})
        self.queue = AuditQueue(self.path)
        self.assertEqual(result, self.put())
        self.assertEqual(result, self.queue.get(self.folder, result['id']))
        with self.assertRaises(ValueError):
            self.queue.get(self.other, result['id'])

    def test_two_instances_cannot_claim_concurrently(self):
        first = self.put()
        second = self.put('next', folder=self.other)
        other = AuditQueue(self.path)
        entered, release = threading.Event(), threading.Event()

        def wait(folder, query, model):
            entered.set()
            self.assertTrue(release.wait(5))
            return {'ok': True}

        with ThreadPoolExecutor(1) as pool:
            task = pool.submit(self.queue.run_next, wait)
            try:
                self.assertTrue(entered.wait(5))
                self.assertEqual(other.get(self.folder, first['id'])['state'], 'running')
                later = Mock()
                self.assertIsNone(other.run_next(later))
                later.assert_not_called()
            finally:
                release.set()
            self.assertEqual(task.result(5)['result'], {'ok': True})
        run = Mock(return_value={})
        self.assertEqual(other.run_next(run)['id'], second['id'])
        run.assert_called_once_with(self.other, 'fixture', MODEL)

    def test_cancel_before_start_never_calls_worker(self):
        job = self.put()
        cancelled = self.queue.cancel(self.folder, job['id'])
        self.assertEqual(cancelled, self.queue.cancel(self.folder, job['id']))
        self.assertEqual((cancelled['state'], cancelled['attempts']), ('cancelled', 0))
        audit = Mock()
        self.assertIsNone(self.queue.run_next(audit))
        audit.assert_not_called()
        with self.assertRaises(ValueError):
            self.queue.resume(self.folder, job['id'])

    def test_cancel_during_call_discards_result_and_holds_worker_slot(self):
        first = self.put()
        self.put('next')
        other = AuditQueue(self.path)

        def cancel(folder, query, model):
            cancelled = other.cancel(folder, first['id'])
            self.assertEqual(cancelled['state'], 'cancelled')
            self.assertIsNone(other.run_next(lambda *args: self.fail('unexpected claim')))
            return {'discard': True}

        end = self.queue.run_next(cancel)
        self.assertEqual((end['state'], end['result'], end['error']), ('cancelled', None, None))
        self.assertEqual(other.run_next(lambda *a: {})['state'], 'result_ready')

    def test_no_implicit_retry_no_error_disclosure_two_attempts_total(self):
        first = self.put()
        job_id = first['id']
        fail = Mock(side_effect=RuntimeError('token=synthetic-secret'))
        for attempt in (1, 2):
            end = self.queue.run_next(fail)
            self.assertEqual((end['state'], end['attempts']), ('failed', attempt))
            self.assertNotIn('synthetic-secret', end['error'])
            self.assertIsNone(self.queue.run_next(fail))
            if attempt == 1:
                self.assertEqual(self.queue.resume(self.folder, job_id)['state'], 'queued')
        self.assertEqual(fail.call_count, 2)
        with self.assertRaises(ValueError):
            self.queue.resume(self.folder, job_id)

    def test_actual_process_loss_does_not_repeat_job_on_restart(self):
        job = self.put()
        # Terminate only this test's own synthetic subprocess, inside its callback.
        code = ("import os,sys; from studio.audit_queue import AuditQueue; "
                "AuditQueue(sys.argv[1]).run_next(lambda *_: os._exit(23))")
        child = subprocess.run([sys.executable, '-B', '-c', code, str(self.path)],
                               cwd=Path(__file__).resolve().parents[1], timeout=10)
        self.assertEqual(child.returncode, 23)
        restarted = AuditQueue(self.path)
        probe = Mock(return_value={'ok': True})
        self.assertIsNone(restarted.run_next(probe))
        with patch.object(module.time, 'time', return_value=time.time()+module.LEASE_SECONDS+5):
            self.assertEqual(restarted.get(self.folder, job['id'])['state'], 'interrupted')
        self.assertIsNone(restarted.run_next(probe))
        probe.assert_not_called()
        restarted.resume(self.folder, job['id'])
        row = restarted.run_next(probe)
        self.assertEqual((row['state'], row['attempts'], row['result']), ('result_ready', 2, {'ok': True}))

    def test_old_lease_cannot_return_result_or_overlap_a_resumed_job(self):
        job = self.put()
        other = AuditQueue(self.path)

        def lost(*args):
            with patch.object(module.time, 'time', return_value=time.time()+module.LEASE_SECONDS+5):
                self.assertEqual(other.get(self.folder, job['id'])['state'], 'interrupted')
                other.resume(self.folder, job['id'])
                self.assertIsNone(other.run_next(lambda *a: self.fail('overlapping worker')))
            return {'stale': True}

        end = self.queue.run_next(lost)
        self.assertEqual((end['state'], end['result']), ('queued', None))
        self.assertEqual(other.run_next(lambda *a: {'new': True})['result'], {'new': True})

    def test_heartbeat_renews_a_live_attempt(self):
        job = self.put()

        def live(*args):
            with closing(sqlite3.connect(self.path)) as db:
                def expires():
                    return db.execute('SELECT expires FROM studio_audit_jobs WHERE id=?', (job['id'],)).fetchone()[0]
                first = expires()
                deadline = time.monotonic() + 3
                while time.monotonic() < deadline:
                    if expires() > first:
                        return {'renewed': True}
                    time.sleep(.01)
            return {'renewed': False}

        with patch.object(module, 'HEARTBEAT_SECONDS', .025):
            self.assertEqual(self.queue.run_next(live)['result'], {'renewed': True})

    def test_entry_points_reject_wrong_projects_models_limits_and_results(self):
        for model in ('deepseek:chat', 'qwen3:cloud', 'https://example.test/model'):
            with self.assertRaises(ValueError):
                self.queue.enqueue(self.folder, 'fixture', model, 'a')
        for folder in (True, 0, 100000):
            with self.assertRaises(ValueError):
                self.put(folder=folder)
        with self.assertRaises(ValueError):
            self.put(query=' ')
        with patch.object(module, 'MAX_ACTIVE', 1):
            first = self.put()
            self.assertEqual(self.put()['id'], first['id'])
            with self.assertRaises(ValueError):
                self.put('next', folder=self.other)
        for i, bad in enumerate(([], {'n': float('nan')}, {'blob': 'ё' * module.MAX_RESULT_BYTES})):
            if i:
                self.put(str(i))
            row = self.queue.run_next(lambda *args: bad)
            self.assertEqual((row['state'], row['result']), ('failed', None))
            self.assertEqual(row['error'], module.INVALID_RESULT)
