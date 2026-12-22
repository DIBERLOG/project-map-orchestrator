"""Build and check a local, source-only Intelligence Studio snapshot. Standard library only."""
import argparse
import ast
import hashlib
import http.client
import io
import json
import os
from pathlib import Path
import re
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
from threading import Thread
from queue import Queue, Empty
import zipfile

ROOT = Path(__file__).resolve().parent
MODULES = """__init__ __main__ archify_adapter architecture_graph architecture_service
architecture_versions audit_queue backup context_benchmark context_mode deepseek diagram_renderer
disclosure doctor embedding_context evolution_benchmark evolution_store goal_engine goal_runner mcp
memory_store pmap_adapter qwen recommendation_ai recommendation_selection recommendations router
router_runs router_service server session_recovery snapshots sources specialists usage_stats
workspace workspace_overview worktree_review worktree_store""".split()
FILES = tuple(sorted(["build_studio_release.py", "STUDIO_RELEASE_GUIDE.md", "studio.ps1",
                      *["studio/"+m+".py" for m in MODULES],
                      *["studio/web/"+n for n in ("app.js", "index.html", "mark.svg", "theme.css")]]))
MANIFEST = "STUDIO_MANIFEST.json"
FORMAT = "studio-portable-source-v1"
LIMIT, TOTAL, ZMAX = 4*1024**2, 16*1024**2, 20*1024**2
STAMP = (1980, 1, 1, 0, 0, 0)
HEX = re.compile(r"[0-9a-f]{64}")
SEMVER = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+(?:-[a-zA-Z0-9.-]+)?")
sha = lambda b: hashlib.sha256(b).hexdigest()


def stable(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def file_hash(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def version(data):
    tree = ast.parse(data)
    vals = [n.value.value for n in tree.body if isinstance(n, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id=="__version__" for t in n.targets)
            and isinstance(n.value, ast.Constant)]
    if len(vals)!=1 or not isinstance(vals[0],str) or not SEMVER.fullmatch(vals[0]):
        raise ValueError("Invalid Studio source version")
    return vals[0]


def reparse(s):
    return stat.S_ISLNK(s.st_mode) or bool(getattr(s,"st_file_attributes",0) & 0x400)


def source(root, name):
    path = root
    for part in name.split("/"):
        path = path/part
        st = path.lstat()
        if reparse(st):
            raise ValueError("Linked/reparse input is not permitted: "+name)
    if not stat.S_ISREG(st.st_mode) or path.resolve()!=path or not 0<st.st_size<=LIMIT:
        raise ValueError("Not a bounded regular source file: "+name)
    with path.open("rb") as f:
        if not os.path.samestat(st,os.fstat(f.fileno())):
            raise ValueError("Source changed during build")
        data = f.read(LIMIT+1)
    if len(data)!=st.st_size or path.stat().st_mtime_ns!=st.st_mtime_ns:
        raise ValueError("Source changed during build")
    data.decode("utf-8-sig")  # Portable source must be readable UTF-8, not a compiled binary.
    if b"\x00" in data:
        raise ValueError("Binary input refused")
    return data


def provenance(root):
    # No path, untracked names, status text, author, Git configuration, time or host is exported.
    unknown={"head":None,"dirty":None,"status_sha256":None}
    exe=shutil.which("git")
    if not exe or not (root/".git").exists():
        return unknown
    env={k:v for k,v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_OPTIONAL_LOCKS="0",GIT_CONFIG_NOSYSTEM="1",GIT_CONFIG_GLOBAL=os.devnull,
               GIT_TERMINAL_PROMPT="0",LC_ALL="C")
    def git(*args):
        return subprocess.run([exe,"--no-optional-locks","-c","core.fsmonitor=false","-c",
                               "core.untrackedCache=false","-C",str(root),*args],env=env,
                              stdin=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
                              stdout=subprocess.PIPE,timeout=20,check=True).stdout
    head=git("rev-parse","--verify","HEAD").decode("ascii").strip()
    if not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}",head):
        raise ValueError("Unverifiable Git HEAD")
    raw=git("status","--porcelain=v1","-z","--untracked-files=normal","--ignore-submodules=all")
    return {"head":head,"dirty":bool(raw),"status_sha256":sha(raw)}


def manifest(blobs, git):
    entries=[{"path":n,"size":len(blobs[n]),"sha256":sha(blobs[n])} for n in FILES]
    return {"format":FORMAT,"version":version(blobs["studio/__init__.py"]),
            "publication":"local-source-snapshot-not-a-tag","git":git,"files":entries,
            "source_fingerprint":sha(stable(entries))}


def member(name, data, z):
    info=zipfile.ZipInfo(name,STAMP)
    info.create_system=3
    info.external_attr=(stat.S_IFREG|0o644)<<16
    info.compress_type=zipfile.ZIP_STORED  # Identical on different zlib builds; package is small.
    z.writestr(info,data)


def build(root, output):
    root,output=Path(root).resolve(strict=True),Path(output).absolute()
    if output.suffix.lower()!=".zip" or output.resolve().is_relative_to(root):
        raise ValueError("Choose a NEW .zip outside the source checkout")
    side=output.with_suffix(output.suffix+".sha256")
    if output.exists() or side.exists():
        raise FileExistsError("Output or checksum already exists; choose a new name")
    blobs={n:source(root,n) for n in FILES}
    if sum(map(len,blobs.values()))>TOTAL:
        raise ValueError("Source budget exceeded")
    m=manifest(blobs,provenance(root))
    with output.open("xb") as file:
        try:
            with zipfile.ZipFile(file,"w",allowZip64=False) as z:
                for n,data in sorted({**blobs,MANIFEST:stable(m)+b"\n"}.items()):
                    member(n,data,z)
        except BaseException:
            file.close()
            output.unlink()
            raise
    try:
        archived=verify(output)
        with side.open("x",encoding="ascii",newline="\n") as f:
            f.write(archived["sha256"]+"\n")
    except BaseException:
        output.unlink()
        raise
    return archived


def inspect_archive(archive, expected=None, into=None):
    if expected is not None and (not isinstance(expected,str) or not HEX.fullmatch(expected)):
        raise ValueError("Expected SHA-256 must be 64 lowercase hex characters")
    if not archive.is_file() or archive.stat().st_size>ZMAX:
        raise ValueError("Not a bounded ZIP")
    # Hash, read and validate through one handle before writing any inspected file.
    with archive.open("rb") as f:
        digest=hashlib.file_digest(f,"sha256").hexdigest()
        if expected is not None and digest!=expected:
            raise ValueError("Archive SHA-256 does not match")
        f.seek(0)
        with zipfile.ZipFile(f) as z:
            infos=z.infolist()
            if [i.filename for i in infos]!=sorted((*FILES,MANIFEST)):
                raise ValueError("Unexpected, missing, duplicate or unsafe archive entry")
            if z.comment or any(i.orig_filename!=i.filename or i.compress_type!=zipfile.ZIP_STORED or
                    i.external_attr!=(stat.S_IFREG|0o644)<<16 or i.create_system!=3 or
                    i.flag_bits!=0 or i.extra or i.comment or i.date_time!=STAMP or
                    i.file_size!=i.compress_size or not 0<i.file_size<=LIMIT for i in infos):
                raise ValueError("Unsupported ZIP metadata or entry size")
            if sum(i.file_size for i in infos)>TOTAL+131072 or z.getinfo(MANIFEST).file_size>131072:
                raise ValueError("Archive too large")
            data={n:z.read(n) for n in FILES}
            raw=z.read(MANIFEST)
    m=json.loads(raw)
    if not isinstance(m,dict) or not isinstance(m.get("git"),dict):
        raise ValueError("Missing release provenance")
    g=m["git"]
    known=(isinstance(g.get("head"),str) and re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}",g["head"])
           and type(g.get("dirty")) is bool and isinstance(g.get("status_sha256"),str) and HEX.fullmatch(g["status_sha256"]))
    if set(g)!={"head","dirty","status_sha256"} or not (known or all(v is None for v in g.values())):
        raise ValueError("Invalid release provenance")
    if raw!=stable(manifest(data,g))+b"\n":
        raise ValueError("Manifest or file digest mismatch")
    # Reject hidden bytes outside entries, e.g. a prepended stub or post-EOCD trailer.
    canonical=io.BytesIO()
    with zipfile.ZipFile(canonical,"w",allowZip64=False) as z:
        for n,b in sorted({**data,MANIFEST:raw}.items()):
            member(n,b,z)
    if sha(canonical.getvalue())!=digest:
        raise ValueError("Noncanonical archive framing")
    if into:
        # Caller provides a new temp child. Never extractall and never overwrite a local installation.
        into.mkdir()
        for name,body in {**data,MANIFEST:raw}.items():
            p=into/name
            p.parent.mkdir(parents=True,exist_ok=True)
            with p.open("xb") as out:
                out.write(body)
            if file_hash(p)!=sha(body):
                raise ValueError("Extracted-file hash mismatch")
    return {"version":m["version"],"files":len(FILES),"source_fingerprint":m["source_fingerprint"],
            "sha256":digest,"git":g,"publication":m["publication"]}


def verify(archive, expected=None, smoke=False):
    archive=Path(archive)
    if smoke and expected is None:
        raise ValueError("Executing smoke checks requires a trusted --expect-sha256")
    with tempfile.TemporaryDirectory(prefix="studio-release-verify-") as d:
        parent=Path(d)
        result=inspect_archive(archive,expected,parent/"source")
        if smoke:
            result["smoke"]=smoke_test(parent/"source",parent,result["version"])
        return result


# Subprocesses use the installed interpreter and its stdlib only. No inherited HOME,
# PYTHONPATH, provider keys, startup hooks, model processes or outbound connections.
# This is a functional smoke of trusted source, NOT a sandbox for unknown programs.
_GUARD = """
import os, sys, runpy
from pathlib import Path
root=Path(sys.argv[1]).resolve(); sys.path.insert(0,str(root))
entry=sys.argv[2]; sys.argv=sys.argv[3:]
def guard(event,args):
    if event in ('socket.connect','socket.getaddrinfo','subprocess.Popen','os.system'):
        raise RuntimeError('No external processes or outbound connections during offline smoke')
sys.addaudithook(guard)
if entry=='cli':
    runpy.run_module('studio',run_name='__main__',alter_sys=True)
elif entry=='mcp':
    sys.path.insert(0,str(root/'studio')); runpy.run_path(str(root/'studio/mcp.py'),run_name='__main__')
elif entry=='server':
    import threading, _thread
    def stop():
        if sys.stdin.buffer.readline():
            _thread.interrupt_main()
    threading.Thread(target=stop,daemon=True).start()
    runpy.run_module('studio',run_name='__main__',alter_sys=True)
"""


def smoke_test(root, parent, v):
    for n in FILES:
        if n.endswith(".py"):
            compile((root/n).read_bytes(),n,"exec",dont_inherit=True)
    env={k:os.environ[k] for k in ("SystemRoot","WINDIR","COMSPEC","SYSTEMDRIVE","LANG") if k in os.environ}
    home=parent/"home";home.mkdir()
    env.update({k:str(home) for k in ("HOME","USERPROFILE","APPDATA","LOCALAPPDATA","TEMP","TMP","TMPDIR")})
    def command(entry,*args):
        return [sys.executable,"-I","-S","-B","-u","-X","utf8","-c",_GUARD,str(root),entry,*map(str,args)]
    def invoke(entry,*args,body=b""):
        return subprocess.run(command(entry,*args),cwd=root,env=env,input=body,capture_output=True,
                              check=True,timeout=20).stdout
    if invoke("cli","studio","--version").decode().strip()!="Intelligence Studio "+v:
        raise ValueError("CLI version mismatch")
    rpc=b'{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}\n{"jsonrpc":"2.0","id":2,"method":"tools/list"}\n'
    rows=[json.loads(line) for line in invoke("mcp","mcp.py",body=rpc).splitlines()]
    if len(rows)!=2 or rows[0].get("result",{}).get("serverInfo")!={"name":"intelligence-studio","version":v}:
        raise ValueError("stdio handshake failed")
    names=[t["name"] for t in rows[1]["result"]["tools"]]
    if len(set(names))!=len(names) or not {"studio_status","studio_collect_disclosure","studio_evolution"}<=set(names):
        raise ValueError("Incomplete MCP discovery")
    with socket.socket(socket.AF_INET,socket.SOCK_STREAM) as available:
        available.bind(("127.0.0.1",0));port=available.getsockname()[1]
    process=subprocess.Popen(command("server","studio","--no-browser","--port",port,"--db",parent/"synthetic.sqlite3"),
                             cwd=root,env=env,stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
    try:
        lines=Queue()
        Thread(target=lambda:lines.put(process.stdout.readline(32)),daemon=True).start()
        try:
            if lines.get(timeout=15).decode("ascii").strip()!=f"http://127.0.0.1:{port}/":
                raise ValueError("Unexpected server startup banner")
        except (Empty,ValueError) as exc:
            raise ValueError("Extracted server did not start") from exc
        def get(route):
            c=http.client.HTTPConnection("127.0.0.1",port,timeout=4)
            try:
                c.request("GET",route)
                r=c.getresponse()
                if r.status!=200:raise ValueError("Extracted endpoint failed: "+route)
                return r.read(LIMIT+1)
            finally:c.close()
        if json.loads(get("/api/version"))!={"app":"intelligence-studio","version":v,"workspace":"isolated"}:
            raise ValueError("Extracted HTTP version mismatch")
        health=json.loads(get("/api/health"))
        if health.get("app")!="intelligence-studio" or Path(health["root"]).resolve()!=root/"studio":
            raise ValueError("Health is not from this extracted checkout")
        for route,file in (("/","index.html"),("/theme.css","theme.css"),("/app.js","app.js"),("/mark.svg","mark.svg")):
            if get(route)!=(root/"studio"/"web"/file).read_bytes():
                raise ValueError("Static asset mismatch: "+file)
        process.stdin.write(b"\n");process.stdin.flush()
        if process.wait(timeout=10)!=0:
            raise ValueError("Server did not stop cleanly")
    finally:
        if process.poll() is None:
            process.kill();process.wait(timeout=5)
        process.stdin.close();process.stdout.close();process.stderr.close()
    return {"compile":"passed","cli_version":v,"stdio_tools":len(names),"http_workspace":"isolated",
            "web_assets":4,"models_called":False,"external_calls":0}


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    subs=parser.add_subparsers(dest="action",required=True)
    b=subs.add_parser("build");b.add_argument("--output",required=True,type=Path)
    p=subs.add_parser("verify");p.add_argument("--archive",required=True,type=Path)
    p.add_argument("--expect-sha256");p.add_argument("--smoke",action="store_true")
    args=parser.parse_args()
    try:
        r=(build(ROOT,args.output) if args.action=="build" else verify(args.archive,args.expect_sha256,args.smoke))
    except (OSError,ValueError,KeyError,SyntaxError,RecursionError,subprocess.SubprocessError,zipfile.BadZipFile) as exc:
        parser.exit(1,f"Release check failed: {exc}\n")
    print(json.dumps(r,sort_keys=True,ensure_ascii=True))


if __name__=="__main__":
    main()
