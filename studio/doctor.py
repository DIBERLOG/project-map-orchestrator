"""Read-only local prerequisite/version report. No install, download, account data or DB writes."""
import importlib.metadata
import os
import platform
import re
import shutil
import sqlite3
import subprocess
import sys

from . import __version__, qwen, embedding_context, archify_adapter
from .worktree_store import _git_exe
from .workspace_overview import gpu_metrics


def _version(name):
    try:
        v=importlib.metadata.version(name)
        return v if isinstance(v,str) and len(v)<=100 else None
    except (importlib.metadata.PackageNotFoundError,ValueError,OSError):return None


def _git_version():
    try:
        exe=_git_exe()
        p=subprocess.run([exe,'--version'],cwd=os.path.dirname(exe),stdin=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
            stdout=subprocess.PIPE,timeout=3,check=True,creationflags=subprocess.CREATE_NO_WINDOW if os.name=='nt' else 0)
        v=p.stdout.decode('utf-8').strip()
        return v if re.fullmatch(r'git version [0-9][A-Za-z0-9.\-]{0,80}',v) else None
    except (ValueError,OSError,UnicodeError,subprocess.SubprocessError):return None


def report():
    deps={n:_version(n) for n in ('tree-sitter','tree-sitter-javascript','tree-sitter-typescript')}
    try:local=qwen.models();ollama=True
    except (ValueError,OSError):local=[];ollama=False
    try:embedding=embedding_context.available() if ollama else False
    except (ValueError,OSError):embedding=False
    try:
        a=archify_adapter.status()
        archify={'available':bool(a.get('available',False)), 'version':a.get('version') if isinstance(a.get('version'),str) else None}
    except (ValueError,OSError,TypeError):archify={'available':False,'version':None}
    return {'version':__version__,'platform':platform.system(),'architecture':platform.machine(),
            'python':platform.python_version(),'sqlite':sqlite3.sqlite_version,
            'python_supported':sys.version_info>=(3,11),'git':_git_version(),
            'optional_parsers':deps,'javascript_typescript_parser_available':all(deps.values()),
            'node_visible':bool(shutil.which('node')),'codex_visible':bool(shutil.which('codex') or shutil.which('codex.cmd')),
            'ollama_reachable':ollama,'local_qwen':local,'embeddinggemma_available':embedding,'archify':archify,
            'gpu':gpu_metrics(),'notes':['No downloads or provider inference performed.','Local-only deterministic routes remain available when Ollama is absent.','An unavailable optional parser/tool limits the corresponding verification; no cloud fallback.']}
