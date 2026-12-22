"""Architecture v0.4 boundary: canonical graph, archives, rendering and local checks."""
import json
from threading import RLock
from collections import OrderedDict
from . import architecture_graph,diagram_renderer,archify_adapter
from .architecture_versions import ArchitectureVersions


def compact_graph(graph,focus=None,*,node_limit=24,edge_limit=48,unresolved_limit=24):
    """Explicit projection for the gated MCP/Router result; never mislabel a partial graph as complete."""
    nodes=graph['nodes'];edges=graph['edges'];unresolved=graph['unresolved'];by_id={n['id']:n for n in nodes}
    if focus is not None and focus not in by_id:raise ValueError('Модуль не найден в графе.')
    if focus is None:
        kept=[n['id'] for n in nodes[:node_limit]]
        eligible=edges
        missing=unresolved
    else:
        eligible=[e for e in edges if focus in (e['source'],e['target'])]
        neighbors=sorted({x for e in eligible for x in (e['source'],e['target']) if x!=focus})
        kept=[focus,*neighbors[:node_limit-1]];missing=[u for u in unresolved if u['source']==focus]
    selected=set(kept);picked=[e for e in eligible if e['source'] in selected and e['target'] in selected][:edge_limit]
    # Retain exact evidence locations but bound per-edge evidence and symbol output.
    nn=[{**by_id[n],'symbols':by_id[n].get('symbols',[])[:5],'symbol_count':len(by_id[n].get('symbols',[]))} for n in kept]
    ee=[{**e,'evidence':e['evidence'][:2],'evidence_count':len(e['evidence'])} for e in picked]
    rest=missing[:unresolved_limit]
    result={'version':graph['version'],'graph_hash':graph['graph_hash'],'inventory_hash':graph['inventory_hash'],
            'projection':True,'focus':focus,'nodes':nn,'edges':ee,'unresolved':rest,
            'counts':{'nodes':len(nodes),'edges':len(edges),'unresolved':len(unresolved)},
            'note':'Bounded view of canonical static architecture; omitted nodes/edges/evidence do not mean absent dependencies.'}
    while len(json.dumps(result,ensure_ascii=False).encode())>160_000:
        if rest:rest.pop()
        elif ee:ee.pop()
        elif len(nn)>1:nn.pop()
        elif nn and nn[0].get('symbols'):nn[0]['symbols'].pop()
        else:raise ValueError('Architecture projection exceeds disclosure budget.')
    result['counts'].update(shown_nodes=len(nn),shown_edges=len(ee),shown_unresolved=len(rest))
    return result


class ArchitectureService:
    def __init__(self,workspace):
        self.workspace=workspace
        self.versions=ArchitectureVersions(workspace.path)
        self._caches=OrderedDict()
        self._scan_lock=RLock()
        self._scan_stats={}

    def graph(self,folder):
        root=self.workspace.root(folder)
        with self._scan_lock:
            if folder not in self._caches:
                self._caches[folder]=architecture_graph.GraphCache()
                if len(self._caches)>8:
                    old,_=self._caches.popitem(last=False);self._scan_stats.pop(old,None)
            self._caches.move_to_end(folder)
            cache=self._caches[folder];before=cache.stats()
            graph=architecture_graph.build_graph(root,cache=cache);after=cache.stats()
            self._scan_stats[folder]={'hits':after['hits']-before['hits'],'misses':after['misses']-before['misses'],'entries':after['entries']}
            return graph

    def cache_stats(self,folder):
        self.workspace.root(folder)
        with self._scan_lock:return dict(self._scan_stats.get(folder,{'hits':0,'misses':0,'entries':0}))

    def project_view(self,folder,focus=None):
        return compact_graph(self.graph(folder),focus)

    def fresh_view(self,folder,view):
        try:
            if not isinstance(view,dict) or not isinstance(view.get('graph_hash'),str):return False
            graph=self.graph(folder)
            return graph['graph_hash']==view['graph_hash'] and graph['inventory_hash']==view['inventory_hash']
        except (ValueError,OSError,TypeError,KeyError):return False

    def capture(self,folder,kind='current'):
        root=self.workspace.root(folder);graph=self.graph(folder)
        if not architecture_graph.verify_graph(root,graph):raise ValueError('Исходники изменились во время построения. Повторите снимок.')
        return self.versions.capture(folder,graph,kind=kind)

    def list(self,folder):
        self.workspace.root(folder);return self.versions.list(folder)

    def get(self,folder,version_id):
        self.workspace.root(folder);return self.versions.get(folder,version_id)

    def propose(self,folder,base_id,title,add_edges,remove_edges):
        self.workspace.root(folder)
        return self.versions.propose(folder,base_id,title,add_edges,remove_edges)

    def _selected(self,folder,version_id,graph_hash):
        if version_id is None:
            graph=self.graph(folder);kind='live'
        else:
            row=self.get(folder,version_id);graph=row['graph'];kind=row['kind']
        if not isinstance(graph_hash,str) or graph_hash!=graph['graph_hash']:
            raise ValueError('Граф изменился или выбрана другая версия. Обновите карту.')
        return graph,kind

    def diagram(self,folder,version_id,graph_hash,focus=None,page=1,unresolved_page=1):
        graph,kind=self._selected(folder,version_id,graph_hash)
        result=diagram_renderer.render_diagram(graph,focus=focus,page=page,snapshot_kind=kind,unresolved_page=unresolved_page)
        if not result.get('layout',{}).get('ok'):
            raise ValueError('Диаграмма не прошла проверку геометрии.')
        return result|{'graph_hash':graph_hash,'snapshot_kind':kind}

    def diagnosis(self,folder,version_id,graph_hash):
        graph,kind=self._selected(folder,version_id,graph_hash)
        return archify_adapter.diagnose(graph)|{'archify':archify_adapter.status(),'snapshot_kind':kind}

    def archify(self,folder,version_id,graph_hash,focus=None):
        graph,kind=self._selected(folder,version_id,graph_hash)
        return archify_adapter.validate_archify(graph,focus,snapshot_kind=kind)|{'graph_hash':graph_hash,'snapshot_kind':kind}

    def archify_ir(self,folder,version_id,graph_hash,focus=None):
        graph,kind=self._selected(folder,version_id,graph_hash)
        return archify_adapter.build_ir(graph,focus,snapshot_kind=kind)|{'graph_hash':graph_hash,'snapshot_kind':kind}

    def compare(self,folder,before_id,after_id):
        before=self.get(folder,before_id);after=self.get(folder,after_id)
        diff=self.versions.compare(folder,before_id,after_id)
        old={r['id']:r for r in before['graph']['edges']};new={r['id']:r for r in after['graph']['edges']}
        detail={}
        for change in ('added','removed','changed'):
            ids=diff['edges'][change]
            detail[change]=[{'id':i,'source':(new.get(i) or old[i])['source'],'target':(new.get(i) or old[i])['target'],'kind':(new.get(i) or old[i])['kind'],'planned':bool((new.get(i) or old[i]).get('planned')),'old_evidence_count':len(old.get(i,{}).get('evidence',[])),'new_evidence_count':len(new.get(i,{}).get('evidence',[]))} for i in ids[:120]]
        verified=None
        if before['kind']=='proposed' and after['kind'] in ('current','actual') and before.get('base_id') is not None:
            base=self.get(folder,before['base_id']);base_ids={e['id'] for e in base['graph']['edges']};planned_add=set(old)-base_ids;planned_remove=base_ids-set(old)
            verified={'added_confirmed':sorted(i for i in planned_add if i in new and not new[i].get('planned')),'added_missing':sorted(planned_add-set(new)),'removed_confirmed':sorted(planned_remove-set(new)),'removed_still_present':sorted(planned_remove&set(new))}
        return diff|{'edge_details':detail,'before':{k:v for k,v in before.items() if k!='graph'},'after':{k:v for k,v in after.items() if k!='graph'},'proposal_verification':verified}

    def compare_view(self,folder,before_id,after_id):
        row=self.compare(folder,before_id,after_id)
        return {**row,'nodes':{k:v[:80] for k,v in row['nodes'].items()},'edges':{k:v[:80] for k,v in row['edges'].items()},'edge_details':{k:v[:40] for k,v in row['edge_details'].items()},'proposal_verification':({k:v[:80] for k,v in row['proposal_verification'].items()} if row['proposal_verification'] is not None else None),'projection':True}
