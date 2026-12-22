"""Read-only, folder-scoped telemetry. Never return prompts, excerpts, notes, paths or errors.

The window describes retained router runs, not account billing. Only recorded
provider counters (or known in-Studio non-model actions) count; null is unknown.
"""
from collections import defaultdict
from contextlib import closing
from datetime import datetime
import json
import os
from pathlib import Path
import re
import sqlite3
import stat

from .context_mode import VERSION as CONTEXT_VERSION


WINDOW = 50
COUNTERS = ("input_tokens", "output_tokens", "total_tokens", "external_calls")
MAX_INT = 2**53 - 1
ROLES = {"audit","reader","dependency","summary","classifier","diff","test","memory","semantic_context","recommendation_ai","recommendations","evolution"}
STATES = {"planned","running","queued","result_ready","failed","interrupted","handoff_ready","blocked","cancelled"}
PROVIDERS = {"deterministic","qwen","deepseek","codex","embedding","none"}
REPORT_DIR = Path(__file__).resolve().parents[1] / "outputs" / "studio-baselines"
REPORT_NAME = re.compile(r"context-abc-(?:real(?:-v[1-9][0-9]?)?|cpu(?:-v[1-9][0-9]?)?)-([0-9]{8}-[0-9]{6}Z)\.json")


def _n(v):
    return v if type(v) is int and 0 <= v <= MAX_INT else None


def _model(v, provider):
    if provider in ("deterministic","codex","none"):
        return "none"
    if provider == "embedding":
        return "embeddinggemma:latest" if v == "embeddinggemma:latest" else "unknown"
    if type(v) is str and provider == "qwen" and len(v) <= 120 and re.fullmatch(
            r"qwen[a-z0-9._-]{0,40}:[a-z0-9][a-z0-9._-]{0,65}", v
            ) and not any(x in v for x in ("cloud","secret","password","api_key","token")):
        return v
    if provider == "deepseek" and v in ("deepseek-flash","deepseek-chat","deepseek-reasoner"):
        return v
    return "unknown"


def _int(jsoncol, path, name):
    return (f"CASE WHEN json_type({jsoncol},'$.{path}')='integer' THEN "
            f"json_extract({jsoncol},'$.{path}') END AS {name}")


def _small(jsoncol, path, name):
    return (f"CASE WHEN json_type({jsoncol},'$.{path}')='text' AND "
            f"length(json_extract({jsoncol},'$.{path}'))<=160 THEN "
            f"json_extract({jsoncol},'$.{path}') END AS {name}")


def _valid(col, limit):
    return f"CASE WHEN length({col})<={limit} AND json_valid({col}) THEN {col} ELSE '{{}}' END"


def _query(db, folder):
    tables = {r[0] for r in db.execute("SELECT name FROM pragma_table_list WHERE schema='main' AND type='table' "
                                       "AND name IN ('folders','studio_router_runs','studio_audit_jobs')")}
    if "folders" not in tables or not db.execute("SELECT 1 FROM folders WHERE id=?", (folder,)).fetchone():
        raise ValueError("Выберите зарегистрированный проект Studio.")
    if "studio_router_runs" not in tables:
        return []
    jobtable = "studio_audit_jobs" in tables
    hasrole = jobtable and any(r[1] == "role" for r in db.execute("PRAGMA table_info(studio_audit_jobs)"))
    join = ("LEFT JOIN studio_audit_jobs j ON j.folder=r.folder AND j.id=r.job_id" if jobtable else "")
    j = lambda field: f"j.{field}" if jobtable else "NULL"
    role = ("j.role" if hasrole else "'audit'") if jobtable else "NULL"
    # JSON is parsed inside SQLite for only the selected run IDs. No raw JSON,
    # query, source or arbitrary provider result crosses the Python boundary.
    fields = ["id","state","job_id","joined","jobstate","role","attempts","jobmodel",
              _small("p","provider","provider"), _small("p","action","action"),
              _small("p","kind","kind"), _small("p","model","planmodel")]
    for col, prefix, keys in (("u","u",COUNTERS),("jr","j",COUNTERS[:3])):
        fields.extend(_int(col, key, prefix + "_" + key) for key in keys)
    for col, base, label in (("rr","", "r"),("jr","context.","j")):
        for path, key in (("metrics.source_chars","source_chars"),("metrics.packed_chars","packed_chars"),
                          ("budget.max_chars","max_chars"),("budget.limit","lim")):
            fields.append(_int(col, base + path, label + "_" + key))
        fields.extend(_small(col, base + key, label + "_" + key) for key in ("version","source_hash","inventory_hash"))
        fields.append(_small(col, base + "metrics.method", label + "_method"))
    return db.execute(f"""
        WITH picked AS MATERIALIZED (
          SELECT id FROM studio_router_runs WHERE folder=? ORDER BY id DESC LIMIT ?
        ), vals AS MATERIALIZED (
          SELECT r.id,r.state,r.job_id,{j('id')} AS joined,{j('state')} AS jobstate,
                 CASE WHEN length({role})<=20 THEN {role} END AS role,
                 {j('attempts')} AS attempts,
                 CASE WHEN length({j('model')})<=120 THEN {j('model')} END AS jobmodel,
                 {_valid('r.plan', 16384)} AS p,{_valid('r.usage', 1024)} AS u,
                 {_valid('r.result', 524288)} AS rr,{_valid(j('result'), 524288)} AS jr
          FROM picked i JOIN studio_router_runs r ON r.id=i.id AND r.folder=? {join}
        ) SELECT {','.join(fields)} FROM vals ORDER BY id DESC
        """, (folder, WINDOW+1, folder)).fetchall()


def _context(row, prefix):
    v = lambda key: row[prefix + "_" + key]
    if v("version") != CONTEXT_VERSION or not all(type(v(k)) is str and
            re.fullmatch(r"[a-f0-9]{64}",v(k)) for k in ("source_hash","inventory_hash")):
        return None
    vals = {k:_n(v(k)) for k in ("source_chars","packed_chars","max_chars")}
    limit = _n(v("lim"))
    if (None in vals.values() or limit is None or not 1 <= limit <= 24 or
            not 1 <= vals["max_chars"] <= 24000 or vals["packed_chars"] > min(vals["source_chars"], vals["max_chars"])):
        return None
    return vals


def _public(r):
    provider = r["provider"] if r["provider"] in PROVIDERS else "unknown"
    job = provider in ("qwen","embedding") and r["job_id"] is not None
    linked = job and r["joined"] is not None
    state = r["jobstate"] if linked else r["state"]
    state = state if state in STATES else "unknown"
    kindrole = r["kind"][11:] if type(r["kind"]) is str and r["kind"].startswith("specialist_") else None
    inferred_role = kindrole if kindrole in ROLES else (r["action"] if r["action"] in ("audit","recommendations") else "none")
    role = (r["role"] if r["role"] in ROLES else "unknown") if linked else inferred_role
    model = _model(r["jobmodel"] if linked else r["planmodel"], provider)
    # The queue is authoritative. Never add duplicate cached journal counters or
    # reuse a prior attempt's usage while the current local job is pending.
    if job:
        numbers = {k:(_n(r["j_"+k]) if linked and state == "result_ready" else None) for k in COUNTERS[:3]}
    else:
        numbers = {k:_n(r["u_"+k]) for k in COUNTERS[:3]}
    if provider == "embedding" and linked and state == "result_ready":
        numbers["output_tokens"] = 0  # Embed returns vectors, not generated text.
    given_total = numbers["total_tokens"] is not None
    ctx = None
    if state == "result_ready":
        if linked and role in ROLES - {"audit"}:
            ctx = _context(r,"j")
        elif provider == "deterministic" and r["action"] == "context":
            ctx = _context(r,"r")
    nonmodel = ((provider == "codex" and state == "handoff_ready" and r["action"] == "handoff") or
                (provider == "deterministic" and state == "result_ready" and
                 (r["action"] in ("search","architecture") or
                  (r["action"] == "context" and ctx is not None and r["r_method"] in ("fts5","keyword")))))
    if nonmodel:
        # Exact zero follows from the known execution path, not estimated model usage.
        numbers = dict.fromkeys(COUNTERS[:3],0)
        basis = "no_model_in_studio"
    else:
        if not given_total and numbers["input_tokens"] is not None and numbers["output_tokens"] is not None:
            numbers["total_tokens"] = _n(numbers["input_tokens"] + numbers["output_tokens"])
        basis = ("reported" if given_total else "input_plus_output" if numbers["total_tokens"] is not None
                 else "partial_or_unknown")
    numbers["external_calls"] = (0 if provider in ("qwen","embedding","deterministic","codex","none")
                                 else _n(r["u_external_calls"]))
    return {"id":r["id"], "provider":provider, "model":model, "role":role, "state":state,
            **numbers, "total_basis":basis, "context":ctx,
            "prior_attempts_without_counters":max(0, (_n(r["attempts"]) or 0)-1) if linked else 0}


def _metrics(rows):
    out = {}
    for key in COUNTERS:
        values = [r[key] for r in rows if r[key] is not None]
        out[key] = {"sum":_n(sum(values)) if values else None, "known":len(values),
                    "unknown":len(rows)-len(values)}
    return out


def _groups(rows, key):
    groups = defaultdict(list)
    for row in rows:
        groups[row[key]].append(row)
    return [{"name":name,"runs":len(group),"metrics":_metrics(group)}
            for name,group in sorted(groups.items(), key=lambda it:(-len(it[1]),it[0]))]


def usage_summary(workspace, folder):
    """Read the latest 50 router records for one registered folder. No refresh/writes."""
    if type(folder) is not int or not 1 <= folder < 2**63:
        raise ValueError("Некорректный идентификатор проекта.")
    try:
        path = Path(getattr(workspace, "path", workspace))
        if not path.is_absolute() or str(path).startswith(("\\\\","//")) or path.is_symlink() or not path.is_file():
            raise ValueError("Рабочая база Studio недоступна.")
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA query_only=ON")
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("PRAGMA temp_store=MEMORY")
            db.execute("BEGIN")
            records = _query(db,folder)
    except (OSError, sqlite3.Error):
        raise ValueError("Рабочая база Studio недоступна или несовместима.") from None
    rows = [_public(r) for r in records[:WINDOW]]
    packs = [r["context"] for r in rows if r["context"] is not None]
    context = {k:_n(sum(x[k] for x in packs)) if packs else None
               for k in ("source_chars","packed_chars","max_chars")}
    return {"window":{"limit":WINDOW,"runs":len(rows),"has_more":len(records)>WINDOW},
            "metrics":_metrics(rows),"context":{"packs":len(packs),**context},
            "by_provider":_groups(rows,"provider"),"by_model":_groups(rows,"model"),"by_role":_groups(rows,"role"),
            "prior_attempts_without_counters":sum(r["prior_attempts_without_counters"] for r in rows),
            "recent":rows}


def _benchmark_numbers(data, stamp):
    fixtures = {("studio-context-abc-v1",2), ("studio-context-abc-v2-explicit-lines",2),
                ("studio-context-abc-v3-anchor-selection",3)}
    if (type(data) is not dict or type(data.get("report_version")) is not int or
            (data.get("fixture_version"), data["report_version"]) not in fixtures):
        return None
    status, mode = data.get("evaluation_status"), data.get("mode")
    totals, comparison = data.get("totals"), data.get("comparison")
    if (status not in ("complete","partial") or mode not in ("local_ollama","deterministic_fixture")
            or type(totals) is not dict or set(totals) != {"A","B","C"} or type(comparison) is not dict):
        return None
    arms = {}
    counts = ("tasks","passed","completed","blocked","failed")
    for arm in ("A","B","C"):
        row = totals[arm]
        if type(row) is not dict or any(_n(row.get(k)) is None for k in counts):
            return None
        if not (1 <= row["tasks"] <= 100 and row["passed"] <= row["completed"]
                and row["completed"]+row["blocked"]+row["failed"] == row["tasks"]):
            return None
        arms[arm] = {k:row[k] for k in counts}
        arms[arm].update({k:_n(row.get(k)) for k in ("total_observed_tokens","review_input_chars")})
        if mode != "local_ollama":
            arms[arm]["total_observed_tokens"] = None
    if len({r["tasks"] for r in arms.values()}) != 1:
        return None
    gate = (comparison.get("strict_fixture_quality_and_metering_gate") is True
            and mode == "local_ollama" and status == "complete"
            and all(row["completed"] == row["tasks"] for row in arms.values())
            and all(arms[k]["passed"] == arms[k]["tasks"] for k in ("A","C"))
            and all(arms[k]["total_observed_tokens"] is not None for k in ("A","C")))
    delta = comparison.get("observed_A_minus_C_tokens_on_these_tasks")
    gate = bool(gate and type(delta) is int and
                delta == arms["A"]["total_observed_tokens"] - arms["C"]["total_observed_tokens"])
    # A and B have different quality, even when B/C solve the same fixed
    # tasks equally well. Their pairwise comparison is independent of A/C.
    b, c = arms["B"], arms["C"]
    qb, qc = totals["B"].get("quality"), totals["C"].get("quality")
    bc_gate = (mode == "local_ollama" and status == "complete"
               and all(row["completed"] == row["tasks"] for row in arms.values())
               and b["passed"] == c["passed"] == b["tasks"]
               and type(qb) is list and type(qc) is list and len(qb) == b["tasks"]
               and qb == qc and all(q in ("supported","correct_abstention") for q in qb)
               and b["total_observed_tokens"] is not None and c["total_observed_tokens"] is not None)
    bc_delta = b["total_observed_tokens"] - c["total_observed_tokens"] if bc_gate else None
    if "strict_BC_quality_and_metering_gate" in comparison:
        bc_gate = bc_gate and comparison["strict_BC_quality_and_metering_gate"] is True
    if "observed_B_minus_C_tokens_on_these_tasks" in comparison:
        recorded = comparison["observed_B_minus_C_tokens_on_these_tasks"]
        bc_gate = bc_gate and type(recorded) is int and recorded == bc_delta
    return {"fixture_version":data["fixture_version"],"report_version":data["report_version"],
            "mode":mode,"model":_model(data.get("model"),"qwen") if mode == "local_ollama" else "none",
            "created":stamp,"evaluation_status":status,"arms":arms,"savings_claim":False,
            "strict_fixture_quality_and_metering_gate":gate,
            "observed_A_minus_C_tokens_on_these_tasks":delta if gate else None,
            "strict_BC_quality_and_metering_gate":bool(bc_gate),
            "observed_B_minus_C_tokens_on_these_tasks":bc_delta if bc_gate else None}


def benchmark_summary():
    """Only fixed local synthetic report filenames; no path parameter or raw report strings."""
    root = REPORT_DIR
    try:
        # Never follow a symlink or a Windows reparse point at any path component.
        for part in (*reversed(root.parents), root):
            st = part.lstat()
            if stat.S_ISLNK(st.st_mode) or getattr(st,"st_file_attributes",0) & 0x400:
                return None
        choices = []
        with os.scandir(root) as entries:
            for index, ent in enumerate(entries):
                if index >= 4096:
                    return None
                match = REPORT_NAME.fullmatch(ent.name)
                if match is not None:
                    choices.append((match[1], ent.name))
        for stamp, name in sorted(choices, reverse=True):
            path = root / name
            try:
                st = path.lstat()
                if (not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_size > 250000
                        or getattr(st,"st_file_attributes",0) & 0x400):
                    continue
                fd = os.open(path, os.O_RDONLY | getattr(os,"O_NOFOLLOW",0) | getattr(os,"O_BINARY",0))
                with os.fdopen(fd,"rb") as f:
                    if not os.path.samestat(st,os.fstat(f.fileno())):
                        continue
                    raw = f.read(250001)
                if len(raw) != st.st_size or path.stat().st_mtime_ns != st.st_mtime_ns:
                    continue
                created = datetime.strptime(stamp,"%Y%m%d-%H%M%SZ").strftime("%Y-%m-%dT%H:%M:%SZ")
                safe = _benchmark_numbers(json.loads(raw), created)
                if safe is not None:
                    return safe
            except (OSError,ValueError,TypeError,KeyError,RecursionError):
                continue
    except (OSError,ValueError):
        pass
    return None
