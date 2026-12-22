"""Local Archify compatibility and native static graph diagnostics.
Uses a user-installed fixed Archify CLI for optional validation of typed diagram
IR. Never launches against a project directory or sends source/credentials.
"""
from collections import Counter,defaultdict
import hashlib,json,os,re,shutil,stat,subprocess,tempfile
from pathlib import Path


def _links(graph):
    ids={node['id'] for node in graph['nodes']}
    return ids,[e for e in graph['edges'] if e['source'] in ids and e['target'] in ids]


def diagnose(graph):
    """Iterative SCC, degree and unresolved metadata on canonical graph only."""
    nodes,edges=_links(graph);forward={n:set() for n in nodes};back={n:set() for n in nodes}
    for e in edges:forward[e['source']].add(e['target']);back[e['target']].add(e['source'])
    order=[];seen=set()
    for start in sorted(nodes):
        if start in seen:continue
        seen.add(start);stack=[(start,iter(sorted(forward[start])))]
        while stack:
            node,it=stack[-1]
            nxt=next(it,None)
            if nxt is None:order.append(node);stack.pop()
            elif nxt not in seen:seen.add(nxt);stack.append((nxt,iter(sorted(forward[nxt]))))
    seen=set();cycles=[]
    for start in reversed(order):
        if start in seen:continue
        seen.add(start);todo=[start];group=[]
        while todo:
            n=todo.pop();group.append(n)
            for previous in sorted(back[n]):
                if previous not in seen:seen.add(previous);todo.append(previous)
        members=set(group)
        if len(group)>1 or start in forward[start]:
            cycle_edges=[e['id'] for e in edges if e['source'] in members and e['target'] in members]
            cycles.append({'members':sorted(group),'edge_ids':sorted(cycle_edges)})
    hubs=[{'id':node,'incoming':len(back[node]),'outgoing':len(forward[node])} for node in nodes]
    hubs.sort(key=lambda r:(-r['incoming']-r['outgoing'],r['id']))
    unresolved=Counter(u.get('reason','unknown') for u in graph.get('unresolved',[]))
    return {'method':'studio_static_graph','graph_hash':graph['graph_hash'],'cycles':sorted(cycles,key=lambda c:c['members'])[:50],
            'cycle_count':len(cycles),'hubs':hubs[:12],'isolated':sum(not forward[n] and not back[n] for n in nodes),
            'unresolved_by_reason':dict(sorted(unresolved.items())),
            'note':'Static dependencies only; cycles are not proof of runtime failure or coupling risk.'}


def _safe_install():
    # Only conventional, owner-installed skill roots; not a path from the browser.
    candidates=(Path.home()/'.agents/skills/archify',Path.home()/'.codex/skills/archify')
    for root in candidates:
        try:
            for p in (root,root/'bin',root/'bin/archify.mjs',root/'skill-release.json'):
                st=p.lstat()
                if stat.S_ISLNK(st.st_mode) or getattr(st,'st_file_attributes',0)&0x400:raise ValueError
            cli=root/'bin/archify.mjs';receipt=root/'skill-release.json'
            if not cli.is_file() or not receipt.is_file() or receipt.stat().st_size>16384:continue
            meta=json.loads(receipt.read_text(encoding='utf-8'));version=meta.get('version')
            if meta.get('skillId')!='archify' or not isinstance(version,str) or not re.fullmatch(r'\d+\.\d+\.\d+(?:-[a-zA-Z0-9.-]+)?',version):continue
            if os.name=='nt':node=Path(os.environ.get('ProgramFiles',r'C:\Program Files'))/'nodejs/node.exe'
            else:node=Path('/usr/bin/node')
            if not node.is_file():continue
            return node,cli,version
        except (OSError,ValueError,TypeError):continue
    return None


def status():
    installed=_safe_install()
    return {'available':installed is not None,'version':installed[2] if installed else None,
            'capability':'architecture_schema_layout_validate','diagnosis':'studio_static_graph'}


def build_ir(graph,focus=None,*,snapshot_kind="live"):
    nodes,edges=_links(graph)
    if not nodes:raise ValueError('Граф пуст: нет диаграммы для проверки Archify.')
    degrees=Counter(x for e in edges for x in (e['source'],e['target']))
    if focus is None:focus=min(nodes,key=lambda n:(-degrees[n],n))
    if focus not in nodes:raise ValueError('Модуль не найден в графе.')
    inbound=sorted({e['source'] for e in edges if e['target']==focus and e['source']!=focus})[:4]
    outbound=sorted({e['target'] for e in edges if e['source']==focus and e['target']!=focus and e['target'] not in inbound})[:4]
    selected=set(inbound+outbound+[focus]);ids={p:'n'+hashlib.sha256(p.encode()).hexdigest()[:20] for p in selected}
    y=max(180,100*max(len(inbound),len(outbound)))//2+60
    def comp(path,x,yy):
        name=path.rsplit('/',1)[-1];label=name if len(name)<=28 else name[:13]+'...'+name[-12:]
        return {'id':ids[path],'type':'backend','label':label,'sublabel':'static module','pos':[x,yy],'size':[195,66],'icon':'none'}
    components=[comp(focus,385,y)]+[comp(n,35,60+i*110) for i,n in enumerate(inbound)]+[comp(n,735,60+i*110) for i,n in enumerate(outbound)]
    connections=[];used=set()
    for e in sorted(edges,key=lambda r:r['id']):
        a,b=e['source'],e['target']
        if a==b or (a,b) in used or a not in selected or b not in selected or focus not in (a,b):continue
        used.add((a,b));connection={'id':'e'+hashlib.sha256(e['id'].encode()).hexdigest()[:20],'from':ids[a],'to':ids[b],'route':'orthogonal-h'}
        if e.get('planned'):connection.update(variant='dashed',label='planned')
        connections.append(connection)
    ir={'schema_version':1,'diagram_type':'architecture','meta':{'title':'Static local architecture','subtitle':(('PROPOSED, not observed; ' if snapshot_kind=='proposed' else 'Static neighbourhood, not runtime; ')+f'{len(components)}/{len(nodes)} modules, {len(connections)}/{len(edges)} links'),'output':'diagram.html','quality_profile':'standard','locale':'en'},'components':components,'connections':connections}
    return {'ir':ir,'focus':focus,'shown_nodes':len(components),'total_nodes':len(nodes),'shown_connections':len(connections),'total_edges':len(edges)}


def validate_archify(graph,focus=None,*,snapshot_kind="live"):
    """Explicit, local-only validation; no render/update/installation or source scan."""
    scope=build_ir(graph,focus,snapshot_kind=snapshot_kind);installed=_safe_install();info={k:v for k,v in scope.items() if k!='ir'}
    if not installed:return info|{'state':'unavailable','version':None,'diagnostics':[]}
    node,cli,version=installed
    try:
        with tempfile.TemporaryDirectory(prefix='studio-archify-check-') as td:
            path=Path(td)/'spec.json';path.write_text(json.dumps(scope['ir'],ensure_ascii=False),encoding='utf-8')
            # Fixed command, temporary portable IR only, no project path, no open/delivery/update.
            env={k:v for k,v in os.environ.items() if k.upper() in {'PATH','SYSTEMROOT','WINDIR','TEMP','TMP','HOME','USERPROFILE','PROGRAMFILES','LOCALAPPDATA','APPDATA','LANG','LC_ALL'}}
            result=subprocess.run([str(node),str(cli),'validate','architecture',str(path),'--json','--quality','standard'],cwd=td,env=env,capture_output=True,timeout=35,check=False,creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
            if len(result.stdout)>1_000_000:raise ValueError
            receipt=json.loads(result.stdout)
            if not isinstance(receipt,dict):raise ValueError
            raw=receipt.get('diagnostics',[]);diagnostics=[]
            if isinstance(raw,list):
                for d in raw[:30]:
                    code=d.get('code') if isinstance(d,dict) else None
                    if isinstance(code,str) and re.fullmatch(r'[A-Za-z0-9_./-]{1,100}',code):diagnostics.append(code)
            # Unknown receipt is not a pass. Actual installed CLI returns `ok` or `valid` boolean.
            valid=receipt.get('ok') is True or receipt.get('valid') is True or receipt.get('status') in ('valid','passed','ok')
            state='validated' if result.returncode==0 and valid else 'rejected'
            return info|{'state':state,'version':version,'diagnostics':diagnostics,'exit_code':result.returncode}
    except (OSError,ValueError,subprocess.SubprocessError):
        return info|{'state':'unavailable','version':version,'diagnostics':['validator-unavailable']}
