"""Static project evidence only: never load or evaluate the inspected application.

Python uses ast; JS/TS/TSX use optional already-installed Tree-sitter grammars.
Imports indicate static source dependencies, not runtime calls or reachability.
Python import root is the selected directory; JS relative extension/index lookup is
repository-local, not a package-manager, tsconfig or bundler resolution claim.
"""
import ast
from collections import OrderedDict, defaultdict, namedtuple
import importlib
import importlib.util
import json
import os
from pathlib import Path, PurePosixPath
import posixpath
import re
import site
import sys
import sysconfig
from threading import Lock

from . import context_mode as cm


VERSION = "studio-architecture-1"
MAX_NODES, MAX_REFS, MAX_SYMBOLS, MAX_JSON = 3000, 12000, 16000, 2_000_000
LANG = dict(zip((".py",".js",".jsx",".mjs",".cjs",".ts",".tsx",".go",".rs",".java",".kt",
                 ".c",".h",".cpp",".hpp",".cs",".swift",".rb",".php",".sql",".css",".html",
                 ".md",".toml",".yaml",".yml"),
                ("python","javascript","javascript","javascript","javascript","typescript","typescript",
                 "go","rust","java","kotlin","c","c","cpp","cpp","csharp","swift","ruby","php","sql",
                 "css","html","markdown","toml","yaml","yaml")))
JS_EXT = (".js",".jsx",".mjs",".cjs",".ts",".tsx")
GRAMMAR = "tree_sitter_javascript", "tree_sitter_typescript"
_REF = namedtuple("_Ref", "kind module member level line column issue")
_PARSED = namedtuple("_Parsed", "symbols refs status bindings", defaults=((),))
_KINDS = {"python_import","js_import","js_export","js_require"}


class GraphCache:
    """Optional bounded in-process cache of parsed metadata, never text or a prior graph.

    A caller may use one per workspace. Resolution always reruns against the
    fresh inventory, even when importer content hasn't changed. Cold/warm graph
    results are identical; performance counters are intentionally out-of-band.
    """
    def __init__(self):
        self._data = OrderedDict()
        self._lock = Lock()
        self._hits = self._misses = self._entries_cost = 0

    def _get(self,key):
        with self._lock:
            found = self._data.get(key)
            if found is None:
                self._misses += 1
                return None
            self._hits += 1
            self._data.move_to_end(key)
            return found[0]

    def _put(self,key,parsed):
        cost = len(json.dumps(parsed,ensure_ascii=False).encode("utf-8")) + 200
        if cost > 100000:
            return
        with self._lock:
            old = self._data.pop(key,None)
            self._entries_cost += cost - (old[1] if old else 0)
            self._data[key] = (parsed,cost)
            while len(self._data)>256 or self._entries_cost>1_000_000:
                self._entries_cost -= self._data.popitem(last=False)[1][1]

    def stats(self):
        with self._lock:
            return {"hits":self._hits,"misses":self._misses,"entries":len(self._data)}


def _safe_name(name):
    return (type(name) is str and 0<len(name)<=180 and name.isidentifier() and not cm.sensitive_text(name))


def _safe_ref(name):
    return (type(name) is str and 0<len(name)<=240
            and re.fullmatch(r"[\w.@/+\-:]+", name) is not None
            and "://" not in name and not cm.sensitive_text(name)
            and not any(cm.PRIVATE_NAME.search(p) or p.casefold() in cm.SKIP
                        or (p.startswith(".") and p not in (".",".."))
                        for p in name.replace(":","/").split("/") if p))


def _problem(kind, line, col, reason, ref="<reference>"):
    return _REF(kind,ref,"",0,line,col,reason)


def _py(code):
    try:
        tree = ast.parse(code)
    except (SyntaxError, ValueError, RecursionError):
        return _PARSED((),(), "parse_error")
    # from pkg import sub may refer to a declared package attribute instead
    # of pkg/sub.py. Record direct bindings only; do not evaluate package code.
    bindings = set()
    for stmt in tree.body:
        if isinstance(stmt,(ast.ClassDef,ast.FunctionDef,ast.AsyncFunctionDef)):
            bindings.add(stmt.name)
        elif isinstance(stmt,(ast.Assign,ast.AnnAssign)):
            targets = stmt.targets if isinstance(stmt,ast.Assign) else [stmt.target]
            for target in targets:
                bindings.update(x.id for x in ast.walk(target) if isinstance(x,ast.Name)
                                and isinstance(x.ctx,ast.Store))
        elif isinstance(stmt,(ast.Import,ast.ImportFrom)):
            for alias in stmt.names:
                if isinstance(stmt,ast.ImportFrom) and stmt.level==1 and not stmt.module and not alias.asname:
                    continue  # explicit from . import sub is not a conflicting definition
                bindings.add(alias.asname or alias.name.split(".")[0])
    symbols, refs, calls = [], [], []
    modules, functions = {"importlib"}, {"__import__"}
    for i, n in enumerate(ast.walk(tree)):
        if i >= 150000:
            raise ValueError("Слишком большой AST; выберите подпапку.")
        if isinstance(n,(ast.ClassDef,ast.FunctionDef,ast.AsyncFunctionDef)):
            if _safe_name(n.name):
                symbols.append((n.name, {ast.ClassDef:"class",ast.FunctionDef:"function",
                                         ast.AsyncFunctionDef:"async_function"}[type(n)], n.lineno))
        elif isinstance(n,(ast.Import,ast.ImportFrom)):
            for alias in n.names:
                is_from = isinstance(n,ast.ImportFrom)
                module = (n.module or "") if is_from else alias.name
                member = alias.name if is_from else ""
                if (any(not _safe_name(s) for s in module.split(".") if s)
                        or (member and member!="*" and not _safe_name(member))):
                    refs.append(_problem("python_import",alias.lineno,alias.col_offset+1,"unsupported_reference"))
                    continue
                refs.append(_REF("python_import",module,member,n.level if is_from else 0,
                                 alias.lineno,alias.col_offset+1,""))
                if not is_from and alias.name == "importlib":
                    modules.add(alias.asname or "importlib")
                if is_from and n.level==0 and module=="importlib" and member=="import_module":
                    functions.add(alias.asname or member)
        elif isinstance(n,ast.Call):
            calls.append(n)
    for n in calls:
        f=n.func
        if ((isinstance(f,ast.Name) and f.id in functions) or
                (isinstance(f,ast.Attribute) and f.attr=="import_module" and
                 isinstance(f.value,ast.Name) and f.value.id in modules)):
            refs.append(_problem("python_import",n.lineno,n.col_offset+1,"dynamic","<dynamic import>"))
    return _PARSED(tuple(sorted(symbols,key=lambda s:(s[2],s[0],s[1]))),tuple(refs),"parsed",
                   tuple(sorted(s for s in bindings if _safe_name(s))))


def _module(name, root):
    # Do not import same-named Python files from an inspected project or cwd.
    spec = importlib.util.find_spec(name)
    if not spec or not spec.origin:
        raise ImportError
    origin = Path(spec.origin).resolve()
    trusted = [Path(p).resolve() for p in (sysconfig.get_path("purelib"),sysconfig.get_path("platlib"),
                                          site.getusersitepackages()) if isinstance(p,str)]
    if origin.is_relative_to(root) or not any(origin.is_relative_to(base) for base in trusted):
        raise ImportError
    return importlib.import_module(name)


def _parser(root,ext):
    try:
        ts = _module("tree_sitter",root)
        lang = _module(GRAMMAR[ext in (".tsx",".ts")],root)
        factory = (lang.language_tsx if ext==".tsx" else lang.language_typescript if ext==".ts" else lang.language)
        return ts.Parser(ts.Language(factory()))
    except (ImportError,OSError,AttributeError,TypeError,ValueError,RuntimeError):
        return None


def _js(code,parser):
    if parser is None:
        return _PARSED((),(),"parser_unavailable")
    data = code.encode("utf-8")
    syntax = parser.parse(data)
    if syntax is None or syntax.root_node.has_error:
        return _PARSED((),(),"parse_error")
    syms, refs, stack, count, shadowed = [], [], [syntax.root_node], 0, False
    types = {"function_declaration":"function","generator_function_declaration":"function",
             "class_declaration":"class","interface_declaration":"interface",
             "type_alias_declaration":"type","enum_declaration":"enum","method_definition":"method"}
    def token(n,maxlen=240):
        if n is None or n.end_byte-n.start_byte>maxlen*4:
            return ""
        return data[n.start_byte:n.end_byte].decode("utf-8")
    def add(n,kind,literal):
        line,col=n.start_point.row+1,n.start_point.column+1
        if literal is None or literal.type!="string":
            refs.append(_problem(kind,line,col,"dynamic","<dynamic require>" if kind=="js_require" else "<dynamic import>"))
            return
        val = token(literal)
        if len(val)<3 or val[0] not in "'\"" or val[-1]!=val[0] or not _safe_ref(val[1:-1]):
            refs.append(_problem(kind,line,col,"unsupported_reference"))
            return
        refs.append(_REF(kind,val[1:-1],"",0,line,col,""))
    while stack:
        n=stack.pop(); count+=1
        if count>150000:
            raise ValueError("Слишком большой AST; выберите подпапку.")
        kids=n.named_children
        stack.extend(reversed(kids))
        t=n.type
        symbolkind=types.get(t)
        if t=="variable_declarator":
            val=n.child_by_field_name("value")
            if val and val.type in ("arrow_function","function_expression"):
                symbolkind="function"
        if symbolkind:
            name=token(n.child_by_field_name("name"),180)
            if _safe_name(name):
                syms.append((name,symbolkind,n.start_point.row+1))
        if t=="import_statement":
            lit=n.child_by_field_name("source")
            req=next((c for c in kids if c.type=="import_require_clause"),None)
            if req:
                add(n,"js_require",req.child_by_field_name("source"))
            else:
                add(n,"js_import",lit)
        elif t=="export_statement":
            lit=n.child_by_field_name("source")
            if lit:
                add(n,"js_export",lit)
        elif t=="call_expression":
            f=n.child_by_field_name("function")
            if f is None:
                continue
            if f.type=="import":
                refs.append(_problem("js_import",n.start_point.row+1,n.start_point.column+1,
                                     "dynamic","<dynamic import>"))
            elif f.type=="identifier" and token(f)=="require":
                args=n.child_by_field_name("arguments")
                items=[c for c in args.named_children if c.type!="comment"] if args else []
                add(n,"js_require",items[0] if len(items)==1 else None)
        elif t=="identifier" and token(n)=="require":
            parent=n.parent
            if parent and (parent.type!="call_expression" or parent.child_by_field_name("function")!=n):
                shadowed=True
    if shadowed:
        refs=[_problem(r.kind,r.line,r.column,"shadowed_require","<require>")
              if r.kind=="js_require" and not r.issue else r for r in refs]
    return _PARSED(tuple(sorted(syms,key=lambda s:(s[2],s[0],s[1]))),tuple(refs),"parsed")


def _display(ref):
    if ref.issue:
        return ref.module
    if ref.kind=="python_import":
        head="."*ref.level + ref.module
        return ("from "+head+" import "+ref.member) if ref.member else head
    return ref.module


def _resolve(path,ref,paths,pyindex,bindings,package_root,package_name):
    """Return unique repository target, or an explicit reason; never query disk/registry."""
    if ref.issue:
        return None,ref.issue
    if ref.kind=="python_import":
        pkg=path.split("/")[:-1]
        # A registered package folder is itself a level. Keep its local name
        # empty in the index: never interpret a valid '..' as a disk traversal.
        if ref.level>len(pkg)+int(package_root):
            return None,"outside_scope"
        if ref.level:
            head=pkg[:len(pkg)-ref.level+1]
            base=".".join(head + ([ref.module] if ref.module else []))
        elif package_root:
            top,_,tail=ref.module.partition(".")
            if not package_name or top!=package_name:
                # A sibling of the selected package is not automatically a top-level
                # Python module. There is no verified sys.path entry for it.
                return None,"external" if top in sys.stdlib_module_names else "external_or_unresolved"
            if package_name in pyindex:
                # Both the selected package and an inner module/package could own this name.
                return None,"ambiguous"
            base=tail
        else:
            base=ref.module
        member=".".join(filter(None,(base,ref.member)))
        choices=pyindex.get(member,()) if ref.member and ref.member!="*" else ()
        parents=pyindex.get(base,())
        if choices and any(ref.member in bindings.get(p,()) or
                           not (p.endswith("/__init__.py") or p=="__init__.py") for p in parents):
            return None,"ambiguous"
        if not choices:
            choices=parents
        if len(choices)==1:
            return choices[0],""
        if len(choices)>1:
            return None,"ambiguous"
        if ref.level:
            return None,"unresolved_local"
        if ref.module.split(".")[0] in sys.stdlib_module_names:
            return None,"external"
        return None,"external_or_unresolved"
    spec=ref.module
    if not spec.startswith(("./","../")):
        if spec.startswith(("/", "~", "@/", "#")):
            return None,"alias_or_outside_scope"
        return None,"external" if spec.startswith("node:") else "external_or_alias"
    base=posixpath.normpath(posixpath.join(posixpath.dirname(path),spec))
    if base==".." or base.startswith("../") or base.startswith("/"):
        return None,"outside_scope"
    ext=PurePosixPath(base).suffix
    choices=([base] if base in paths else []) if ext else [
        candidate for candidate in [*(base+s for s in JS_EXT),
                                   *(posixpath.join(base,"index"+s) for s in JS_EXT)] if candidate in paths]
    if len(choices)==1:
        return choices[0],""
    return None,"ambiguous" if len(choices)>1 else "unresolved_local"


def build_graph(root, *, cache=None):
    """Canonical JSON-compatible snapshot, bounded or rejected; no guessed runtime edges."""
    if cache is not None and type(cache) is not GraphCache:
        raise ValueError("Нужен локальный GraphCache; сохранённый граф не является кэшем парсера.")
    try:
        base=cm._anchor(root)
        # Bind the fingerprint/cache to a root without returning its absolute path.
        rootkey=cm._digest(os.path.normcase(str(base)))
        entries,parsed,pyindex,parsers={}, {}, defaultdict(list), {}
        totalrefs=totalsyms=0
        for path,sha,text in cm._documents(base):
            if cm.sensitive_text(path):
                continue
            ext=PurePosixPath(path).suffix.casefold()
            language=LANG.get(ext,"other")
            if len(entries)>=MAX_NODES:
                raise ValueError("Слишком много узлов; выберите подпапку.")
            parser=None
            if ext in JS_EXT:
                grammar=ext if ext in (".ts",".tsx") else ".js"
                if grammar not in parsers:
                    parsers[grammar]=_parser(base,grammar)
                parser=parsers[grammar]
            if language in ("javascript","typescript") and parser is None:
                scan=_PARSED((),(),"parser_unavailable")
            elif language not in ("python","javascript","typescript"):
                scan=_PARSED((),(),"unsupported_language")
            else:
                backend=("ast",sys.version_info[:3]) if parser is None else (
                    "tree_sitter",getattr(parser.language,"abi_version",None),
                    getattr(parser.language,"semantic_version",None))
                key=(rootkey, VERSION, ext, sha, backend)
                scan=cache._get(key) if cache else None
                if scan is None:
                    scan=_py(text) if language=="python" else _js(text,parser)
                    if cache:
                        cache._put(key,scan)
            totalrefs+=max(len(scan.refs),int(scan.status!="parsed")); totalsyms+=len(scan.symbols)
            if totalrefs>MAX_REFS or totalsyms>MAX_SYMBOLS:
                raise ValueError("Превышен лимит ссылок или символов; выберите подпапку.")
            entries[path]={"id":path,"path":path,"language":language,"sha256":sha,
                           "symbols":[{"name":n,"kind":k,"line":l} for n,k,l in scan.symbols]}
            parsed[path]=scan
            if language=="python":
                pp=path[:-3].split("/")
                name=pp[:-1] if pp[-1]=="__init__" else pp
                if name and all(p.isidentifier() for p in name):
                    pyindex[".".join(name)].append(path)
        paths=set(entries); grouped=defaultdict(set); issues=set()
        package_root="__init__.py" in entries
        package_name=base.name if package_root and _safe_name(base.name) else None
        if package_root:
            pyindex[""].append("__init__.py")
        bindings={p:frozenset(v.bindings) for p,v in parsed.items() if v.bindings}
        for path in sorted(entries):
            scan=parsed[path];sha=entries[path]["sha256"]
            if scan.status!="parsed":
                issues.add((path,1,sha,"<parser>",scan.status))
            for ref in scan.refs:
                target,reason=_resolve(path,ref,paths,pyindex,bindings,package_root,package_name)
                label=_display(ref)
                if reason:
                    # Do not publish unresolved/ignored relative filenames or absolute paths.
                    if reason in ("outside_scope","unresolved_local","alias_or_outside_scope"):
                        label="<unresolved local module>"
                    elif (not ref.issue and ref.kind=="python_import" and
                          any(cm.PRIVATE_NAME.search(p) for p in re.split(r"[\s.:/]+",label) if p)):
                        label="<module>"
                    issues.add((path,ref.line,sha,label,reason))
                else:
                    grouped[(path,target,ref.kind)].add((path,ref.line,ref.column,sha,label))
        nodes=[entries[p] for p in sorted(entries)]
        edges=[{"id":cm._digest([a,b,kind]),"source":a,"target":b,"kind":kind,
                "evidence":[{"path":p,"line":line,"column":col,"sha256":sha,"reference":ref}
                            for p,line,col,sha,ref in sorted(evs)]}
               for (a,b,kind),evs in sorted(grouped.items())]
        unresolved=[{"source":p,"line":line,"sha256":sha,"reference":label,"reason":reason}
                    for p,line,sha,label,reason in sorted(issues)]
        states=[v.status for v in parsed.values()]
        metrics={"nodes":len(nodes),"edges":len(edges),"evidence":sum(len(e["evidence"]) for e in edges),
                 "unresolved":len(unresolved),"files_parsed":states.count("parsed"),
                 "unsupported_files":states.count("unsupported_language"),"parse_errors":states.count("parse_error"),
                 "parser_unavailable":states.count("parser_unavailable")}
        graph={"version":VERSION,"inventory_hash":cm._digest([rootkey,[(n["path"],n["sha256"]) for n in nodes]]),
               "nodes":nodes,"edges":edges,"unresolved":unresolved,"metrics":metrics}
        graph["graph_hash"]=cm._digest(graph)
        if len(json.dumps(graph,ensure_ascii=False).encode("utf-8"))>MAX_JSON:
            raise ValueError("Граф превышает 2 МБ; выберите подпапку.")
        return graph
    except (OSError, UnicodeError, RecursionError):
        raise ValueError("Не удалось безопасно построить граф исходников.") from None


def verify_graph(root, graph):
    """Fail closed for stale, tampered, foreign-root, oversize or malformed graphs."""
    try:
        keys={"version","inventory_hash","graph_hash","nodes","edges","unresolved","metrics"}
        if (type(graph) is not dict or set(graph)!=keys or graph["version"]!=VERSION
                or type(graph["graph_hash"]) is not str or not re.fullmatch(r"[a-f0-9]{64}",graph["graph_hash"])
                or any(type(graph[k]) is not list or len(graph[k])>limit for k,limit in
                       (("nodes",MAX_NODES),("edges",MAX_REFS),("unresolved",MAX_REFS)))):
            return False
        return (graph["graph_hash"]==cm._digest({k:v for k,v in graph.items() if k!="graph_hash"})
                and graph["graph_hash"]==build_graph(root)["graph_hash"])
    except (OSError,TypeError,ValueError,KeyError,RecursionError):
        return False
