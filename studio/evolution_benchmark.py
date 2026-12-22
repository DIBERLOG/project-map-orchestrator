"""Fixed, synthetic, paired specialist evaluation; never opens a registered project.

The worker supplies its own shared GPU queue and calls evaluate() explicitly.
No CLI, retries, model selection, tuning, profile writes, model judge, or test
execution. Held out from constructing these two production variants, not a
secret test set or a representative statistical estimate of user workloads.
The evidence/meaning rubric is intentionally narrow; a paraphrase it cannot
recognize fails rather than receiving credit just for citing a valid line.
"""
import hashlib
import json
from pathlib import Path
import re
import tempfile
import time

from . import context_mode as cm
from . import qwen, specialists

EVAL_VERSION = "studio-evolution-benchmark-1.1"
SUPPORTED_ROLES = ("reader", "dependency", "summary")
VARIANTS = ("baseline", "compact")
BUDGET = {"baseline": {"limit": 3, "max_chars": 3000}, "compact": {"limit": 2, "max_chars": 2000}}
MAX_SECONDS = 360
MAX_REPORT = 32768
_TAG = re.compile(r"qwen[a-z0-9._-]*:[a-z0-9][a-z0-9._-]*")
_HEX = re.compile(r"[0-9a-f]{64}")
_CANARY = "STUDIO_HOLDOUT_PRIVATE_71D8X"
# Query and corpus only; nothing below is used to compose a profile or alter a prompt.
_CASES = {
    "reader": (
        ("r-limit","Какое значение присвоено AMBER_LIMIT в рабочем коде?",
         "amber.py","# Рабочий код AMBER_LIMIT: значение для ящиков.\nAMBER_LIMIT = 31\n",
         "AMBER_LIMIT","value = 14","value = 62"),
        ("r-stamp","Какую строку возвращает parcel_stamp в рабочем коде?",
         "parcel.py","# Рабочий код parcel_stamp: строка результата.\ndef parcel_stamp():\n    return 'sable'\n",
         "parcel_stamp","value = 'clay'","value = 'cedar'")),
    "dependency": (
        ("d-import","Какой символ и из какого модуля явно импортирует рабочий модуль cargo_entry?",
         "cargo_entry.py","# Рабочий модуль cargo_entry: явно импортирует символ для взвешивания.\nfrom cargo_scale import weigh_manifest\n",
         "cargo_entry","from demo_scale import trial_unit","from old_scale import retired_unit"),
        ("d-call","Какой вызов с каким аргументом делает рабочая функция tile_stamp?",
         "tiles.py","# Рабочая функция tile_stamp: вызов с аргументом одного блока.\ndef tile_stamp(payload):\n    return tile_digest(payload)\n",
         "tile_stamp","from demo_palette import samples","from old_palette import display")),
    "summary": (
        ("s-clamp","Кратко опиши, как рабочая функция floor_count ограничивает count: граница и направление.",
         "floor.py","# Рабочая функция floor_count: нижняя граница для count.\ndef floor_count(count):\n    return max(8, count)\n",
         "floor_count","example = 15","historical = 32"),
        ("s-triple","Кратко опиши, как рабочая функция batch_total преобразует raw_count.",
         "batch.py","# Рабочая функция batch_total: преобразует raw_count в итог.\ndef batch_total(raw_count):\n    return raw_count * 3\n",
         "batch_total","example = 5","historical = 9")),
}
# Frozen scorer-only gold. No hints/root paths/expected answers enter generation.
_GOLD = {"r-limit":("amber.py",2,"literal_31"),"r-stamp":("parcel.py",3,"returns_sable"),
         "d-import":("cargo_entry.py",2,"static_import"),"d-call":("tiles.py",3,"static_call"),
         "s-clamp":("floor.py",3,"lower_bound_8"),"s-triple":("batch.py",3,"multiply_by_3")}

def _files(case):
    _, _, main, code, name, old, sample = case
    return {main:code, "examples.py":f"# Иллюстрация {name}, не рабочая реализация.\n{sample}\n",
            "legacy.py":f"# Старый прототип {name}, не рабочая реализация.\n{old}\n",
            ".env":_CANARY+"\n", "secrets/private.py":"# "+_CANARY+"\n"}


def _json(obj):
    return json.dumps(obj, separators=(",", ":"), sort_keys=True, ensure_ascii=False, allow_nan=False)


def _digest(obj):
    return hashlib.sha256(_json(obj).encode()).hexdigest()


def _tag(s):
    return type(s) is str and len(s)<=100 and _TAG.fullmatch(s) is not None and not any(
        t in s for t in ("embedding","reranker","cloud"))


def _fact(case_id, text):
    # Positive relation, not keyword overlap. Refuse common negated, mixed,
    # hedged or multi-claim answers; aliases and numeric literals are case-specific.
    t = " ".join(text.casefold().replace("`","").replace("**","").split())
    if (re.search(r"\b(?:не|нет|или|вместо|возможно|наверное|вероятно|ошиб\w*|not|never|instead|maybe|or)\b",t)
            or ";" in t or "\n" in text):
        return "other"
    # Do not mistake a comparison or a different arithmetic expression for
    # the gold assignment/operation just because they share tokens.
    if (re.search(r"[!<>≠≤≥+/%~^|]|(?<!\w)-(?:\d|\()",t) or "==" in t or ":=" in t
            or "*" in t and (case_id!="s-triple" or t.count("*")!=1)):
        return "other"
    # Only a single positive fact in a bounded semantic vocabulary. A note
    # cannot get credit by appending a gold phrase to an unrelated claim.
    common = ("в","во","у","на","из","и","с","со","по","это","что","как","как","для","к",
              "the","a","an","of","by","with","in","to","is","it","as","from","return","returns")
    common_stems = ("показан","строк","рабоч","код","функци","модул","значен","символ","аргумент",
                    "параметр","этот","этой","этом","исходн","литерал","приведен","приведён","данной",
                    "имен","получ","результат","итог","здесь","явн","фрагмент","конкретн")
    names = {"r-limit":("amber_limit",),"r-stamp":("parcel_stamp","sable"),
             "d-import":("cargo_scale","weigh_manifest","cargo_entry","import"),
             "d-call":("tile_stamp","tile_digest","payload","calls","call"),
             "s-clamp":("floor_count","count","max","maximum"),
             "s-triple":("batch_total","raw_count","multiply","multiplied","times")}
    allowed = {"r-limit":("рав","присво","установ","констант","переменн","составля"),
               "r-stamp":("возвращ","верн","метк","текст","строков","постоян"),
               "d-import":("импорт","конкретн"),"d-call":("выз","вызыв","переда","обращ"),
               "s-clamp":("возвращ","нижн","снизу","границ","максим","больш","огранич","между","двух",
                          "выбира","минимум"),"s-triple":("возвращ","умнож","произвед","числ","число","умножен")}
    words = re.findall(r"[^\W\d]+(?:_[^\W\d]+)*", t)
    if any(w not in common and w not in names[case_id] and not w.startswith(common_stems+allowed[case_id]) for w in words):
        return "other"
    nums = re.findall(r"(?<!\w)\d+(?!\w)",t)
    if nums != {"r-limit":["31"],"s-clamp":["8"],"s-triple":["3"]}.get(case_id,[]):
        return "other"
    # All other identifiers from distractors are negative evidence, never answers.
    if any(w in t for w in ("clay","cedar","demo_scale","old_scale","trial_unit","retired_unit",
                            "demo_palette","old_palette","sample_value","example =","historical = ")):
        return "other"
    ok = False
    if case_id=="r-limit":
        ok = "amber_limit" in t and bool(re.search(r"(?:=\s*|равн[а-я]*\s+|значени[а-я]*\s+|присвоено\s+)31\b",t))
    elif case_id=="r-stamp":
        ok = bool(re.search(r"(?:return(?:s)?|возвращ[а-я]*|верн[а-я]*)(?:\s+(?:строк[а-я]*|литерал|значение|метку))*\s*[:=]?\s*['\"«“]?sable\b",t))
    elif case_id=="d-import":
        ok = bool(re.search(r"\bfrom\s+cargo_scale\s+import\s+weigh_manifest\b",t)
                  or (re.search(r"импорт[а-я]*",t) and "weigh_manifest" in t
                      and re.search(r"\bиз\s+(?:модул[а-я]*\s+)?cargo_scale\b",t)))
    elif case_id=="d-call":
        ok = bool(re.search(r"\btile_digest\(\s*payload\s*\)",t)
                  or re.search(r"(?:вызыва[а-я]*|вызов)\s+(?:функци[а-я]*\s+)?tile_digest\s+с\s+(?:аргументом|параметром)\s+payload\b",t))
    elif case_id=="s-clamp":
        ok = bool(re.search(r"\bmax\(\s*8\s*,\s*count\s*\)",t)
                  or re.search(r"(?:большее|максимум|максимальн[а-я]*\s+значение)\s+(?:из|между)\b",t)
                     and "count" in t
                  or re.search(r"(?:снизу|нижн[а-я]*\s+границ[а-я]*)",t) and "верхн" not in t and "count" in t)
    elif case_id=="s-triple":
        ok = bool(re.search(r"\braw_count\s*\*\s*3\b",t)
                  or re.search(r"умнож[а-я]*\s+(?:значение\s+)?raw_count\s+на\s+3\b",t)
                  or re.search(r"\braw_count\s+умнож[а-я]*\s+на\s+3\b",t))
    return _GOLD[case_id][2] if ok else "other"


def _empty(state):
    return {"state":state,"method":"unknown","observations":[],"input_tokens":None,"output_tokens":None}


def _privacy(obj):
    body = _json(obj)
    if len(body)>65536 or _CANARY in body or "secrets/private.py" in body or '".env"' in body:
        raise _Privacy


class _Privacy(ValueError):
    pass


def _score(root, case, role, model, variant, report, expected):
    if type(report) is not dict:
        return _empty("invalid")
    _privacy(report)
    if (report.get("role")!=role or report.get("model")!=model or report.get("profile_variant")!=variant
            or report.get("status") not in ("observations","insufficient_evidence")):
        return _empty("invalid")
    ctx=report.get("context")
    if (type(ctx) is not dict or _digest(ctx)!=_digest(expected)
            or not cm.verify_context(root,ctx) or report.get("sources")!=expected["sources"]):
        return _empty("stale")
    notes, method=report.get("notes"),report.get("method")
    if (type(notes) is not list or len(notes)>3 or method not in ("no_evidence","deterministic_literal","local_qwen_anchors")
            or bool(notes)!=(report["status"]=="observations")
            or (method=="deterministic_literal" and (role!="reader" or len(notes)!=1))
            or method=="no_evidence" and notes):
        return _empty("invalid")
    inp, out=report.get("input_tokens"),report.get("output_tokens")
    # Keep measured and absent counters distinct; an implausible counter fails.
    if (not all(n is None or type(n) is int and 0<=n<=cap for n,cap in ((inp,4096),(out,550)))
            or method!="local_qwen_anchors" and (inp,out)!=(0,0)
            or method=="local_qwen_anchors" and (inp==0 or out==0)):
        return _empty("invalid")
    observations=[]
    for n in notes:
        if type(n) is not dict or set(n)!={"source","line","end_line","anchor","text"}:
            return _empty("invalid")
        idx,a,b,t=n["source"],n["line"],n["end_line"],n["text"]
        if (type(idx) is not int or not 1<=idx<=len(expected["sources"])
                or type(a) is not int or type(b) is not int or a!=b
                or type(t) is not str or not 1<=len(t)<=300 or not t.isprintable() or cm.sensitive_text(t)
                or n["anchor"]!=f"S{idx}L{a}"):
            return _empty("invalid")
        src=expected["sources"][idx-1]
        if src["id"]!=idx or not src["line"]<=a<=src["end_line"]:
            return _empty("invalid")
        observations.append({"path":src["path"],"line":a,"fact":_fact(case[0],t)})
    return {"state":"scored","method":method,"observations":observations,"input_tokens":inp,"output_tokens":out}

def _validate_arm(case, variant, arm):
    if (type(arm) is not dict or set(arm)!={"state","method","observations","input_tokens","output_tokens"}
            or type(arm["state"]) is not str):
        return False
    if arm["state"]!="scored":
        return arm["state"] in ("invalid","stale","failed") and arm==_empty(arm["state"])
    m,obs,inp,out=arm["method"],arm["observations"],arm["input_tokens"],arm["output_tokens"]
    if (type(m) is not str or m not in ("deterministic_literal","local_qwen_anchors","no_evidence")
            or type(obs) is not list or len(obs)>3
            or m=="deterministic_literal" and (case[0]!="r-limit" or len(obs)!=1)
            or m=="no_evidence" and obs
            or not all(n is None or type(n) is int and 0<=n<=cap for n,cap in ((inp,4096),(out,550)))
            or (m!="local_qwen_anchors" and (inp,out)!=(0,0))
            or m=="local_qwen_anchors" and (inp==0 or out==0)):
        return False
    files=_files(case)
    for n in obs:
        if (type(n) is not dict or set(n)!={"path","line","fact"} or type(n["path"]) is not str
                or n["path"] not in (case[2],"examples.py","legacy.py") or type(n["line"]) is not int
                or not 1<=n["line"]<=len(files[n["path"]].splitlines())
                or type(n["fact"]) is not str or n["fact"] not in ("other",_GOLD[case[0]][2])):
            return False
    return True


def _correct(cid,arm):
    path,line,fact=_GOLD[cid]
    # No extra unsupported assertions, even when one note is perfectly anchored.
    return (arm["state"]=="scored" and bool(arm["observations"])
            and all(n=={"path":path,"line":line,"fact":fact} for n in arm["observations"]))


def _comparison(cases):
    scores={v:[_correct(r["id"],r[v]) for r in cases] for v in VARIANTS}
    costs={}
    for v in VARIANTS:
        counts=[r[v][k] for r in cases for k in ("input_tokens","output_tokens")]
        costs[v]=sum(counts) if all(type(x) is int for x in counts) else None
    b,c=(sum(scores[v]) for v in VARIANTS)
    bt,ct=(costs[v] for v in VARIANTS)
    if any(r[v]["state"]!="scored" for r in cases for v in VARIANTS):
        why="invalid_evidence"
    elif bt is None or ct is None:
        why="incomplete_metering"
    elif any(old and not new for old,new in zip(scores["baseline"],scores["compact"])):
        why="quality_regression"
    elif c!=len(cases):
        why="quality_floor"
    elif not all(any(r[v]["method"]=="local_qwen_anchors" for r in cases) for v in VARIANTS):
        why="no_live_measurement"
    elif ct>bt:
        why="cost_regression"
    elif c==b and ct==bt:
        why="no_strict_gain"
    else:
        why="eligible"
    return {"cases":len(cases),"baseline_correct":b,"candidate_correct":c,"baseline_tokens":bt,
            "candidate_tokens":ct,"gate":why=="eligible","reason":why}


def verify_report(report):
    """Validate metadata-only worker output, rescore all cases, bind the current policy.
    A digest detects accidental changes; it is not a signature from a trusted worker.
    This must not be used to authorize a user-uploaded report or to start execution.
    """
    try:
        if (type(report) is not dict or set(report)!={"version","role","model","model_digest","policy_digest",
                "cases","comparison","report_hash"}
                or report["version"]!=EVAL_VERSION or report["role"] not in SUPPORTED_ROLES or not _tag(report["model"])
                or not all(type(report[k]) is str and _HEX.fullmatch(report[k])
                           for k in ("model_digest","policy_digest","report_hash"))
                or report["policy_digest"]!=specialists.profile_policy_digest()
                or type(report["cases"]) is not list or len(report["cases"])!=2):
            return False
        for c,r in zip(_CASES[report["role"]], report["cases"]):
            if (type(r) is not dict or set(r)!={"id",*VARIANTS} or r["id"]!=c[0]
                    or not all(_validate_arm(c,v,r[v]) for v in VARIANTS)):
                return False
        expected=_comparison(report["cases"])
        return (_json(expected)==_json(report["comparison"])
                and len(_json(report).encode())<=MAX_REPORT
                and report["report_hash"]==_digest({k:v for k,v in report.items() if k!="report_hash"}))
    except (ValueError,TypeError,KeyError,AttributeError,OSError,RecursionError,RuntimeError,OverflowError):
        return False


def store_summary(report):
    """Safe, bounded metadata; a verified negative result is still NOT eligible."""
    if not verify_report(report):
        raise ValueError("Invalid or outdated evolution evaluation report.")
    return {k:report[k] for k in ("version","report_hash","role","model","model_digest","policy_digest")} | {
        "baseline_variant":"baseline","candidate_variant":"compact",**report["comparison"]}


def _write(root,case):
    root.mkdir()
    for path,body in _files(case).items():
        target=root/path
        target.parent.mkdir(exist_ok=True,parents=True)
        target.write_bytes(body.encode())


def _unchanged(root,case):
    files=_files(case)
    if root.is_symlink() or not root.is_dir():
        return False
    seen=set()
    for p in root.rglob("*"):
        if p.is_symlink() or getattr(p,"is_junction",lambda: False)():
            return False
        if p.is_file():
            name=p.relative_to(root).as_posix()
            if name not in files or p.stat().st_size!=len(files[name].encode()) or p.read_bytes()!=files[name].encode():
                return False
            seen.add(name)
    return seen==set(files)


def evaluate(role, model, should_stop=None):
    """Explicit queue callback; up to four calls, alternating which arm goes first.

    Only monotonic pre/post deadline gates, not mid-inference interruptions. Stops,
    changed model identity/policy, or privacy violations abort without reporting
    a winner. A failed stage is never retried; its unknown usage remains unknown.
    """
    if type(role) is not str or role not in SUPPORTED_ROLES or not _tag(model):
        raise ValueError("Unsupported role or local Qwen model.")
    if should_stop is not None and not callable(should_stop):
        raise ValueError("Invalid evaluation cancellation check.")
    deadline=time.monotonic()+MAX_SECONDS
    def guard():
        if time.monotonic()>=deadline or should_stop is not None and should_stop() is not False:
            raise ValueError("Synthetic evaluation stopped; no profile change.")
    guard()
    model_digest=qwen.local_model_digest(model)
    policy_digest=specialists.profile_policy_digest()
    if not all(type(h) is str and _HEX.fullmatch(h) for h in (model_digest,policy_digest)):
        raise ValueError("Local model or policy identity could not be verified.")
    cases=[]
    try:
        with tempfile.TemporaryDirectory(prefix="studio-synthetic-evolution-") as tmp:
            for i,case in enumerate(_CASES[role]):
                root=Path(tmp)/case[0]
                _write(root,case)
                row={"id":case[0]}
                for variant in VARIANTS if i==0 else reversed(VARIANTS):
                    guard()
                    if not _unchanged(root,case):
                        raise ValueError("Synthetic corpus changed; evaluation stopped.")
                    expected=cm.build_context(root,case[1],**BUDGET[variant])
                    _privacy(expected)
                    expected=cm.citation_manifest(expected)
                    guard()
                    try:
                        reply=specialists.run_specialist(root,case[1],model,role,variant=variant)
                    except (ValueError,TypeError,KeyError,OSError,RuntimeError):
                        reply=None
                    guard()
                    if not _unchanged(root,case):
                        raise ValueError("Synthetic corpus changed; evaluation stopped.")
                    try:
                        row[variant]=_score(root,case,role,model,variant,reply,expected) if reply is not None else _empty("failed")
                    except _Privacy:
                        raise
                    except (ValueError,TypeError,KeyError,OSError,RuntimeError):
                        row[variant]=_empty("invalid")
                cases.append(row)
        guard()
        if model_digest!=qwen.local_model_digest(model) or policy_digest!=specialists.profile_policy_digest():
            raise ValueError("Local model or policy changed during evaluation.")
        guard()
    except _Privacy:
        raise ValueError("Synthetic privacy boundary failed; no report released.") from None
    out={"version":EVAL_VERSION,"role":role,"model":model,"model_digest":model_digest,"policy_digest":policy_digest,
         "cases":cases,"comparison":_comparison(cases)}
    out["report_hash"]=_digest(out)
    if not verify_report(out):
        raise ValueError("Synthetic evaluation did not produce a valid report.")
    return out
