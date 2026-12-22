"""Source and PMAP snapshot contract tests; all repositories and DBs are temporary."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from studio import snapshots as s
from studio.workspace import Workspace


class SourceFingerprintTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve() / 'source'
        self.root.mkdir()

    def file(self, name, data):
        target = self.root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        return target

    def git(self, *args):
        env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
        env.update(GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull)
        subprocess.run([shutil.which('git'), '-C', str(self.root), '-c', f'core.hooksPath={os.devnull}',
                        '-c', 'core.fsmonitor=false', '-c', 'user.name=Fixture', '-c',
                        'user.email=fixture@example.invalid', '-c', 'commit.gpgSign=false', *args],
                       stdin=subprocess.DEVNULL, capture_output=True, check=True, env=env, timeout=10)

    def test_non_git_deterministic_relevant_scope_ignored_outputs_and_content(self):
        self.file('b.py', b'test marker')
        self.file('docs/a.md', b'abc')
        self.file('dist/junk.js', b'1')
        self.file('photo.png', b'1')
        a = s.capture_fingerprint(self.root)
        self.assertEqual((a['kind'], a['head'], a['file_count']), ('directory', None, 2))
        self.assertNotIn('test marker', json.dumps(a))
        self.file('dist/junk.js', b'changed')
        self.file('.env', b'ignored')
        self.assertEqual(a, s.capture_fingerprint(self.root))
        self.file('docs/a.md', b'abd')
        self.assertNotEqual(a['digest'], s.capture_fingerprint(self.root)['digest'])

    @unittest.skipUnless(shutil.which('git'), 'Git not installed')
    def test_git_tracks_content_untracked_deleted_but_not_ignored_outputs(self):
        self.git('init', '-q')
        self.file('.gitignore', b'dist/\n')
        tracked = self.file('tracked.txt', b'v1')
        self.file('dist/generated.py', b'generated')
        self.assertIsNone(s.capture_fingerprint(self.root)['head'])
        self.git('add', '--', '.gitignore', 'tracked.txt')
        self.git('commit', '-qm', 'fixture')
        a = s.capture_fingerprint(self.root)
        self.assertEqual((a['kind'], a['file_count']), ('git', 2))
        self.assertRegex(a['head'], r'^[0-9a-f]{40,64}$')
        self.file('dist/generated.py', b'other')
        self.assertEqual(a, s.capture_fingerprint(self.root))
        tracked.write_bytes(b'v2')
        edited = s.capture_fingerprint(self.root)
        self.assertEqual(a['head'], edited['head'])
        self.assertNotEqual(a['digest'], edited['digest'])
        untracked = self.file('not-code.bin', b'untracked bytes')
        added = s.capture_fingerprint(self.root)
        self.assertEqual(added['file_count'], 3)
        untracked.unlink()
        tracked.unlink()
        deleted = s.capture_fingerprint(self.root)
        self.assertEqual(deleted['file_count'], 2)  # retained tracked deletion marker
        self.assertNotIn(deleted['digest'], {a['digest'], edited['digest']})
        self.assertEqual(deleted, s.capture_fingerprint(self.root))

    @unittest.skipUnless(shutil.which('git'), 'Git not installed')
    def test_registered_git_subdirectory_has_no_sibling_content(self):
        self.git('init', '-q')
        self.file('sub/x.py', b'x')
        other = self.file('outside.md', b'sibling')
        self.git('add', '--', 'sub', 'outside.md')
        a = s.capture_fingerprint(self.root / 'sub')
        self.assertEqual((a['kind'], a['file_count']), ('git', 1))
        other.write_bytes(b'different')
        self.file('new-sibling.txt', b'second')
        self.assertEqual(a, s.capture_fingerprint(self.root / 'sub'))
        self.file('sub/new.md', b'visible')
        self.assertNotEqual(a, s.capture_fingerprint(self.root / 'sub'))

    def test_links_outside_source_are_not_followed(self):
        other = self.root.parent / 'external'
        other.mkdir()
        (other / 'marker.py').write_bytes(b'not project source')
        link = self.root / 'entry'
        if os.name == 'nt':
            import _winapi
            _winapi.CreateJunction(str(other), str(link))
        else:
            link.symlink_to(other, target_is_directory=True)
        with self.assertRaises(ValueError):
            s.capture_fingerprint(self.root)
        with self.assertRaises(ValueError):
            s.capture_fingerprint(link)

    def test_reject_oversized_count_single_file_and_total_instead_of_skipping(self):
        self.file('a.py', b'abc')
        self.file('b.py', b'def')
        for limit in ('MAX_FILES', 'MAX_FILE_BYTES', 'MAX_TOTAL_BYTES', 'MAX_VISITED'):
            with self.subTest(limit=limit), patch.object(s, limit, 1), self.assertRaises(ValueError):
                s.capture_fingerprint(self.root)


class SnapshotStoreTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.ws = Workspace(root / 'studio.sqlite3')
        self.repo = root / 'a'
        self.repo.mkdir()
        (root / 'b').mkdir()
        self.a = self.ws.add(str(self.repo))['id']
        self.b = self.ws.add(str(root / 'b'))['id']
        self.store = s.SnapshotStore(self.ws.path)
        self.fp = s.capture_fingerprint(self.repo)
        self.payload = {'tasks': [{'id': 'test', 'status': 'open'}], 'version': 1}

    def save(self):
        return self.store.save(self.a, 'project-1', self.fp, self.payload)

    def test_dedup_even_concurrent_persists_across_restart_and_list_metadata_only(self):
        with ThreadPoolExecutor(4) as pool:
            rows = list(pool.map(lambda _: self.save(), range(6)))
        row = rows[0]
        self.assertEqual({r['id'] for r in rows}, {row['id']})
        new_store = s.SnapshotStore(self.ws.path)
        self.assertEqual(new_store.get(self.a, row['id']), row)
        reordered = {'version': 1, 'tasks': self.payload['tasks']}
        self.assertEqual(new_store.save(self.a, 'project-1', self.fp, reordered), row)
        self.assertEqual(new_store.list(self.a, 'project-1'), [{k: v for k, v in row.items() if k != 'payload'}])
        changed = new_store.save(self.a, 'project-1', self.fp, {'version': 2})
        self.assertNotEqual(changed['id'], row['id'])
        with patch.object(s, 'MAX_HISTORY', 1):
            self.assertEqual([r['id'] for r in new_store.list(self.a, 'project-1')], [changed['id']])

    def test_source_and_legacy_staleness_are_independent(self):
        row = self.save()
        check = lambda fp, data: self.store.check(self.a, row['id'], fp, data)
        first = check(self.fp, self.payload)
        self.assertTrue(first['fresh'])
        self.assertNotIn('payload', first)
        (self.repo / 'example.py').write_text('pass', encoding='utf-8')
        new_fp = s.capture_fingerprint(self.repo)
        for fp, data, expected in ((new_fp, self.payload, (False, True)),
                                   (self.fp, {}, (True, False)), (new_fp, {}, (False, False))):
            state = check(fp, data)
            self.assertFalse(state['fresh'])
            self.assertEqual((state['source_fresh'], state['payload_fresh']), expected)
        self.assertEqual(self.store.get(self.a, row['id']), row)  # check never rewrites

    def test_folder_scope_immutable_project_separation_and_missing_project(self):
        a = self.save()
        b = self.store.save(self.b, 'project-1', self.fp, self.payload)
        next_project = self.store.save(self.a, 'project-2', self.fp, self.payload)
        self.assertEqual(len({a['id'], b['id'], next_project['id']}), 3)
        self.assertEqual([i['id'] for i in self.store.list(self.a, 'project-1')], [a['id']])
        for fn in (lambda: self.store.get(self.b, a['id']),
                   lambda: self.store.check(self.b, a['id'], self.fp, {}),
                   lambda: self.store.save(876, 'project', self.fp, {}),
                   lambda: self.store.save(True, 'project', self.fp, {})):
            with self.assertRaises(ValueError):
                fn()

    def test_bad_fingerprint_and_limits_are_rejected_without_partial_history(self):
        for fp, data in ((self.fp, {'huge': 'я' * (s.MAX_PAYLOAD // 2)}),
                         (self.fp, {'n': float('nan')}), (self.fp, []),
                         (dict(self.fp, digest='bad'), {}), (dict(self.fp, file_count=True), {})):
            with self.assertRaises(ValueError):
                self.store.save(self.a, 'project-1', fp, data)
        self.assertEqual(self.store.list(self.a, 'project-1'), [])
