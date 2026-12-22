"""Run with python -m studio. Data is kept outside the selected source tree."""
import argparse
import errno
import http.client
import json
import os
from pathlib import Path
import webbrowser

from . import __version__
from .server import make_server
from .workspace import Workspace


def running(port, require_default=False):
    client = http.client.HTTPConnection('127.0.0.1', port, timeout=2)
    try:
        client.request('GET', '/api/health')
        response = client.getresponse()
        compatible = response.status == 200 and json.loads(response.read(4096)) == {
            'app': 'intelligence-studio', 'root': str(Path(__file__).parent.resolve())}
        if compatible and require_default:
            client.request('GET', '/api/version')
            response=client.getresponse()
            compatible=response.status==200 and json.loads(response.read(4096))=={
                'app':'intelligence-studio','version':__version__,'workspace':'default'}
        return compatible
    except (OSError, ValueError, http.client.HTTPException):
        return False
    finally:
        client.close()


def main():
    parser = argparse.ArgumentParser(description="Intelligence Studio local workspace")
    parser.add_argument("--version", action="version", version=f"Intelligence Studio {__version__}")
    parser.add_argument("--doctor", action="store_true", help="Read local environment status; no install or model download.")
    parser.add_argument('--port', type=int, default=4321)
    parser.add_argument('--no-browser', action='store_true')
    parser.add_argument('--db', type=Path, default=Path.home()/'.intelligence-studio'/'workspace.sqlite3')
    parser.add_argument('--pmap-db', type=Path, help='Optional absolute path to the legacy PMAP SQLite (read-only).')
    args = parser.parse_args()
    if args.doctor:
        from .doctor import report
        print(json.dumps(report(),ensure_ascii=False,indent=2),flush=True)
        return
    if not 1<=args.port<=65535:
        parser.error('Invalid port')
    if args.pmap_db is not None and (not args.pmap_db.is_absolute() or str(args.pmap_db).startswith(('\\\\','//')) or args.pmap_db.is_symlink() or not args.pmap_db.is_file()):
        parser.error('The legacy PMAP database must be an existing absolute local file')
    if args.pmap_db is not None and args.db.resolve()==args.pmap_db.resolve():
        parser.error('Studio database and legacy PMAP database must be separate')
    # Duplicate default launcher should not construct repositories or recover
    # queue state before opening the already running compatible service.
    default_db=Path.home()/'.intelligence-studio'/'workspace.sqlite3'
    if args.pmap_db is None and args.db.resolve()==default_db.resolve() and running(args.port,require_default=True):
        url=f'http://127.0.0.1:{args.port}/'
        print('Studio already running:',url,flush=True)
        if not args.no_browser:webbrowser.open(url)
        return
    key = os.environ.pop('DEEPSEEK_API_KEY', '').strip()
    try:
        workspace = Workspace(args.db)
        server = make_server(workspace, args.port, key, pmap_path=args.pmap_db)
    except OSError as exc:
        if exc.errno != errno.EADDRINUSE or args.pmap_db is not None or not running(args.port,require_default=True) or args.db.resolve() != default_db.resolve():
            raise
        url = f'http://127.0.0.1:{args.port}/'
        print('Studio already running:', url, flush=True)
        if not args.no_browser:
            webbrowser.open(url)
        return
    except ValueError as exc:
        parser.exit(2, f"Studio: {exc}\n")
    with server:
        url = f'http://127.0.0.1:{server.server_port}/'
        print(url, flush=True)
        if not args.no_browser:
            webbrowser.open(url)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == '__main__':
    main()
