"""Studio's provider-neutral, deterministic execution boundary.

The browser previews the exact route before any action. Local jobs reuse the
existing durable audit queue; paid DeepSeek calls are one-shot and only from a
browser-approved route. Codex is a manual handoff, never an implicit model call.
"""
import hashlib
import json
import shutil
import threading
import uuid

from . import deepseek, qwen, sources
from .router import choose_route, SPECIALIST_KINDS
from . import context_mode, embedding_context, architecture_graph, recommendations, recommendation_ai
from .architecture_service import compact_graph
from .router_runs import RouterRuns

LOCAL_KINDS = frozenset({'search','architecture','audit','review','context','context_semantic','recommendations','recommendation_ai', *SPECIALIST_KINDS})


def _digest(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True, ensure_ascii=False,
                                     separators=(',', ':')).encode('utf-8')).hexdigest()


def _usage(report):
    if not isinstance(report, dict):
        return None
    values = {}
    for key in ('input_tokens', 'output_tokens', 'total_tokens'):
        val = report.get(key)
        if type(val) is int and val >= 0:
            values[key] = val
    val = report.get('tokens')
    if 'total_tokens' not in values and type(val) is int and val >= 0:
        values['total_tokens'] = val
    return values or None


class RouterService:
    def __init__(self, workspace, jobs, key=''):
        self.workspace = workspace
        self.jobs = jobs
        self.runs = RouterRuns(workspace.path)
        self._key = key
        self._key_epoch = uuid.uuid4().hex
        self._credentials = threading.RLock()

    def has_key(self):
        with self._credentials:
            return bool(self._key)

    def set_key(self, key):
        # The local password form sends this value once. Never persist or render it.
        if (not isinstance(key, str) or not 12 <= len(key) <= 256
                or not key.isascii() or any(not c.isprintable() or c.isspace() for c in key)):
            raise ValueError('Укажите непустой API-ключ без пробелов.')
        with self._credentials:
            self._key = key
            self._key_epoch = uuid.uuid4().hex
        return {'configured':True}

    def clear_key(self):
        with self._credentials:
            self._key = ''
            self._key_epoch = uuid.uuid4().hex
        return {'configured':False}

    def plan(self, kind, mode, preference, model, external_calls):
        with self._credentials:
            return self._plan(kind,mode,preference,model,external_calls,bool(self._key))

    def _plan(self, kind, mode, preference, model, external_calls, deepseek_ready):
        try:
            models = qwen.models()
        except ValueError:
            models = []
        codex_ready = bool(shutil.which('codex') or shutil.which('codex.cmd') or shutil.which('codex.ps1'))
        return choose_route(kind, mode, preference, model, models, deepseek_ready,
                            codex_ready, external_calls, embedding_ready=embedding_context.available() if kind=='context_semantic' else False)

    def preview(self, folder, kind, mode, preference, model, query, external_calls):
        if type(folder) is not int or folder < 1:
            raise ValueError('Некорректный проект.')
        self.workspace.root(folder)
        with self._credentials:
            plan = self._plan(kind,mode,preference,model,external_calls,bool(self._key))
            epoch = self._key_epoch if plan['provider']=='deepseek' else ''
        if not isinstance(query, str) or len(query) > 4000:
            raise ValueError('Текст должен содержать не более 4000 символов.')
        if plan['action'] in ('search','audit','context','context_semantic','recommendation_ai', *SPECIALIST_KINDS) and not 2 <= len(query.strip()) <= 300:
            raise ValueError('Введите локальный запрос длиной от 2 до 300 символов.')
        if kind=='recommendations' and len(query.strip())>300:
            raise ValueError('Подсказка ограничена 300 символами.')
        if kind in ('context','context_semantic','recommendations','recommendation_ai', *SPECIALIST_KINDS) and context_mode.sensitive_text(query):
            raise ValueError('Запрос похож на секрет или ключ. Не сохраняем его и не отправляем модели.')
        if plan['action'] in ('review','handoff') and not query.strip():
            raise ValueError('Введите точный текст задания.')
        # Exact route, project, input, and budget are bound. No raw text in the ledger.
        approval_hash = _digest({'folder':folder, 'plan':plan, 'query':query, 'credential_epoch':epoch})
        return {'plan':plan, 'approval_hash':approval_hash}

    def status(self, folder, run_id):
        return self._status(folder,run_id,check_fresh=True)

    def _status(self, folder, run_id, *, check_fresh):
        row = self.runs.get(folder, run_id)
        if row.get('job_id') is not None:
            job = self.jobs.get(folder, row['job_id'])
            usage = _usage(job.get('result'))
            row = self.runs.sync_audit(folder, run_id, job['state'], usage=usage, error=job.get('error'))
            if row['state'] != job['state']:
                job = self.jobs.get(folder,row['job_id'])
                row = self.runs.sync_audit(folder,run_id,job['state'],usage=_usage(job.get('result')),error=job.get('error'))
            # A concurrent transition can be seen on the next poll; never present a mismatched report.
            result = job.get('result') if row['state'] == job['state'] == 'result_ready' else None
            row = row | {'job':{k:v for k,v in job.items() if k != 'result'}, 'result':result}
        return self.fresh_result(folder, row) if check_fresh else row

    def fresh_result(self, folder, row):
        result = row.get('result')
        if result is not None and row['plan']['kind'] in ('recommendations','recommendation_ai'):
            try:
                engine=recommendations if row['plan']['kind']=='recommendations' else recommendation_ai
                if engine.verify_report(self.workspace.root(folder),result) is True:return row
            except (ValueError,OSError,TypeError,KeyError):pass
            return row|{'result':None,'stale':True,'error':'Доказательства рекомендаций устарели, изменились или не прошли проверку. Запустите анализ заново.'}
        if result is not None and row['plan']['kind']=='architecture':
            try:
                graph=architecture_graph.build_graph(self.workspace.root(folder))
                if graph['graph_hash']==result.get('graph_hash') and graph['inventory_hash']==result.get('inventory_hash'):return row
            except (ValueError,OSError,TypeError,KeyError):pass
            return row|{'result':None,'stale':True,'error':'Граф архитектуры изменился. Постройте новую карту.'}
        if result is not None and row['plan']['kind'] in ('context','context_semantic', *SPECIALIST_KINDS):
            is_context = row['plan']['kind'] == 'context'
            if row['plan']['kind']=='context_semantic':
                if embedding_context.verify_rerank(self.workspace.root(folder),result):return row
                return row | {'result':None, 'stale':True, 'error':'Источники семантического поиска изменились. Создайте новый запрос.'}
            pack = result if is_context else result.get('context')
            try:
                valid = isinstance(pack, dict) and context_mode.verify_context(self.workspace.root(folder), pack) is True
                if valid and not is_context:
                    citations=context_mode.citation_manifest(pack)['sources']
                    valid=(result.get('sources')==citations and result.get('role')==row['plan']['kind'].removeprefix('specialist_')
                           and isinstance(result.get('notes'),list) and len(result['notes'])<=3
                           and all(self._note_valid(n,citations) for n in result['notes']))
            except (ValueError, OSError, TypeError, KeyError):
                valid = False
            if not valid:
                return row | {'result':None, 'stale':True, 'error':'Источники изменились или больше недоступны. Создайте новый запрос.'}
        return row

    @staticmethod
    def _note_valid(note,citations):
        if not isinstance(note,dict) or set(note) not in ({'source','text'},{'source','text','anchor','line','end_line'}):return False
        source=next((r for r in citations if type(note['source']) is int and r['id']==note['source']),None)
        if source is None or not isinstance(note['text'],str) or not 1<=len(note['text'])<=300 or context_mode.sensitive_text(note['text']):return False
        if 'anchor' not in note:return True
        a,b=note['line'],note['end_line']
        if type(a) is not int or type(b) is not int or not source['line']<=a<=b<=source['end_line'] or b-a>1:return False
        expected=f"S{note['source']}L{a}"+(f"-{b}" if b!=a else '')
        return note['anchor']==expected

    def list(self, folder):
        self.workspace.root(folder)
        rows = self.runs.list(folder)
        # Reconcile durable queue state without duplicating raw result or query.
        answer = []
        for row in rows:
            if row.get('job_id') is not None:
                item = self._status(folder,row['id'],check_fresh=False)
                row = {k:v for k,v in item.items() if k not in ('result','job')}
            answer.append(row)
        return answer

    def submit(self, folder, kind, mode, preference, model, query, external_calls,
               request_id, approval_hash, confirmed=False):
        preview = self.preview(folder,kind,mode,preference,model,query,external_calls)
        plan = preview['plan']
        if not isinstance(approval_hash,str) or approval_hash != preview['approval_hash']:
            raise ValueError('Маршрут или точный текст изменился. Просмотрите маршрут заново.')
        if plan['state'] not in ('ready','needs_approval'):
            raise ValueError(plan['reason'])
        if type(confirmed) is not bool or (plan['requires_approval'] and confirmed is not True):
            raise ValueError('Для этого маршрута нужно явное подтверждение.')
        row = self.runs.create(folder,request_id,plan,approval_hash)
        run_id = row['id']
        if not self.runs.begin(folder,run_id):
            outcome = self.status(folder,run_id)
            if plan['action']=='handoff' and outcome['state']=='handoff_ready':
                return outcome | {'handoff_text':query}
            return outcome
        try:
            action = plan['action']
            root = self.workspace.root(folder)
            if plan['provider']=='qwen' and action in ('audit', *SPECIALIST_KINDS):
                role = action.removeprefix('specialist_')
                job = self.jobs.enqueue(folder,query,plan['model'],f'route-{run_id}',role=role)
                self.runs.link_audit(folder,run_id,job['id'])
            elif plan['provider']=='qwen' and action=='recommendation_ai':
                job=self.jobs.enqueue(folder,query,plan['model'],f'route-{run_id}',role='recommendation_ai')
                self.runs.link_audit(folder,run_id,job['id'])
            elif plan['provider']=='deterministic' and action=='recommendations':
                report=recommendations.scan(root,query)
                if not recommendations.verify_report(root,report):raise ValueError('Evidence changed.')
                self.runs.finish(folder,run_id,'result_ready',result=report,usage={'input_tokens':0,'output_tokens':0,'total_tokens':0,'external_calls':0})
            elif plan['provider']=='embedding' and action=='context_semantic':
                job=self.jobs.enqueue(folder,query,plan['model'],f'route-{run_id}',role='semantic_context')
                self.runs.link_audit(folder,run_id,job['id'])
            elif plan['provider']=='deterministic' and action=='context':
                pack=context_mode.build_context(root,query)
                if not context_mode.verify_context(root,pack):
                    raise ValueError('Source evidence changed.')
                self.runs.finish(folder,run_id,'result_ready',result=pack)
            elif plan['provider']=='deterministic' and action=='search':
                result={'sources':sources.excerpts(root,query)}
                self.runs.finish(folder,run_id,'result_ready',result=result)
            elif plan['provider']=='deterministic' and action=='architecture':
                self.runs.finish(folder,run_id,'result_ready',result=compact_graph(architecture_graph.build_graph(root)))
            elif plan['provider']=='deepseek' and action=='review':
                # Reviewer only receives the exact approved text. No automatic retry.
                if mode!='hybrid' or preference!='deepseek' or external_calls!=1 or not confirmed:
                    raise ValueError('Paid route not approved.')
                # Revalidate under the credential lock so rotation cannot send an
                # approved request using a different account. The key stays in RAM.
                with self._credentials:
                    again=self.preview(folder,kind,mode,preference,model,query,external_calls)
                    if again['approval_hash'] != approval_hash:
                        raise ValueError('Credential or route changed.')
                    report=deepseek.review(self._key,query,confirmed=True)
                usage=(_usage(report) or {}) | {'external_calls':1}
                self.runs.finish(folder,run_id,'result_ready',result=report,usage=usage)
            elif plan['provider']=='codex' and action=='handoff':
                # It is a handoff, not a model response or an autonomous executor.
                self.runs.finish(folder,run_id,'handoff_ready',result={'message':'Задание подготовлено, Codex не запускался.'})
                return self.status(folder,run_id) | {'handoff_text':query}
            else:
                raise ValueError('Unsupported route.')
        except Exception:
            # Unknown paid-call outcome must never automatically retry.
            paid=plan['provider']=='deepseek'
            self.runs.finish(folder,run_id,'interrupted' if paid else 'failed',
                             error='Результат платного запроса не подтверждён; автоповтор запрещён.' if paid else 'Локальная операция не выполнена.',
                             usage={'external_calls':None} if paid else None)
        return self.status(folder,run_id)

    def local_submit(self, folder, kind, query, model, request_id):
        if kind not in LOCAL_KINDS:
            raise ValueError('MCP может запускать только локальный анализ.')
        preview=self.preview(folder,kind,'local','auto',model,query,0)
        if preview['plan']['provider'] not in ('deterministic','qwen','embedding'):
            raise ValueError('Локальный маршрут недоступен. Облачный резерв выключен.')
        return self.submit(folder,kind,'local','auto',model,query,0,request_id,preview['approval_hash'])

    def enqueue_compat(self, folder, query, model, request_id):
        # Existing Audit page remains the same UI entry point, but is routed and journaled.
        if not isinstance(request_id,str) or not 1<=len(request_id)<=128:
            raise ValueError('Некорректный ключ запроса.')
        preview=self.preview(folder,'audit','local','qwen',model,query,0)
        outcome=self.submit(folder,'audit','local','qwen',model,query,0,
                            'audit-'+hashlib.sha256(request_id.encode('utf-8')).hexdigest(),preview['approval_hash'])
        if outcome.get('job_id') is None:
            raise ValueError('Локальная очередь не приняла задачу.')
        return self.jobs.get(folder,outcome['job_id'])
