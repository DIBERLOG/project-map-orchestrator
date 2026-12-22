"""Bounded local workspace overview. No prompt, provider result, key or shell exposed."""
from collections import Counter
from contextlib import closing
import csv
from datetime import datetime, timezone
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import threading
import time

from .usage_stats import usage_summary, _model, ROLES

_GPU_LOCK = threading.Lock()
_GPU_LAST = (0.0, None)
_STATES = {'queued','running','result_ready','failed','interrupted','cancelled'}
_GOAL_STATES = {'active','paused','done'}
_SCENARIOS = {'ready','active','paused','completed','halted','cancelled'}
_MODES = {'manual','assisted','goal','persistent','audit','economy','local_only'}


def _timestamp():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def _gpu_executable():
    # Never resolve a binary from the project directory or a user-controlled PATH.
    candidates = [Path('C:/Windows/System32/nvidia-smi.exe'),
                  Path('C:/Program Files/NVIDIA Corporation/NVSMI/nvidia-smi.exe')] if os.name=='nt' else [Path('/usr/bin/nvidia-smi'),Path('/usr/lib/wsl/lib/nvidia-smi')]
    return next((p for p in candidates if p.is_file()),None)


def _read_gpu():
    fallback={'available':False,'gpus':[],'observed_at':_timestamp(),'source':'nvidia-smi'}
    try:
        exe=_gpu_executable()
        if exe is None:return fallback
        p=subprocess.run([str(exe),'--query-gpu=name,memory.total,memory.used,utilization.gpu','--format=csv,noheader,nounits'],
                         stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,
                         timeout=3,check=True,creationflags=subprocess.CREATE_NO_WINDOW if os.name=='nt' else 0,
                         cwd=str(exe.parent))
        if len(p.stdout)>8192:return fallback
        rows=[]
        for row in csv.reader(p.stdout.decode('utf-8',errors='strict').splitlines()):
            if len(row)!=4 or len(rows)>=16:return fallback
            name,total,used,percent=(x.strip() for x in row)
            if not name or len(name)>100 or not name.isprintable():return fallback
            nums=[int(x) if re.fullmatch(r'\d{1,8}',x) else None for x in (total,used,percent)]
            if nums[0] is not None and nums[1] is not None and nums[1]>nums[0]:return fallback
            if nums[2] is not None and nums[2]>100:return fallback
            rows.append(dict(name=name,memory_total_mib=nums[0],memory_used_mib=nums[1],utilization_percent=nums[2]))
        return fallback|{'available':bool(rows),'gpus':rows}
    except (OSError,ValueError,UnicodeError,subprocess.SubprocessError):return fallback


def gpu_metrics():
    global _GPU_LAST
    with _GPU_LOCK:
        now=time.monotonic()
        if _GPU_LAST[1] is None or now-_GPU_LAST[0]>5:
            _GPU_LAST=(now,_read_gpu())
        return _GPU_LAST[1]


def _safe_time(v):
    if type(v) is str and len(v)<=40:
        try: return datetime.fromisoformat(v).isoformat()
        except ValueError:pass
    return None


def _epoch(v):
    try:return datetime.fromtimestamp(v,timezone.utc).isoformat(timespec='milliseconds')
    except (TypeError,ValueError,OverflowError,OSError):return None


def _state(v,allowed):return v if v in allowed else 'unknown'


def workspace_overview(workspace,folder):
    if type(folder) is not int or not 1<=folder<2**63:raise ValueError('Некорректный проект.')
    path=Path(getattr(workspace,'path',workspace)).resolve()
    try:
        with closing(sqlite3.connect(path.as_uri()+'?mode=ro',uri=True,timeout=2)) as db:
            db.row_factory=sqlite3.Row;db.execute('PRAGMA query_only=ON');db.execute('PRAGMA trusted_schema=OFF');db.execute('BEGIN')
            if not db.execute('SELECT 1 FROM folders WHERE id=?',(folder,)).fetchone():raise ValueError('Выберите зарегистрированный проект.')
            counts={s:0 for s in _GOAL_STATES}
            for row in db.execute('SELECT state,count(*) AS n FROM goals WHERE folder=? GROUP BY state',(folder,)):
                if row['state'] in _GOAL_STATES:counts[row['state']]=row['n']
            goals=[dict(r) for r in db.execute('SELECT id,title,state,step,criteria,version,changed FROM goals WHERE folder=? ORDER BY changed DESC,id DESC LIMIT 50',(folder,))]
            tables={r[0] for r in db.execute("SELECT name FROM sqlite_schema WHERE type='table' AND name IN ('studio_router_runs','studio_audit_jobs','studio_goal_plans')")}
            jobs=[];active=Counter();job_totals=Counter()
            if 'studio_audit_jobs' in tables:
                for r in db.execute('SELECT role,state,count(*) AS n FROM studio_audit_jobs WHERE folder=? GROUP BY role,state',(folder,)):
                    role=_state(r['role'],ROLES);state=_state(r['state'],_STATES);job_totals[(role,state)]+=r['n']
                for r in db.execute('SELECT id,role,model,state,attempts,created,updated FROM studio_audit_jobs WHERE folder=? ORDER BY id DESC LIMIT 50',(folder,)):
                    role=_state(r['role'],ROLES);state=_state(r['state'],_STATES);provider='embedding' if role=='semantic_context' else 'qwen'
                    jobs.append(dict(id=r['id'],role=role,model=_model(r['model'],provider),state=state,attempts=r['attempts'],created=_safe_time(r['created']),updated=_safe_time(r['updated'])))
            scenarios=[]
            if 'studio_goal_plans' in tables:
                scenarios=[dict(id=r['id'],goal=r['goal'],mode=_state(r['mode'],_MODES),state=_state(r['state'],_SCENARIOS),version=r['version'],updated=_epoch(r['updated'])) for r in db.execute('SELECT id,goal,mode,state,version,updated FROM studio_goal_plans WHERE folder=? ORDER BY id DESC LIMIT 30',(folder,))]
            route_times={r['id']:_safe_time(r['updated']) for r in db.execute('SELECT id,updated FROM studio_router_runs WHERE folder=? ORDER BY id DESC LIMIT 50',(folder,))} if 'studio_router_runs' in tables else {}
    except (sqlite3.Error,OSError):raise ValueError('Локальная рабочая база недоступна.') from None
    u=usage_summary(workspace,folder);runs=u['recent'];agents=[]
    for role in sorted(ROLES):
        c={s:job_totals[(role,s)] for s in _STATES};recent=next((x for x in runs if x['role']==role),None)
        state='running' if c['running'] else 'queued' if c['queued'] else 'idle'
        agents.append(dict(role=role,state=state,queued=c['queued'],running=c['running'],completed=c['result_ready'],failed=c['failed']+c['interrupted'],last_run_id=recent['id'] if recent else None))
    journal=[dict(kind='route',id=r['id'],state=r['state'],at=route_times.get(r['id']),label=f"Router · {r['provider']} / {r['role']}") for r in runs]
    journal += [dict(kind='job',id=j['id'],state=j['state'],at=j['updated'],label=f"Local queue · {j['role']}") for j in jobs]
    journal += [dict(kind='scenario',id=s['id'],state=s['state'],at=s['updated'],label=f"Goal Engine · {s['mode']}") for s in scenarios]
    journal.sort(key=lambda r:r['at'] or '',reverse=True)
    ext=u['metrics']['external_calls']
    return dict(folder=folder,goals=goals,goal_counts=counts,goals_truncated=sum(counts.values())>len(goals),agents=agents,runs=runs,jobs=jobs,scenarios=scenarios,usage=u,gpu=gpu_metrics(),journal=journal[:60],costs=dict(external_calls=ext['sum'],unknown_calls=ext['unknown'],currency=None,amount=None),observed_at=_timestamp())
