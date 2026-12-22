"""Temporary Studio DB / source fixtures; no model, legacy writes or server."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from studio import architecture_versions as av
from studio.workspace import Workspace


def digest(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True, ensure_ascii=False,
                                     separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def node(path, marker='base'):
    return {'id':path, 'path':path, 'language':'python', 'sha256':digest([path,marker]),
            'symbols':[{'kind':'function','name':'read','line':3}]}


def edge(nodes, src, dst):
    h = next(n['sha256'] for n in nodes if n['id'] == src)
    return {'id':digest([src,dst,'python_import']), 'source':src, 'target':dst, 'kind':'python_import',
            'evidence':[dict(path=src, line=1, column=1, sha256=h, reference=dst[:-3])]}


def seal(g):
    g['graph_hash'] = digest({k:v for k,v in g.items() if k != 'graph_hash'})
    return g


def graph(root, nodes=None, pairs=(('a.py','b.py'),)):
    nodes = nodes if nodes is not None else [node(p) for p in ('a.py','b.py','c.py')]
    edges = [edge(nodes,src,dst) for src,dst in pairs]
    return seal({'version':av.VERSION, 'inventory_hash':digest([digest(os.path.normcase(str(root))),
                 [[n['path'],n['sha256']] for n in sorted(nodes, key=lambda n:n['path'])]]),
                 'nodes':nodes, 'edges':edges, 'unresolved':[],
                 'metrics':dict(nodes=len(nodes),edges=len(edges),evidence=len(edges),unresolved=0,
                                files_parsed=len(nodes), unsupported_files=0,parse_errors=0,parser_unavailable=0)})


class ArchitectureVersionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.path = self.root / 'studio.sqlite3'
        ws = Workspace(self.path)
        self.repo = self.root / 'one'
        self.repo.mkdir()
        (self.root/'two').mkdir()
        self.a = ws.add(str(self.repo))['id']
        self.b = ws.add(str(self.root/'two'))['id']
        self.store = av.ArchitectureVersions(self.path)

    def fixture(self, *args, folder=None, **kwargs):
        return graph(self.repo if folder in (None, self.a) else self.root/'two', *args, **kwargs)

    def test_scoped_concurrent_dedup_without_erasing_versions(self):
        g = self.fixture()
        with ThreadPoolExecutor(5) as pool:
            rows = list(pool.map(lambda _: self.store.capture(self.a,g), range(6)))
        ids = {x['id'] for x in rows}
        self.assertEqual(len(ids), 1)
        first = rows[0]
        actual = self.store.capture(self.a,g,kind='actual')
        with self.assertRaises(ValueError):
            self.store.capture(self.b,g)  # canonical graphs are bound to their registered root
        foreign = self.store.capture(self.b,self.fixture(folder=self.b))
        self.assertEqual(len({first['id'],actual['id'],foreign['id']}), 3)
        latest = self.store.capture(self.a,self.fixture(pairs=()))
        store2 = av.ArchitectureVersions(self.path)
        self.assertEqual(store2.get(self.a, first['id']), first)
        self.assertEqual(store2.capture(self.a,g), first)
        self.assertEqual([r['id'] for r in store2.list(self.a)], [latest['id'],actual['id'],first['id']])
        self.assertTrue(all('graph' not in row for row in store2.list(self.a)))
        with patch.object(av, 'MAX_HISTORY', 1):
            self.assertEqual([r['id'] for r in store2.list(self.a)], [latest['id']])

    def test_delta_classifies_every_id_once_even_when_evidence_has_changed(self):
        a = self.store.capture(self.a, self.fixture(pairs=(('a.py','b.py'),('c.py','a.py'))))
        ns = [node('a.py','new'),node('b.py'),node('d.py')]
        changed = self.fixture(ns, (('a.py','b.py'),('d.py','a.py')))
        after = self.store.capture(self.a, changed, 'actual')
        delta = self.store.compare(self.a, a['id'], after['id'])
        self.assertEqual(delta['nodes'], dict(added=['d.py'],removed=['c.py'],changed=['a.py']))
        key = lambda a,b: digest([a,b,'python_import'])
        self.assertEqual(delta['edges'], dict(added=[key('d.py','a.py')], removed=[key('c.py','a.py')],
                                               changed=[key('a.py','b.py')]))
        self.assertEqual(delta['counts'], dict(nodes={'added':1,'removed':1,'changed':1},
                                               edges={'added':1,'removed':1,'changed':1}))
        self.assertIsNone(delta['proposal_check'])
        same = self.store.compare(self.a, a['id'], a['id'])
        self.assertFalse(any(same['edges'].values()) or any(same['nodes'].values()))

    def test_reordered_supporting_rows_are_not_an_edge_or_symbol_change(self):
        a = self.fixture()
        a['edges'][0]['evidence'].append(dict(a['edges'][0]['evidence'][0], line=2))
        a['nodes'][0]['symbols'].append(dict(a['nodes'][0]['symbols'][0], name='write', line=5))
        a['metrics']['evidence'] = 2
        before = self.store.capture(self.a, seal(a))
        b = deepcopy(a)
        b['edges'][0]['evidence'].reverse()
        b['nodes'][0]['symbols'].reverse()
        after = self.store.capture(self.a, seal(b))
        delta = self.store.compare(self.a, before['id'], after['id'])
        self.assertFalse(any(delta['edges'].values()) or any(delta['nodes'].values()))

    def test_proposal_only_has_planned_hypotheses_and_never_touches_files_or_base(self):
        fixture = self.repo / 'a.py'
        fixture.write_bytes(b'import b\n')
        base = self.store.capture(self.a, self.fixture())
        old = base['graph']['edges'][0]['id']
        new = dict(source='b.py',target='c.py',kind='python_import')
        plan = self.store.propose(self.a, base['id'], 'Split module', [new], [old])
        self.assertEqual((plan['kind'], plan['base_id']), ('proposed', base['id']))
        self.assertEqual(self.store.propose(self.a, base['id'], 'Split module', [new], [old]), plan)
        addition, = plan['graph']['edges']
        self.assertEqual(addition, {**new,'planned':True,'evidence':[],
                                    'id':digest(['b.py','c.py','python_import'])})
        self.assertEqual(self.store.get(self.a,base['id']), base)
        self.assertEqual(fixture.read_bytes(), b'import b\n')
        actual = self.store.capture(self.a, self.fixture(pairs=(('b.py','c.py'),)), 'actual')
        result = self.store.compare(self.a, plan['id'], actual['id'])
        self.assertEqual(result['edges'], {'added':[],'removed':[], 'changed':[addition['id']]})
        self.assertEqual(result['proposal_check'], dict(added_now_observed=[addition['id']], added_not_observed=[],
                                                       removed_still_observed=[], removed_no_longer_observed=[old]))
        unchanged = self.store.capture(self.a, self.fixture(), 'actual')
        check = self.store.compare(self.a, plan['id'], unchanged['id'])['proposal_check']
        self.assertEqual(check['added_not_observed'], [addition['id']])
        self.assertEqual(check['removed_still_observed'], [old])

    def test_bad_edits_empty_duplicates_forged_evidence_and_foreign_base_rejected(self):
        base = self.store.capture(self.a, self.fixture())
        added = dict(source='b.py', target='a.py', kind='depends_on')
        old = base['graph']['edges'][0]['id']
        for adds,dels in (([],[]),([added,added],[]),([dict(added,target='missing.py')],[]),
                          ([dict(added,kind='unknown')],[]),([],[old,old]),([],['a'*64]),
                          ([dict(added, evidence=[])],[]),([dict(added,planned=True)],[]),
                          ([dict(source='a.py',target='b.py',kind='python_import')],[old])):
            with self.subTest(adds=adds,dels=dels), self.assertRaises(ValueError):
                self.store.propose(self.a,base['id'],'review',adds,dels)
        plan = self.store.propose(self.a,base['id'],'review',[added],[])
        for action in (lambda: self.store.capture(self.a,plan['graph']),
                       lambda: self.store.capture(self.a,self.fixture(),kind='proposed'),
                       lambda: self.store.propose(self.a,plan['id'],'nested',[added],[]),
                       lambda: self.store.propose(self.b,base['id'],'foreign',[added],[]),
                       lambda: self.store.get(self.b,plan['id']),
                       lambda: self.store.compare(self.b,base['id'],plan['id'])):
            with self.assertRaises(ValueError):
                action()
        self.assertEqual(self.store.list(self.b), [])

    def test_graph_integrity_sizes_paths_and_evidence_fail_closed(self):
        g = self.fixture()
        bad = []
        for edit in (lambda x: x['nodes'].append(deepcopy(x['nodes'][0])),
                     lambda x: x['edges'].append(deepcopy(x['edges'][0])),
                     lambda x: x['edges'][0].update(target='absent.py'),
                     lambda x: x['edges'][0]['evidence'][0].update(sha256='1'*64),
                     lambda x: x['edges'][0]['evidence'][0].update(text='private raw snippet'),
                     lambda x: x['edges'][0].update(evidence=[]),
                     lambda x: x['nodes'][0].update(id='../escape.py',path='../escape.py'),
                     lambda x: x['unresolved'].append(dict(source='outside',line=1,sha256='1'*64,
                                                           reference='x',reason='unknown'))):
            copy = deepcopy(g)
            edit(copy)
            bad.append(seal(copy))
        bad.extend((dict(g, graph_hash='0'*64), dict(g, inventory_hash='bad')))
        for item in bad:
            with self.assertRaises(ValueError):
                self.store.capture(self.a, item)
        for limit in ('MAX_BYTES','MAX_NODES','MAX_EDGES'):
            with patch.object(av,limit,0), self.assertRaises(ValueError):
                self.store.capture(self.a,g)
        self.assertEqual(self.store.list(self.a), [])

    def test_store_rejects_legacy_and_missing_db_before_any_writes(self):
        legacy = self.root / 'map.sqlite3'
        with closing(sqlite3.connect(legacy)) as db:
            db.execute('CREATE TABLE projects(id TEXT PRIMARY KEY, name TEXT)')
            db.commit()
        original = legacy.read_bytes()
        with self.assertRaises(ValueError):
            av.ArchitectureVersions(legacy)
        self.assertEqual(legacy.read_bytes(), original)
        absent = self.root / 'new.sqlite3'
        with self.assertRaises(sqlite3.OperationalError):
            av.ArchitectureVersions(absent)
        self.assertFalse(absent.exists())

    def test_builder_real_fixture_captured_then_source_edit_compared(self):
        from studio.architecture_graph import build_graph
        (self.repo/'a.py').write_bytes(b'import b\n')
        (self.repo/'b.py').write_bytes(b'VALUE = 1\n')
        first = self.store.capture(self.a, build_graph(self.repo))
        (self.repo/'a.py').write_bytes(b'# no more import\n')
        actual = self.store.capture(self.a, build_graph(self.repo), 'actual')
        delta = self.store.compare(self.a,first['id'],actual['id'])
        self.assertEqual(delta['nodes']['changed'], ['a.py'])
        self.assertEqual(delta['counts']['edges']['removed'], 1)
