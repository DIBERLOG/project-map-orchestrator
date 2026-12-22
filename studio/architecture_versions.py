"""Immutable Studio-local architecture versions and evidence-aware deltas.

capture() is a trusted-server boundary: the caller builds and freshness-checks
the graph against the folder's registered root. A mathematical digest checks
integrity, not truth. Proposed edges are hypotheses, never observed evidence.
"""
from contextlib import closing, contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path, PureWindowsPath
import re
import sqlite3

VERSION = 'studio-architecture-1'
MAX_BYTES = 2 * 1024 * 1024
MAX_NODES, MAX_EDGES, MAX_CHANGES, MAX_HISTORY = 3000, 12000, 256, 50
KINDS = {'python_import', 'js_import', 'js_export', 'js_require'}
PROPOSAL_KINDS = KINDS | {'depends_on'}
META = 'id,folder,kind,base_id,title,created,graph_hash,inventory_hash,node_count,edge_count,unresolved_count'


def _bytes(value):
    out = bytearray()
    try:
        for chunk in json.JSONEncoder(sort_keys=True, ensure_ascii=False, allow_nan=False,
                                      separators=(',', ':')).iterencode(value):
            if len(chunk) > MAX_BYTES - len(out):
                raise ValueError
            out.extend(chunk.encode('utf-8'))
            if len(out) > MAX_BYTES:
                raise ValueError
    except (ValueError, TypeError, RecursionError, OverflowError):
        raise ValueError('Некорректный JSON или граф превышает 2 МиБ.') from None
    return bytes(out)


def _digest(obj):
    return hashlib.sha256(_bytes(obj)).hexdigest()


def _hex(value):
    return type(value) is str and re.fullmatch(r'[0-9a-f]{64}', value) is not None


def _integer(value, low=0):
    return type(value) is int and low <= value < 2**63


def _text(value, limit, allow_empty=False):
    return (type(value) is str and len(value) <= limit and (allow_empty or bool(value.strip()))
            and all(ord(c) >= 32 and ord(c) != 127 for c in value))


def _path(value):
    return (_text(value, 4096) and not any(p in ('.', '..', '') for p in value.split('/'))
            and not PureWindowsPath(value).drive and '\\' not in value and ':' not in value)


def _keys(obj, required, optional=()):
    return type(obj) is dict and set(required) <= obj.keys() <= set(required) | set(optional)


def _ids(values):
    return {v['id']:v for v in values}


def _validate(obj, *, proposed=False):
    """Validate a detached, size-limited JSON value before storing or diffing."""
    data = _bytes(obj)
    g = json.loads(data)
    if (not _keys(g, ('version','graph_hash','inventory_hash','nodes','edges','unresolved','metrics'))
            or g['version'] != VERSION or not _hex(g['inventory_hash']) or not _hex(g['graph_hash'])
            or g['graph_hash'] != _digest({k:v for k,v in g.items() if k != 'graph_hash'})):
        raise ValueError('Неверный формат или отпечаток архитектурного графа.')
    n, e, u, m = g['nodes'], g['edges'], g['unresolved'], g['metrics']
    if (any(type(x) is not list for x in (n,e,u)) or len(n) > MAX_NODES or len(e) > MAX_EDGES
            or len(u) > MAX_EDGES or type(m) is not dict or len(m) > 24 or
            any(not re.fullmatch('[a-z][a-z_0-9]{0,40}', k) or not _integer(v) for k,v in m.items())):
        raise ValueError('Недопустимый размер или метрики графа.')
    nodes = {}
    for node in n:
        if (not _keys(node, ('id','path','sha256','language','symbols')) or not _path(node['id'])
                or node['id'] != node['path'] or node['id'] in nodes or not _hex(node['sha256'])
                or not _text(node['language'], 64) or type(node['symbols']) is not list):
            raise ValueError('Некорректный или дублированный узел.')
        for sym in node['symbols']:
            if (not _keys(sym, ('name','kind','line')) or not _text(sym['name'], 1024)
                    or not _text(sym['kind'], 64) or not _integer(sym['line'], 1)):
                raise ValueError('Некорректная запись символа.')
        nodes[node['id']] = node

    edges, occurrences = set(), 0
    for edge in e:
        if (not _keys(edge, ('id','source','target','kind','evidence'), ('planned',) if proposed else ())
                or not _path(edge['source']) or not _path(edge['target'])
                or edge['source'] not in nodes or edge['target'] not in nodes or type(edge['kind']) is not str
                or edge['kind'] not in (PROPOSAL_KINDS if proposed else KINDS)
                or edge['id'] != _digest([edge['source'],edge['target'],edge['kind']]) or edge['id'] in edges
                or type(edge['evidence']) is not list):
            raise ValueError('Недопустимое, повторное или висячее ребро.')
        if 'planned' in edge:
            if edge['planned'] is not True or edge['evidence']:
                raise ValueError('Проектное ребро не может иметь фактические доказательства.')
        elif not edge['evidence'] or edge['kind'] not in KINDS:
            raise ValueError('Наблюдаемому ребру нужны исходные доказательства.')
        edges.add(edge['id'])
        occurrences += len(edge['evidence'])
        if occurrences > MAX_EDGES:
            raise ValueError('Слишком много подтверждений в графе.')
        for proof in edge['evidence']:
            if (not _keys(proof, ('path','line','sha256','reference'), ('column',))
                    or proof['path'] != edge['source'] or proof['sha256'] != nodes[edge['source']]['sha256']
                    or not _integer(proof['line'], 1) or not _text(proof['reference'], 4096, True)
                    or ('column' in proof and not _integer(proof['column'], 1))):
                raise ValueError('Доказательство не соответствует исходному файлу.')
    for item in u:
        if (not _keys(item, ('source','line','sha256','reference','reason'), ('column','kind'))
                or not _path(item['source']) or item['source'] not in nodes
                or item['sha256'] != nodes[item['source']]['sha256'] or not _integer(item['line'], 1)
                or not _text(item['reference'], 4096, True) or not _text(item['reason'], 256)
                or ('kind' in item and not _text(item['kind'], 64))
                or ('column' in item and not _integer(item['column'], 1))):
            raise ValueError('Непроверяемая запись неразрешённой ссылки.')
    counts = dict(nodes=len(n), edges=len(e), unresolved=len(u), evidence=occurrences)
    if any(k in m and m[k] != v for k,v in counts.items()):
        raise ValueError('Метрики не соответствуют графу.')
    return g, data


def _positive_id(value):
    if not _integer(value, 1):
        raise ValueError('Некорректный идентификатор.')
    return value


def _delta(left, right, detail):
    a, b = _ids(left), _ids(right)

    def equivalent(x, y):
        # A reordered list of symbols or supporting references is not itself a
        # changed relationship. Compare evidence, including content fingerprints.
        if x == y:
            return True
        x, y = dict(x), dict(y)
        old, new = x.pop(detail), y.pop(detail)
        return x == y and sorted(map(_bytes, old)) == sorted(map(_bytes, new))

    return {'added':sorted(b.keys()-a.keys()), 'removed':sorted(a.keys()-b.keys()),
            'changed':sorted(k for k in a.keys() & b.keys() if not equivalent(a[k], b[k]))}


def _meta(row):
    if row is None:
        raise ValueError('Нет такой архитектурной версии в выбранной папке.')
    return {k:row[k] for k in META.split(',')}


class ArchitectureVersions:
    def __init__(self, path):
        uri = Path(path).resolve().as_uri()
        with closing(sqlite3.connect(uri+'?mode=ro&immutable=1', uri=True)) as probe:
            if not {'id','root','name'} <= {r[1] for r in probe.execute('PRAGMA table_info(folders)')}:
                raise ValueError('Нужна рабочая база Studio, а не PMAP.')
        self._uri = uri + '?mode=rw'
        with self._db(write=True) as db:
            if not {'id','root','name'} <= {r[1] for r in db.execute('PRAGMA table_info(folders)')}:
                raise ValueError('Нужна рабочая база Studio.')
            db.execute("""CREATE TABLE IF NOT EXISTS studio_architecture_versions (
                id INTEGER PRIMARY KEY, folder INTEGER NOT NULL REFERENCES folders(id),
                kind TEXT NOT NULL CHECK(kind IN ('current','actual','proposed')), base_id INTEGER,
                title TEXT NOT NULL, created TEXT NOT NULL, graph_hash TEXT NOT NULL,
                inventory_hash TEXT NOT NULL, node_count INTEGER NOT NULL, edge_count INTEGER NOT NULL,
                unresolved_count INTEGER NOT NULL, dedup TEXT NOT NULL, payload BLOB NOT NULL,
                UNIQUE(folder,kind,dedup), UNIQUE(folder,id),
                FOREIGN KEY(folder,base_id) REFERENCES studio_architecture_versions(folder,id))""")
            db.execute("""CREATE INDEX IF NOT EXISTS studio_architecture_history
                       ON studio_architecture_versions(folder,id DESC)""")

    @contextmanager
    def _db(self, write=False):
        with closing(sqlite3.connect(self._uri, uri=True, timeout=5)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute('PRAGMA foreign_keys=ON')
            if write:
                db.execute('BEGIN IMMEDIATE')
            yield db

    @staticmethod
    def _get(db, folder, version):
        row = db.execute(f'SELECT {META},payload FROM studio_architecture_versions WHERE folder=? AND id=?',
                         (_positive_id(folder), _positive_id(version))).fetchone()
        meta = _meta(row)
        if len(row['payload']) > MAX_BYTES:
            raise ValueError('Версия архитектуры повреждена.')
        graph, _ = _validate(json.loads(row['payload']), proposed=meta['kind'] == 'proposed')
        if (graph['graph_hash'] != meta['graph_hash'] or graph['inventory_hash'] != meta['inventory_hash']
                or meta['node_count'] != len(graph['nodes']) or meta['edge_count'] != len(graph['edges'])
                or meta['unresolved_count'] != len(graph['unresolved'])):
            raise ValueError('Версия архитектуры повреждена.')
        return {**meta, 'graph':graph}

    @staticmethod
    def _save(db, folder, graph, data, kind, base=None, title=''):
        row = db.execute('SELECT root FROM folders WHERE id=?', (_positive_id(folder),)).fetchone()
        if row is None:
            raise ValueError('Сначала зарегистрируйте папку в Studio.')
        # Same identity contract as the canonical builder, without a second file scan.
        # A graph from a different registered root cannot be archived under this folder.
        rootkey = _digest(os.path.normcase(str(Path(row['root']))))
        inventory = [(n['path'], n['sha256']) for n in sorted(graph['nodes'], key=lambda n:n['path'])]
        if graph['inventory_hash'] != _digest([rootkey, inventory]):
            raise ValueError('Граф не соответствует выбранной папке и её перечню исходников.')
        dedup = _digest([base,title,graph['graph_hash']])
        stamp = datetime.now(timezone.utc).isoformat(timespec='milliseconds')
        db.execute("""INSERT INTO studio_architecture_versions
            (folder,kind,base_id,title,created,graph_hash,inventory_hash,node_count,edge_count,
             unresolved_count,dedup,payload) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(folder,kind,dedup) DO NOTHING""",
                   (folder, kind, base, title, stamp, graph['graph_hash'], graph['inventory_hash'],
                    len(graph['nodes']), len(graph['edges']), len(graph['unresolved']), dedup, data))
        row = db.execute(f'SELECT {META} FROM studio_architecture_versions WHERE folder=? AND kind=? AND dedup=?',
                         (folder,kind,dedup)).fetchone()
        return {**_meta(row), 'graph':graph}

    def capture(self, folder, graph, kind='current'):
        if kind not in ('current', 'actual'):
            raise ValueError('Снимок должен быть текущим или фактически наблюдаемым.')
        g, data = _validate(graph)
        with self._db(write=True) as db:
            return self._save(db, folder, g, data, kind)

    def list(self, folder):
        """Unique immutable versions in creation order, newest first; not a scan activity log."""
        with self._db() as db:
            return [_meta(r) for r in db.execute(
                f'SELECT {META} FROM studio_architecture_versions WHERE folder=? ORDER BY id DESC LIMIT ?',
                (_positive_id(folder), MAX_HISTORY))]

    def get(self, folder, id):
        with self._db() as db:
            return self._get(db, folder, id)

    def propose(self, folder, base_id, title, add_edges, remove_edges):
        if not _text(title, 200) or not title.strip():
            raise ValueError('Введите название проекта изменений (до 200 символов).')
        if (type(add_edges) is not list or type(remove_edges) is not list
                or not 1 <= len(add_edges)+len(remove_edges) <= MAX_CHANGES):
            raise ValueError('Нужно задать от 1 до 256 изменений связей.')
        with self._db(write=True) as db:
            base = self._get(db, folder, base_id)
            if base['kind'] == 'proposed':
                raise ValueError('Выберите исходную текущую или фактическую версию, не гипотезу.')
            graph = base['graph']  # detached object; never modify the stored base or the workspace
            nodes, edges = _ids(graph['nodes']), _ids(graph['edges'])
            if (any(not _hex(i) or i not in edges for i in remove_edges)
                    or len(set(remove_edges)) != len(remove_edges)):
                raise ValueError('Не найдена удаляемая связь или она повторяется.')
            for item in add_edges:
                if not _keys(item, ('source','target','kind')):
                    raise ValueError('Проектная связь принимает только source, target и kind.')
                source, target, kind = (item[k] for k in ('source','target','kind'))
                if (not _path(source) or not _path(target) or source not in nodes or target not in nodes
                        or source == target or type(kind) is not str or kind not in PROPOSAL_KINDS):
                    raise ValueError('Некорректные концы или тип проектной связи.')
                key = _digest([source,target,kind])
                if key in edges:
                    raise ValueError('Проектная связь повторяется или уже наблюдалась.')
                edges[key] = dict(id=key, source=source, target=target, kind=kind, planned=True, evidence=[])
            for edge_id in remove_edges:
                del edges[edge_id]
            graph['edges'] = sorted(edges.values(), key=lambda e:(e['source'],e['target'],e['kind']))
            graph['metrics'].update(edges=len(edges), evidence=sum(len(e['evidence']) for e in edges.values()),
                                    planned_additions=len(add_edges), planned_removals=len(remove_edges))
            graph['graph_hash'] = _digest({k:v for k,v in graph.items() if k != 'graph_hash'})
            graph, data = _validate(graph, proposed=True)
            return self._save(db, folder, graph, data, 'proposed', base_id, title.strip())

    def compare(self, folder, before_id, after_id):
        with self._db() as db:
            before, after = self._get(db, folder, before_id), self._get(db, folder, after_id)
            left, right = before['graph'], after['graph']
            nodes = _delta(left['nodes'], right['nodes'], 'symbols')
            edges = _delta(left['edges'], right['edges'], 'evidence')
            outcome = None
            if before['kind'] == 'proposed' and after['kind'] == 'actual':
                base = self._get(db, folder, before['base_id'])['graph']
                planned = {e['id'] for e in left['edges'] if e.get('planned')}
                omitted = _ids(base['edges']).keys() - _ids(left['edges']).keys()
                observed = _ids(right['edges']).keys()
                outcome = {'added_now_observed':sorted(planned & observed),
                           'added_not_observed':sorted(planned - observed),
                           'removed_still_observed':sorted(omitted & observed),
                           'removed_no_longer_observed':sorted(omitted - observed)}
            return {'before_id':before_id, 'after_id':after_id, 'nodes':nodes, 'edges':edges,
                    'counts':{label:{k:len(v) for k,v in change.items()}
                              for label, change in (('nodes',nodes),('edges',edges))},
                    'proposal_check':outcome}
