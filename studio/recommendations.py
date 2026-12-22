"""Deterministic, local-only Python AST observations. No project imports, writes or patching.

Every eligible Python file is scanned, even when the caller provides a search
hint. No hint/source text is stored in this report. Failure to find a rule is
not proof that code is correct. Deliberate stubs and shared defaults may be valid.
"""
import ast
from collections import defaultdict, deque
import json
import os
from pathlib import PurePosixPath

from . import context_mode as cm


VERSION = "studio-recommendations-1"
METHOD = "deterministic_rules"
MAX_CARDS = 128
MAX_REPORT_BYTES = 220 * 1024
MAX_SITES = 20000
MAX_FILE_NODES = 150000
MAX_AST_NODES = 1_000_000
CATEGORIES = ("change", "addition", "improvement")
RULES = {
    "python.mutable_default_literal": {
        "category":"change", "kind":"observed", "title":"Проверить изменяемое значение по умолчанию",
        "issue":"Параметр получает изменяемый литерал при определении функции. Вызовы без явного аргумента получают один объект. Фактическое изменение объекта анализатор не проверял.",
        "proposal":"Если вызовам нужны независимые объекты, создавайте значение внутри функции. Для различения пропущенного аргумента и допустимого None используйте отдельное значение-маркер.",
        "benefit":"Последовательные вызовы не разделят состояние случайно.",
        "complexity":"low", "risk":"medium",
        "check":"Проверьте два последовательных вызова без аргумента и случай, когда вызывающая сторона явно передаёт объект. Уточните, не предусмотрено ли совместное состояние."},
    "python.public_not_implemented_stub": {
        "category":"addition", "kind":"suggestion", "title":"Уточнить контракт функции-заглушки",
        "issue":"В открытой функции верхнего уровня после необязательной строки документации стоит только raise NotImplementedError. Это может быть преднамеренная точка расширения.",
        "proposal":"Сверьте назначение с владельцем API. Если функция заявлена как доступная, реализуйте согласованный сценарий; если нет, явно укажите ограничение в описании API.",
        "benefit":"Пользователь функции сможет отличить поддерживаемый сценарий от намеренной заглушки.",
        "complexity":"medium", "risk":"medium",
        "check":"Добавьте или найдите тест ожидаемого результата для поддерживаемого сценария либо тест документированного отказа."},
    "python.adjacent_duplicate_import": {
        "category":"improvement", "kind":"observed", "title":"Проверить соседние одинаковые импорты",
        "issue":"Две соседние инструкции импорта в одном теле имеют одинаковую структуру, включая псевдонимы. Это наблюдение по исходнику, а не измерение быстродействия.",
        "proposal":"Если повтор не предусмотрен специальным загрузчиком, оставьте одну инструкцию импорта.",
        "benefit":"В этом месте останется одно объявление зависимости вместо двух.",
        "complexity":"low", "risk":"low",
        "check":"Сверьте обе указанные позиции и проверьте импорт модуля в штатных тестах после ручной правки."},
}


def digest(obj):
    """SHA-256 of sorted-key compact UTF-8 JSON, without ASCII escaping."""
    return cm._digest(obj)


def card_id(card_without_id):
    return digest(card_without_id)


def report_digest(report_without_hash):
    return digest(report_without_hash)


def _sizeof(value):
    return len(json.dumps(value,ensure_ascii=False).encode("utf-8"))


def _span(node):
    return node.lineno, getattr(node,"end_lineno",None) or node.lineno


def _same_import(a,b):
    if (type(a) is not type(b) or not isinstance(a,(ast.Import,ast.ImportFrom))
            or any(t.name=="*" for t in a.names)):
        return False
    if isinstance(a,ast.ImportFrom) and (a.module=="__future__" or (a.level,a.module)!=(b.level,b.module)):
        return False
    return (len(a.names)==len(b.names) and
            all((s.name,s.asname)==(t.name,t.asname) for s,t in zip(a.names,b.names)))


def _shadowed(n):
    if isinstance(n,ast.Name):
        return isinstance(n.ctx,(ast.Store,ast.Del)) and n.id=="NotImplementedError"
    if isinstance(n,ast.alias):
        return (n.asname or n.name.split(".")[0])=="NotImplementedError" or n.name=="*"
    if isinstance(n,(ast.ClassDef,ast.FunctionDef,ast.AsyncFunctionDef)):
        return n.name=="NotImplementedError"
    return isinstance(n,ast.arg) and n.arg=="NotImplementedError"


def _stub(fn):
    if fn.name.startswith(("_","test_")) or fn.decorator_list:
        return None
    body=fn.body
    if body and isinstance(body[0],ast.Expr) and isinstance(body[0].value,ast.Constant) and isinstance(body[0].value.value,str):
        body=body[1:]
    if len(body)!=1 or not isinstance(body[0],ast.Raise) or body[0].cause is not None:
        return None
    exc=body[0].exc
    if isinstance(exc,ast.Call):
        exc=exc.func
    return body[0] if isinstance(exc,ast.Name) and exc.id=="NotImplementedError" else None


def _sites(tree,path,budget):
    funcs=(ast.FunctionDef,ast.AsyncFunctionDef)
    nodes=0
    shadow=False
    out=[]
    def record(rule,*positions):
        if len(out)>=MAX_SITES:
            raise ValueError("Слишком много совпадений; выберите подпапку.")
        out.append((rule,tuple(_span(n) for n in positions)))
    for n in ast.walk(tree):
        nodes+=1
        if nodes>MAX_FILE_NODES or nodes>budget:
            raise ValueError("Слишком большой AST; выберите подпапку.")
        shadow=shadow or _shadowed(n)
        if isinstance(n,funcs):
            for default in (*n.args.defaults,*n.args.kw_defaults):
                if isinstance(default,(ast.List,ast.Dict,ast.Set)):
                    record("python.mutable_default_literal",default)
        if isinstance(n,(*funcs,ast.Module)):
            for a,b in zip(n.body,n.body[1:]):
                if _same_import(a,b):
                    record("python.adjacent_duplicate_import",a,b)
    parts=PurePosixPath(path).parts
    fixture=any(p.casefold() in ("tests","test","fixtures","examples") for p in parts[:-1])
    if not shadow and not fixture and not parts[-1].startswith("test_") and not parts[-1].endswith("_test.py"):
        for n in tree.body:
            if isinstance(n,funcs) and (where:=_stub(n)) is not None:
                record("python.public_not_implemented_stub",where)
    return out,nodes


def _make(rule,path,sha,spans):
    evidence=[{"path":path,"line":line,"end_line":end,"sha256":sha}
              for line,end in dict.fromkeys(spans)]
    card={"rule":rule, **RULES[rule],"affected_files":[path],"evidence":evidence}
    return {"id":card_id(card),**card}


def scan(root,query=""):
    """Inspect all eligible project .py files. A safe optional hint is deliberately not stored."""
    if type(query) is not str or len(query)>300 or cm.sensitive_text(query):
        raise ValueError("Некорректная или потенциально конфиденциальная подсказка.")
    try:
        base=cm._anchor(root)
        inventory,by_category,unique=[],defaultdict(list),set()
        python=parsed=errors=total_nodes=0
        for path,sha,text in cm._documents(base):
            if cm.sensitive_text(path):
                continue
            inventory.append((path,sha))
            if not path.casefold().endswith(".py"):
                continue
            python+=1
            try:
                tree=ast.parse(text)
            except (SyntaxError,ValueError,RecursionError):
                errors+=1
                continue
            sites,amount=_sites(tree,path,MAX_AST_NODES-total_nodes)
            total_nodes+=amount
            parsed+=1
            for rule,spans in sites:
                site=(path,spans,rule,sha)
                if site not in unique:
                    if len(unique)>=MAX_SITES:
                        raise ValueError("Слишком много совпадений; выберите подпапку.")
                    unique.add(site)
                    by_category[RULES[rule]["category"]].append(site)
        # Round-robin across real observations so a large class of low-value
        # duplicates cannot starve the other categories. Never invent filler.
        queues=[deque(sorted(by_category[c])) for c in CATEGORIES]
        cards=[]
        size=2048  # bounded constant envelope (final full check below)
        while len(cards)<MAX_CARDS and any(queues):
            before=len(cards)
            for queue in queues:
                if not queue or len(cards)>=MAX_CARDS:
                    continue
                path,spans,rule,sha=queue.popleft()
                card=_make(rule,path,sha,spans)
                cost=_sizeof(card)+2
                if size+cost<=MAX_REPORT_BYTES:
                    cards.append(card)
                    size+=cost
            if len(cards)==before:
                break
        metrics={"files":len(inventory),"python_files":python,"files_parsed":parsed,"parse_errors":errors,
                 "rules_checked":len(RULES),"matches":len(unique),"cards":len(cards),"omitted":len(unique)-len(cards)}
        metrics.update({c+"_cards":sum(card["category"]==c for card in cards) for c in CATEGORIES})
        report={"version":VERSION,"method":METHOD,"model":"","cards":cards,"metrics":metrics,
                "inventory_hash":digest([os.path.normcase(str(base)),sorted(inventory)]),
                "input_tokens":0,"output_tokens":0}
        report["report_hash"]=report_digest(report)
        if _sizeof(report)>MAX_REPORT_BYTES:
            raise ValueError("Отчёт слишком велик; выберите подпапку.")
        return report
    except (OSError,UnicodeError,RecursionError):
        raise ValueError("Не удалось безопасно проверить исходники.") from None


def verify_report(root,report):
    """Only deterministic reports: recompute the full report including missing findings."""
    try:
        keys={"version","method","model","cards","metrics","inventory_hash","input_tokens","output_tokens","report_hash"}
        if (type(report) is not dict or set(report)!=keys or report["version"]!=VERSION or report["method"]!=METHOD
                or type(report["cards"]) is not list or len(report["cards"])>MAX_CARDS
                or type(report["report_hash"]) is not str or len(report["report_hash"])!=64
                or _sizeof(report)>MAX_REPORT_BYTES):
            return False
        return (report["report_hash"]==report_digest({k:v for k,v in report.items() if k!="report_hash"})
                and report["report_hash"]==scan(root)["report_hash"])
    except (OSError,UnicodeError,TypeError,KeyError,ValueError,RecursionError):
        return False
