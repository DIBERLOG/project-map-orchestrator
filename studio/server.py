"""Loopback-only HTTP service with explicit routes and a fixed asset list."""
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import sqlite3
import threading
import uuid

from . import __version__, deepseek, qwen, sources, specialists, embedding_context, recommendation_ai
from .recommendation_selection import RecommendationSelections
from .usage_stats import usage_summary, benchmark_summary
from .architecture_service import ArchitectureService
from .audit_queue import AuditQueue
from .router_service import RouterService
from .disclosure import DisclosureGate
from .pmap_adapter import PmapAdapter
from .snapshots import SnapshotStore, capture_fingerprint
from .workspace import StaleGoal
from .memory_store import MemoryStore, StaleMemory
from .session_recovery import SessionRecovery, SessionConflict
from .goal_engine import GoalEngine, StaleGoalRun
from .goal_runner import GoalRunner, playbooks, build_playbook
from .workspace_overview import workspace_overview
from .worktree_store import WorktreeStore
from .worktree_review import WorktreeReview
from .evolution_store import EvolutionStore, digest as evolution_digest
from . import evolution_benchmark

WEB = Path(__file__).parent / 'web'
ASSETS = {'/mark.svg': ('mark.svg', 'image/svg+xml'), '/': ('index.html', 'text/html'), '/app.js': ('app.js', 'text/javascript'),
          '/theme.css': ('theme.css', 'text/css')}


class StudioServer(ThreadingHTTPServer):
    # On Windows SO_REUSEADDR may allow two services to bind the same port.
    allow_reuse_address = False

    def server_close(self):
        super().server_close()
        owner=getattr(self,'workspace_owner',None)
        if owner is None:return
        self.workspace_owner=None
        workers=tuple(getattr(self,'_workers',()))
        def release():
            # Keep the OS lock until any already-running local callback has
            # unwound; a crashed process releases SQLite's lock automatically.
            for worker in workers:
                if worker.is_alive():worker.join()
            lock=getattr(self,"dispatch_lock",None)
            if lock is None:owner.close()
            else:
                with lock:owner.close()
        if any(worker.is_alive() for worker in workers):
            threading.Thread(target=release,daemon=True,name='studio-release-owner').start()
        else:release()

    def serve_forever(self, poll_interval=0.5):
        stop = threading.Event()

        def run():
            while not stop.is_set():
                try:
                    job = self.audit_jobs.run_next(self.audit_callback, self.specialist_callback)
                except (OSError, sqlite3.Error):
                    stop.wait(1)
                    continue
                if job is None:
                    stop.wait(0.35)

        # Only after the socket has been bound successfully. Never let a duplicate
        # launcher reset an already-running server's process-local activation.
        self.goal_runner.recover()
        self.worktrees.recover()
        self.worktree_reviews.recover()

        def run_goals():
            while not stop.is_set():
                try:
                    with self.dispatch_lock:
                        self.goal_runner.tick_active()
                except (OSError, sqlite3.Error, ValueError):
                    # No fallback or automatic retry of a claimed dispatch. The
                    # durable engine reconciles exact request IDs on the next tick.
                    stop.wait(1)
                    continue
                stop.wait(0.35)

        goal_worker = threading.Thread(target=run_goals, daemon=True, name='studio-goal-engine')
        worker = threading.Thread(target=run, daemon=True, name='studio-local-audit')
        self._workers=(worker,goal_worker)
        worker.start()
        goal_worker.start()
        try:
            super().serve_forever(poll_interval)
        finally:
            stop.set()
            worker.join(timeout=1)
            goal_worker.join(timeout=1)


def make_server(workspace, port, key='', pmap_path=None):
    # One running Studio server per database, even on different ports. Lock
    # before constructing recovering ledgers, not merely after socket bind.
    lock_path=workspace.path.resolve().with_name(workspace.path.name+'.server.lock')
    if lock_path.is_symlink() or getattr(lock_path,'is_junction',lambda:False)() or (lock_path.exists() and lock_path.lstat().st_nlink!=1):
        raise ValueError('Небезопасный файл блокировки Studio.')
    owner=None
    try:
        owner=sqlite3.connect(lock_path,timeout=0,isolation_level=None,check_same_thread=False)
        owner.execute('BEGIN EXCLUSIVE')
    except (OSError, sqlite3.Error) as exc:
        if owner is not None:owner.close()
        raise ValueError('Эта база уже открыта другим экземпляром Studio или недоступна.') from exc
    try:
        server=_make_server(workspace,port,key,pmap_path)
        server.workspace_owner=owner
        return server
    except BaseException:
        owner.close()
        raise


def _make_server(workspace, port, key='', pmap_path=None):
    dispatch_lock=threading.RLock()
    jobs = AuditQueue(workspace.path)
    router = RouterService(workspace, jobs, key)
    gate = DisclosureGate()
    snapshots = SnapshotStore(workspace.path)
    architecture = ArchitectureService(workspace)
    recommendation_selections=RecommendationSelections(workspace)
    memory = MemoryStore(workspace)
    sessions = SessionRecovery(workspace)
    engine = GoalEngine(workspace)
    goal_runner = GoalRunner(workspace, router, engine, jobs)
    worktrees = WorktreeStore(workspace)
    worktree_reviews = WorktreeReview(workspace, store=worktrees)
    evolution = EvolutionStore(workspace)
    legacy_path = Path(pmap_path) if pmap_path is not None else WEB.parent.parent / 'data/map.sqlite3'

    def legacy():
        return PmapAdapter(legacy_path)

    def pmap_projects():
        return legacy().projects()

    def pmap_add(project_id):
        row = next((p for p in pmap_projects() if p['id'] == project_id), None)
        if row is None:
            raise ValueError('Проект PMAP не найден.')
        # Only the user-selected legacy project is registered; the original DB is never modified.
        return workspace.add(row['path'])

    def pmap_material(folder, project_id):
        root = workspace.root(folder)
        # Match the selected project before inspecting the folder. Never hash an unrelated
        # directory based on a client-supplied path.
        payload = legacy().snapshot(project_id, root)
        before = capture_fingerprint(root)
        payload2 = legacy().snapshot(project_id, root)
        after = capture_fingerprint(root)
        if before != after or payload != payload2:
            raise ValueError('Проект или карта изменились во время чтения. Повторите снимок.')
        return after, payload2

    def pmap_snapshot(folder, project_id):
        fingerprint, payload = pmap_material(folder, project_id)
        return snapshots.save(folder, project_id, fingerprint, payload)

    def pmap_check(folder, snapshot_id):
        row = snapshots.get(folder, snapshot_id)
        fingerprint, payload = pmap_material(folder, row['project_id'])
        return snapshots.check(folder, snapshot_id, fingerprint, payload)

    def pmap_list(folder, project_id):
        workspace.root(folder)
        return snapshots.list(folder, project_id)

    def pmap_open(folder, snapshot_id):
        workspace.root(folder)
        return snapshots.get(folder, snapshot_id)

    def pmap_mcp_snapshot(folder, project_id):
        row = pmap_snapshot(folder, project_id)
        payload = row['payload']
        # Return a bounded, reviewable summary to the ticket. Full snapshot remains local.
        return {k:v for k,v in row.items() if k != 'payload'} | {
            'project':payload['project'], 'counts':payload['counts'],
            'truncated':payload['truncated'],
            'nodes':[{k:n.get(k) for k in ('id','title','kind','status','version','parent')}
                     for n in payload['nodes'][:30]],
            'note':'Full snapshot remains in Studio. MCP returns a bounded summary.'}

    def inspect(folder):
        return architecture.graph(folder)

    def search(folder, query):
        if not isinstance(query, str) or not 2 <= len(query.strip()) <= 300:
            raise ValueError('Введите запрос длиной от 2 до 300 символов.')
        return sources.excerpts(workspace.root(folder), query)

    def review(folder, query, model):
        return qwen.audit(workspace.root(folder), query, model)

    def specialist(folder, query, model, role):
        if role=='semantic_context':return embedding_context.rerank(workspace.root(folder),query,model)
        if role=='recommendation_ai':return recommendation_ai.run(workspace.root(folder),query,model)
        if role=='evolution':
            if not isinstance(query,str) or not query.isdecimal() or len(query)>18:
                raise ValueError('Недопустимый идентификатор эксперимента.')
            target=evolution.benchmark_input(folder,int(query),model)
            job_id=target['job_id']
            return evolution_benchmark.evaluate(target['role'],model,
                should_stop=lambda: jobs.get(folder,job_id)['state']!='running')
        profile=evolution.active(folder,role)
        variant, revision, effective_digest='baseline',(profile['effective_revision'] if profile.get('variant')=='baseline' else 0),''
        if profile.get('variant')=='compact' and profile.get('model')==model:
            try:
                installed=qwen.local_model_digest(model)
                if installed==profile.get('model_digest') and specialists.profile_policy_digest()==profile.get('policy_digest'):
                    variant,revision,effective_digest='compact',profile['revision'],installed
            except (ValueError,OSError):pass
        root=workspace.root(folder)
        if variant=='compact':
            result=specialists.run_specialist(root,query,model,role,variant=variant)
            if qwen.local_model_digest(model)!=effective_digest or specialists.profile_policy_digest()!=profile['policy_digest']:
                raise ValueError('Версия модели или профиля изменилась в ходе анализа.')
        else:
            result=specialists.run_specialist(root,query,model,role)
        return result | {'profile_variant':variant,'profile_revision':revision,
                         'profile_model_digest':effective_digest}

    def recommendations_history(folder):
        workspace.root(folder)
        rows=[r for r in router.list(folder) if r.get('plan',{}).get('kind') in ('recommendations','recommendation_ai')]
        return {'runs':rows,'selected':recommendation_selections.list(folder)}

    def recommendations_select(folder,run_id,report_hash,card_id):
        workspace.root(folder)
        if type(run_id) is not int or run_id<1 or type(report_hash) is not str or type(card_id) is not str:
            raise ValueError('Недопустимый идентификатор рекомендации.')
        row=router.status(folder,run_id)
        if row.get('plan',{}).get('kind') not in ('recommendations','recommendation_ai') or row.get('state')!='result_ready' or row.get('stale') or not isinstance(row.get('result'),dict):
            raise ValueError('Рекомендации устарели или не готовы. Запустите анализ заново.')
        report=row['result']
        if report.get('report_hash')!=report_hash:raise ValueError('Отчёт изменился. Откройте свежий результат.')
        card=next((c for c in report.get('cards',[]) if c.get('id')==card_id),None)
        if card is None:raise ValueError('Рекомендация не найдена в данном отчёте.')
        return recommendation_selections.select(folder,run_id,report_hash,card)

    def memory_create(folder, kind, scope, agent, title, body, evidence=None):
        # Provenance of a Router note is assigned only by the server, not browser input.
        return memory.create(folder, kind, scope, agent, title, body, evidence)

    def memory_from_run(folder, run_id, note_index, kind, scope, agent, title):
        # Only an explicitly selected, freshly validated specialist observation can be saved.
        if type(run_id) is not int or run_id < 1 or type(note_index) is not int or note_index < 0:
            raise ValueError('Некорректный выбор заметки.')
        row = router.status(folder, run_id)
        role = row.get('plan', {}).get('kind', '')
        if not role.startswith('specialist_') or row.get('state') != 'result_ready' or row.get('stale'):
            raise ValueError('Отчёт специалиста не готов или устарел.')
        result = row.get('result')
        if not isinstance(result, dict) or note_index >= len(result.get('notes', [])):
            raise ValueError('Заметка не найдена в данном отчёте.')
        note = result['notes'][note_index]
        if not router._note_valid(note, result['sources']) or 'anchor' not in note:
            raise ValueError('Нет точного источника заметки.')
        source = next(s for s in result['sources'] if s['id'] == note['source'])
        evidence = [{'path':source['path'], 'line':note['line'], 'end_line':note['end_line'], 'sha256':source['sha256']}]
        return memory.create(folder, kind, scope, agent, title, note['text'], evidence,
                             origin={'run_id':run_id,'role':role.removeprefix('specialist_'),'note_index':note_index})

    def memory_recall(folder, agent, query):
        # Bounded and isolated; all returned prose remains untrusted data.
        return memory.recall(folder, agent, query)

    def engine_step(folder, run, version):
        # Browser control always invokes exactly one explicit manual step.
        return goal_runner.tick(folder, run, manual=True, version=version)

    def engine_metadata(row, *, detail=False):
        # Avoid disclosing raw step query text or an unstable wall-clock counter.
        fields=('id','folder','goal','goal_version','mode','auto','budget','state','version',
                'stop_reason','created','updated','started','deadline')
        value={k:row[k] for k in fields}
        value['usage']={k:v for k,v in row['usage'].items() if k!='elapsed_seconds'}
        if detail:
            value['steps']=[{k:s[k] for k in ('key','kind','model','depends','state','route_id',
                            'reserved_tokens','charged_tokens','measured_tokens')} for s in row['steps']]
            value['checkpoints']=row['checkpoints']
        return value

    def engine_mcp_runs(folder):
        return [engine_metadata(r) for r in engine.list(folder,limit=30)]

    def engine_mcp_run(folder,run):
        return engine_metadata(engine.get(folder,run),detail=True)

    def overview(folder):
        return workspace_overview(workspace,folder)

    def worktree_metadata(folder):
        return [{k:r[k] for k in ('id','folder','state','base_head','scope','created','updated')}
                for r in worktrees.list(folder,limit=30)]

    def worktree_review_metadata(folder,worktree):
        return [{k:r[k] for k in ('id','folder','worktree','version','digest','diff_hash','base_head',
                                 'files','state','checks','created','updated') if k in r}
                for r in worktree_reviews.list(folder,worktree)[:30]]

    def worktree_apply(folder,worktree,review_id,digest,confirmed=False):
        # Avoid invalidating an in-flight local report or an already reviewed
        # disclosure while changing project files. All mutation still passes
        # through the independent exact-diff review and approval checks.
        root = workspace.root(folder).resolve()
        service = WEB.parent.parent.resolve()
        if root == service or root.is_relative_to(service) or service.is_relative_to(root):
            raise ValueError('Из работающего Studio нельзя менять собственный checkout. Используйте отдельную чистую копию.')
        if gate.list():
            raise ValueError('Сначала завершите ожидающие разрешения MCP.')
        from contextlib import closing
        with closing(sqlite3.connect(workspace.path.resolve().as_uri()+'?mode=ro',uri=True)) as cx:
            # A separately registered nested project can read the same files.
            related=[]
            for ident,path in cx.execute('SELECT id,root FROM folders'):
                registered=Path(path).resolve()
                if registered.is_relative_to(root) or root.is_relative_to(registered):related.append(ident)
            if any(cx.execute("SELECT 1 FROM studio_audit_jobs WHERE folder=? AND (state IN ('queued','running') OR owner IS NOT NULL) LIMIT 1",(ident,)).fetchone() or cx.execute("SELECT 1 FROM studio_router_runs WHERE folder=? AND state IN ('planned','queued','running') LIMIT 1",(ident,)).fetchone() or cx.execute("SELECT 1 FROM studio_goal_plans WHERE folder=? AND state='active' LIMIT 1",(ident,)).fetchone() for ident in related):
                raise ValueError('Сначала остановите активные задачи этого проекта и вложенных папок.')
        return worktree_reviews.apply(folder,worktree,review_id,digest,confirmed=confirmed)

    def evolution_feedback(folder,run,role,rating):
        if type(run) is not int or run<1 or role not in specialists.ROLES:
            raise ValueError('Выберите локальный отчёт специалиста.')
        row=router.status(folder,run)
        if (row.get('plan',{}).get('kind')!='specialist_'+role or row.get('state')!='result_ready'
                or row.get('stale') or not isinstance(row.get('result'),dict)):
            raise ValueError('Отчёт не готов или его источники устарели.')
        return evolution.feedback(folder,run,role,rating,evolution_digest(row['result']))

    def evolution_queue(folder,candidate,version,model):
        # Only an installed local tag, verified again by the independent evaluator.
        qwen.local_model_digest(model)
        return evolution.queue(folder,candidate,version,model)

    def evolution_activate(folder,candidate,version,revision,confirmed=False):
        row=evolution.get_candidate(folder,candidate)
        if (confirmed is not True or not row.get('model_digest') or
                qwen.local_model_digest(row['model'])!=row['model_digest'] or
                specialists.profile_policy_digest()!=row.get('policy_digest')):
            raise ValueError('Версия модели или профиля не совпадает с проверенным экспериментом.')
        return evolution.activate(folder,candidate,version,revision,confirmed)

    def evolution_cancel(folder,candidate):
        row=evolution.get_candidate(folder,candidate)
        if type(row.get('job_id')) is not int:
            raise ValueError('Эксперимент не поставлен в очередь.')
        job=jobs.get(folder,row['job_id'])
        if job['role']!='evolution' or job['query']!=str(candidate):
            raise ValueError('Связанное задание не подтверждено.')
        jobs.cancel(folder,row['job_id'])
        return evolution.refresh(folder,candidate)

    def evolution_metadata(folder):
        data=evolution.overview(folder)
        return {k:(v[:20] if isinstance(v,list) else v) for k,v in data.items()}

    def usage(folder):
        workspace.root(folder)
        return usage_summary(workspace.path,folder) | {'benchmark':benchmark_summary()}

    def audit_list(folder):
        # Specialists are visible and controlled through Router, not the legacy audit cards.
        return [job for job in jobs.list(folder) if job['role']=='audit']

    def audit_get(folder, job_id):
        job=jobs.get(folder,job_id)
        if job['role']!='audit':
            raise ValueError('Open the specialized result through Router.')
        return job

    def enqueue(folder, query, model, request_id):
        return router.enqueue_compat(folder, query, model, request_id)

    def mcp_audit(folder, query, model):
        # Compatibility tool now submits to the same durable queue. Poll router status
        # through a separate disclosure ticket for the eventual result.
        return router.local_submit(folder, 'audit', query, model, uuid.uuid4().hex)

    def direct_audit(folder, query, model):
        raise ValueError('Используйте очередь локального аудита через Router.')

    def second_opinion(text, confirmed):
        raise ValueError('Платный запрос допускается только через согласованный маршрут Router.')

    protected = {
        'studio_folders': (workspace.folders, set()),
        'studio_goals': (workspace.goals, {'folder'}),
        'studio_history': (workspace.history, {'folder', 'goal'}),
        'studio_search': (search, {'folder', 'query'}),
        'studio_architecture': (architecture.project_view, {'folder'}),
        'studio_architecture_focus': (architecture.project_view, {'folder','focus'}),
        'studio_architecture_versions': (architecture.list, {'folder'}),
        'studio_architecture_compare': (architecture.compare_view, {'folder','before_id','after_id'}),
        'studio_audit': (mcp_audit, {'folder', 'query', 'model'}),
        'studio_route': (router.plan, {'kind', 'mode', 'preference', 'model', 'external_calls'}),
        'studio_route_submit': (router.local_submit, {'folder', 'kind', 'query', 'model', 'request_id'}),
        'studio_route_status': (router.status, {'folder', 'run_id'}),
        'studio_recommendations_history': (recommendations_history, {'folder'}),
        'studio_memory_recall': (memory_recall, {'folder','agent','query'}),
        'studio_sessions': (sessions.list, {'folder'}),
        'studio_session': (sessions.get, {'folder','session_id'}),
        'studio_goal_runs': (engine_mcp_runs, {'folder'}),
        'studio_goal_run': (engine_mcp_run, {'folder','run'}),
        'studio_worktrees': (worktree_metadata, {'folder'}),
        'studio_worktree_reviews': (worktree_review_metadata, {'folder','worktree'}),
        'studio_evolution': (evolution_metadata, {'folder'}),
        'studio_evolution_candidate': (evolution.get_candidate, {'folder','candidate'}),
        'studio_pmap_projects': (pmap_projects, set()),
        'studio_pmap_snapshot': (pmap_mcp_snapshot, {'folder', 'project_id'}),
        'studio_pmap_check': (pmap_check, {'folder', 'snapshot_id'}),
    }

    def mcp_request(name, arguments):
        # The bridge is never allowed to choose arbitrary HTTP routes, run paid inference,
        # approve its own request or receive source data before an explicit release.
        if not isinstance(name, str) or name not in protected or not isinstance(arguments, dict):
            raise ValueError('Недопустимый MCP-запрос.')
        method, fields = protected[name]
        if arguments.keys() != fields:
            raise ValueError('Недопустимые поля MCP-запроса.')
        for field in fields & {'folder', 'goal', 'snapshot_id', 'run_id','before_id','after_id','session_id','run','worktree','candidate'}:
            if type(arguments[field]) is not int or not 1 <= arguments[field] <= 2**63 - 1:
                raise ValueError('Недопустимый идентификатор.')
        if 'folder' in fields:
            workspace.root(arguments['folder'])
        # Errors of protected operations are deliberately generic at the HTTP boundary.
        # MCP and web audit use the same local-only queue; MCP cannot authorize paid routes.
        result = method(**arguments)
        if name in ('studio_architecture','studio_architecture_focus'):
            return gate.request(name,result,validator=lambda:architecture.fresh_view(arguments['folder'],result))
        if name in ('studio_route_status', 'studio_route_submit') and result.get('result') is not None:
            # Bind freshness to the exact snapshot that will be released, not a later rerun.
            return gate.request(name, result, validator=lambda: not router.fresh_result(arguments['folder'], result).get('stale', False))
        if name in ('studio_memory_recall','studio_sessions','studio_session','studio_goal_runs','studio_goal_run','studio_worktrees','studio_worktree_reviews','studio_evolution','studio_evolution_candidate'):
            # Recompute to invalidate changed memory/source/session state, not just expired tickets.
            return gate.request(name, result, validator=lambda: method(**arguments) == result)
        return gate.request(name, result)

    actions = {'/api/folder': workspace.add, '/api/goals': workspace.goals,
               '/api/save': workspace.save, '/api/history': workspace.history,
               '/api/architecture': inspect, '/api/architecture/capture': architecture.capture,
               '/api/architecture/versions': architecture.list, '/api/architecture/version': architecture.get,
               '/api/architecture/propose': architecture.propose, '/api/architecture/compare': architecture.compare,
               '/api/architecture/diagram': architecture.diagram, '/api/architecture/cache': architecture.cache_stats, '/api/architecture/diagnosis': architecture.diagnosis,
               '/api/architecture/archify': architecture.archify, '/api/architecture/archify-ir': architecture.archify_ir, '/api/search': search, '/api/audit': direct_audit,
               '/api/review': second_opinion,
               '/api/audit/enqueue': enqueue, '/api/audit/jobs': audit_list,
               '/api/audit/job': audit_get, '/api/audit/cancel': jobs.cancel,
               '/api/audit/resume': jobs.resume,
               '/api/mcp/request': mcp_request, '/api/mcp/collect': gate.collect,
               '/api/disclosures': gate.list, '/api/disclosure/preview': gate.preview,
               '/api/disclosure/decide': gate.decide,
               '/api/pmap/projects': pmap_projects, '/api/pmap/add': pmap_add,
               '/api/pmap/snapshot': pmap_snapshot, '/api/pmap/check': pmap_check,
               '/api/pmap/snapshots': pmap_list, '/api/pmap/open': pmap_open,
               '/api/router/plan': router.plan, '/api/router/preview': router.preview,
               '/api/router/submit': router.submit, '/api/router/status': router.status,
               '/api/router/runs': router.list, '/api/usage': usage,
               '/api/recommendations/history': recommendations_history, '/api/recommendations/select': recommendations_select,
               '/api/memory/list': memory.list, '/api/memory/create': memory_create,
               '/api/memory/update': memory.update, '/api/memory/history': memory.history,
               '/api/memory/recall': memory.recall, '/api/memory/from-run': memory_from_run,
               '/api/sessions/start': sessions.start, '/api/sessions/checkpoint': sessions.checkpoint,
               '/api/sessions/restore': sessions.restore, '/api/sessions/get': sessions.get,
               '/api/sessions/list': sessions.list, '/api/sessions/timeline': sessions.timeline, '/api/sessions/preview': sessions.preview,
               '/api/engine/create': engine.create, '/api/engine/control': goal_runner.control,
               '/api/engine/get': engine.get, '/api/engine/list': engine.list,
               '/api/engine/step': engine_step, '/api/engine/playbooks': playbooks,
               '/api/engine/playbook': build_playbook,
               '/api/workspace/overview': overview,
               '/api/worktrees/create': worktrees.create, '/api/worktrees/list': worktrees.list,
               '/api/worktrees/get': worktrees.get,
               '/api/worktree-review/review': worktree_reviews.review,
               '/api/worktree-review/verify': worktree_reviews.verify,
               '/api/worktree-review/approve': worktree_reviews.approve,
               '/api/worktree-review/apply': worktree_apply,
               '/api/worktree-review/get': worktree_reviews.get,
               '/api/worktree-review/list': worktree_reviews.list,
               '/api/evolution/overview': evolution.overview, '/api/evolution/feedback': evolution_feedback,
               '/api/evolution/candidate': evolution.candidate, '/api/evolution/evaluate': evolution_queue,
               '/api/evolution/refresh': evolution.refresh, '/api/evolution/get': evolution.get_candidate,
               '/api/evolution/activate': evolution_activate, '/api/evolution/rollback': evolution.rollback,
               '/api/evolution/suggest': evolution.suggest, '/api/evolution/decide': evolution.decide,
               '/api/evolution/cancel': evolution_cancel,
               '/api/providers/deepseek-key': router.set_key,
               '/api/providers/deepseek-clear': router.clear_key}

    # Fail closed for old MCP clients which still directly call a browser API route.
    local_ui = set(actions) - {'/api/mcp/request', '/api/mcp/collect'}
    # Serialize new dispatch/approval requests with source promotion. Existing
    # active/queued work is independently blocked by worktree_apply. This is
    # not an OS-level transaction with unrelated editors.
    exclusive_dispatch={'/api/router/submit','/api/audit/enqueue','/api/audit/resume',
                        '/api/engine/control','/api/engine/step','/api/evolution/evaluate',
                        '/api/mcp/request','/api/worktree-review/apply','/api/worktrees/create',
                        '/api/worktree-review/review','/api/worktree-review/verify','/api/worktree-review/approve',
                        '/api/evolution/activate','/api/evolution/rollback'}

    class Handler(BaseHTTPRequestHandler):
        def trusted(self):
            hosts = [f'{addr}:{self.server.server_port}' for addr in ('127.0.0.1', 'localhost')]
            return self.headers.get('Host') in hosts and self.headers.get('Origin', '') in (
                '', *(f'http://{host}' for host in hosts))

        def browser_action(self):
            # Browser-origin guard, not authentication against other same-user processes.
            expected = f'http://{self.headers.get("Host")}'
            origin = self.headers.get('Origin', '')
            return self.headers.get('Sec-Fetch-Site') == 'same-origin' and (
                origin in ('', expected) if self.command == 'GET' else origin == expected)

        def respond(self, obj, status=200, mime='application/json'):
            data = obj if isinstance(obj, bytes) else json.dumps(obj, ensure_ascii=False).encode()
            self.send_response(status)
            self.send_header('Content-Type', mime + '; charset=utf-8')
            self.send_header('Content-Length', str(len(data)))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('Content-Security-Policy', "default-src 'self'; img-src 'self' blob: data:; frame-ancestors 'none'; base-uri 'none'; form-action 'self'; object-src 'none'")
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if not self.trusted():
                return self.respond({'error': 'Недопустимый источник.'}, 403)
            if self.path in ASSETS:
                file, mime = ASSETS[self.path]
                return self.respond((WEB / file).read_bytes(), mime=mime)
            if self.path == '/api/health':
                return self.respond({'app': 'intelligence-studio', 'root': str(WEB.parent.resolve())})
            if self.path == '/api/version':
                default_db = Path.home()/'.intelligence-studio'/'workspace.sqlite3'
                return self.respond({'app':'intelligence-studio','version':__version__,
                                     'workspace':'default' if workspace.path.resolve()==default_db.resolve() else 'isolated'})
            if self.path == '/api/folders':
                if not self.browser_action():
                    return self.respond({'error': 'Откройте список проектов в локальном интерфейсе.'}, 403)
                return self.respond(workspace.folders())
            if self.path == '/api/providers':
                try:
                    models, error = qwen.models(), ''
                except ValueError as exc:
                    models, error = [], str(exc)
                return self.respond({'models': models, 'error': error, 'deepseek': router.has_key(),
                                     'remote_model': deepseek.MODEL})
            self.respond({'error': 'Нет такого адреса.'}, 404)

        def do_POST(self):
            if not self.trusted() or self.headers.get('X-Studio') != '1':
                return self.respond({'error': 'Недопустимый источник.'}, 403)
            if self.path in local_ui and not self.browser_action():
                return self.respond({'error': 'Откройте подтверждение в локальном интерфейсе Studio.'}, 403)
            if self.path not in actions:
                return self.respond({'error': 'Нет такого адреса.'}, 404)
            try:
                length = int(self.headers.get('Content-Length', 0))
                if not 0 < length <= 64000:
                    raise ValueError('Недопустимый размер запроса.')
                payload = json.loads(self.rfile.read(length))
                if not isinstance(payload, dict):
                    raise ValueError('Нужны поля запроса.')
                if self.path in exclusive_dispatch:
                    with dispatch_lock:
                        result = actions[self.path](**payload)
                else:
                    result = actions[self.path](**payload)
            except (StaleGoal, SessionConflict, StaleMemory, StaleGoalRun) as exc:
                return self.respond({'error': str(exc)}, 409)
            except ValueError as exc:
                message = 'Запрос не выполнен или больше недоступен.' if self.path.startswith('/api/mcp/') else str(exc)
                return self.respond({'error': message}, 400)
            except (TypeError, OverflowError, sqlite3.ProgrammingError):
                return self.respond({'error': 'Проверьте поля запроса.'}, 400)
            except (OSError, sqlite3.Error):
                return self.respond({'error': 'Проверьте доступ к проекту и локальной базе.'}, 500)
            self.respond(result)

        def log_message(self, *args):
            pass

    server = StudioServer(('127.0.0.1', port), Handler)
    server.dispatch_lock = dispatch_lock
    server.audit_jobs = jobs
    server.goal_runner = goal_runner
    server.worktrees = worktrees
    server.worktree_reviews = worktree_reviews
    server.audit_callback = review
    server.specialist_callback = specialist
    return server
