"""Bounded local Goal Engine adapter; the existing Router and audit worker do the work.

A tick claims at most one step, or reconciles one existing reservation. A recovered
reservation is never submitted again. Start/resume authorizes this process only.
Call recover() only after acquiring the primary Studio server bind, before starting
the ordinary queue worker. Pause/cancel can discard a queued/running result but
cannot kill an already-running generation. Steps are read-only, independent
queries ordered by a DAG; one model's output never becomes a later instruction.
"""
from contextlib import closing
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import threading

from . import context_mode
from .router import SPECIALIST_KINDS

DETERMINISTIC = frozenset(("context", "architecture", "recommendations"))
KINDS = DETERMINISTIC | frozenset(SPECIALIST_KINDS) | {"recommendation_ai"}
# Bounds match production Ollama options, NOT measurements. An unknown count must
# charge the full reservation and stop; a provider overrun must not be hidden.
RESERVE = {kind: 0 if kind in DETERMINISTIC else
           4246 if kind == "recommendation_ai" else 4646 for kind in KINDS}
_MODEL = re.compile(r"qwen[a-z0-9._-]*:[a-z0-9][a-z0-9._-]*\Z")
_PLANS = {
    "manual": ("Ручной", "Один поиск доказательств, только по нажатию.", False,
               (("context", "context", ()),)),
    "assisted": ("С помощником", "Сначала источники, затем локальный читатель; каждый шаг вручную.", False,
                 (("context", "context", ()), ("reader", "specialist_reader", ("context",)))),
    "goal": ("По цели", "Собрать источники и карту, затем проверить рекомендации по правилам.", True,
             (("context", "context", ()), ("map", "architecture", ()),
              ("checks", "recommendations", ("context", "map")))),
    "persistent": ("С продолжением", "Сохранить этапы чтения, проверки и резюме; после перезапуска нужна команда продолжить.", True,
                   (("context", "context", ()), ("reader", "specialist_reader", ("context",)),
                    ("checks", "recommendations", ("context",)), ("summary", "specialist_summary", ("reader", "checks")))),
    "audit": ("Аудит", "Сопоставить статические проверки, карту и локальный анализ зависимостей.", True,
              (("map", "architecture", ()), ("checks", "recommendations", ()),
               ("dependency", "specialist_dependency", ("map", "checks")))),
    "economy": ("Экономный", "Источники и статические рекомендации, без вызова модели.", True,
                (("context", "context", ()), ("checks", "recommendations", ("context",)))),
    "local_only": ("Только локально", "Карта, контекст и локальные предложения Qwen; без внешних API.", True,
                   (("map", "architecture", ()), ("context", "context", ()),
                    ("suggest", "recommendation_ai", ("context", "map")))),
}


def _template(mode):
    if type(mode) is not str or mode not in _PLANS:
        raise ValueError("Неизвестный сценарий.")
    title, description, allowed, entries = _PLANS[mode]
    steps = [{"key": k, "kind": op, "depends": list(deps)} for k, op, deps in entries]
    reserved = sum(RESERVE[s["kind"]] for s in steps)
    budget = {"max_steps": len(steps), "max_attempts": len(steps),
              "max_seconds": 600 if reserved else 180, "max_tokens": reserved}
    return {"id": mode, "title": title, "description": description, "steps": steps,
            "budget": budget, "auto_default": False, "auto_allowed": allowed}


def playbooks():
    """Fresh, serializable templates. No reads, execution or activations."""
    return [_template(mode) for mode in _PLANS]


def build_playbook(mode, query, model=""):
    """Build a reviewable plan, not a run or an AI prompt from project content."""
    template = _template(mode)
    if (type(query) is not str or not 2 <= len(query.strip()) <= 300 or len(query) > 300
            or not query.isprintable() or context_mode.sensitive_text(query)):
        raise ValueError("Введите безопасную поисковую тему, от 2 до 300 знаков.")
    if (type(model) is not str or len(model) > 160 or model and
            (not _MODEL.fullmatch(model) or any(t in model for t in ("cloud", "embedding", "reranker")))):
        raise ValueError("Нужен локальный тег Qwen или пустая строка.")
    steps = [s | {"query": query.strip(), "model": model if s["kind"] not in DETERMINISTIC else ""}
             for s in template["steps"]]
    return {"mode": mode, "steps": steps, "budget": template["budget"], "auto": False}


def _positive(value):
    return type(value) is int and 0 < value < 2**63


def _measured(row):
    """Only complete non-negative metering. Never turn partial counters into zero."""
    raw = row.get("usage")
    if type(raw) is not dict:
        return None
    good = lambda n: type(n) is int and 0 <= n < 2**53
    a, b, total = (raw.get(k) for k in ("input_tokens", "output_tokens", "total_tokens"))
    if good(a) and good(b):
        return a + b if total is None or good(total) and a + b == total else None
    return total if good(total) and a is None and b is None else None


class _WrongRoute(ValueError):
    """Unbound or unexpected provenance. Do not fetch, cancel or execute it."""


class GoalRunner:
    def __init__(self, workspace, router, engine, jobs=None):
        self.workspace = workspace
        self.router = router
        self.jobs = jobs if jobs is not None else router.jobs
        self.engine = engine
        self._uri = Path(workspace.path).resolve().as_uri() + "?mode=ro"
        self._lock = threading.RLock()
        self._armed = set()

    def _lookup(self, folder, step):
        """Stable key + exact stored input/plan binding, before reading report/queue.

        Local approval hashes use an empty credential epoch; a rotated DeepSeek
        credential must neither trigger a retry nor authorize a different route.
        """
        with closing(sqlite3.connect(self._uri, uri=True, timeout=5)) as cx:
            row = cx.execute("""SELECT id,plan,payload_hash,job_id FROM studio_router_runs
                    WHERE folder=? AND request_id=?""", (folder, step["request_id"])).fetchone()
            if row is None:
                if step.get("route_id") is not None:
                    raise _WrongRoute
                return None
            rid, encoded, stored, jid = row
            kind = step["kind"]
            provider = "deterministic" if kind in DETERMINISTIC else "qwen"
            try:
                plan = json.loads(encoded)
                if (kind not in KINDS or step.get("route_id") not in (None, rid) or
                        (plan["mode"], plan["kind"], plan["action"], plan["provider"],
                         plan["preference"], plan["state"]) != ("local", kind, kind, provider, "auto", "ready")
                        or type(plan["external_calls"]) is not int or plan["external_calls"] != 0
                        or plan["requires_approval"] is not False):
                    raise _WrongRoute
                model = plan["model"]
                if provider == "qwen" and (type(model) is not str or not _MODEL.fullmatch(model)
                        or any(t in model for t in ("cloud", "embedding", "reranker"))
                        or step["model"] not in ("", model)):
                    raise _WrongRoute
                bound = {"folder": folder, "plan": plan, "query": step["query"], "credential_epoch": ""}
                digest = hashlib.sha256(json.dumps(bound, sort_keys=True, ensure_ascii=False,
                                        separators=(",", ":")).encode()).hexdigest()
                if digest != stored:
                    raise _WrongRoute
            except (TypeError, KeyError, ValueError):
                raise _WrongRoute from None
            # A crash can leave a real Qwen job enqueued just before Router linked it.
            # Locate that exact job for cancellation only; never claim or re-link it.
            found = None
            if provider == "qwen":
                item = cx.execute("""SELECT id,role,model,query=? FROM studio_audit_jobs
                          WHERE folder=? AND request_id=?""", (step["query"], folder, "route-" + str(rid))).fetchone()
                if item is not None:
                    found, role, tag, query_ok = item
                    if role != kind.removeprefix("specialist_") or tag != model or query_ok != 1:
                        raise _WrongRoute
            if jid is not None and found != jid:
                raise _WrongRoute
            return rid, jid, found

    def _cancel_existing(self, folder, run, running=False):
        for step in run["steps"]:
            if step["state"] not in ("reserved", "linked"):
                continue
            try:
                match = self._lookup(folder, step)
                if match is None or match[2] is None:
                    continue
                job_id = match[2]
                # Atomic queue cancellation itself defines the race winner. A
                # queued job can start between get and cancel: discard late
                # output in that case, never imply its inference was killed.
                state = self.jobs.get(folder, job_id)["state"]
                if state == "queued" or running and state == "running":
                    self.jobs.cancel(folder, job_id)
            except (ValueError, sqlite3.Error):
                # Best effort only. Never cancel an unverified or foreign job.
                continue

    def recover(self):
        """Explicit primary-server startup hook, before the existing queue worker."""
        with self._lock:
            self._armed.clear()
            self._cursor = 0
            count = self.engine.recover()
            after = 0
            while rows := self.engine.active(limit=50, after=after):
                for row in rows:
                    self._cancel_existing(row["folder"], self.engine.get(row["folder"], row["id"]))
                after = rows[-1]["id"]
            return count

    def control(self, folder, run, version, action):
        with self._lock:
            row = self.engine.control(folder, run, version, action)
            if action in ("start", "resume") and row["state"] == "active":
                self._armed.add((folder, run))
            if action in ("pause", "cancel"):
                self._armed.discard((folder, run))
                self._cancel_existing(folder, row, running=action == "cancel")
            return row

    def _prior_fresh(self, folder, row):
        for step in row["steps"]:
            if step["state"] != "completed":
                continue
            match = self._lookup(folder, step)
            if match is None:
                return False
            item = self.router.status(folder, match[0])
            if item.get("stale") or item["state"] != "result_ready" or not isinstance(item.get("result"), dict):
                return False
        return True

    def _finish(self, folder, run, step, outcome, tokens=None):
        self.engine.finish(folder, run, step["key"], step["request_id"], outcome, tokens=tokens)
        return self.engine.get(folder, run)

    def _poll(self, folder, row, step):
        run = row["id"]
        try:
            match = self._lookup(folder, step)
        except _WrongRoute:
            return self._finish(folder, run, step, "ambiguous")
        if match is None:
            # There is no receipt. We cannot distinguish a pre-send crash
            # from an unknown local execution, and we never resend.
            return self._finish(folder, run, step, "ambiguous")
        rid, linked_job, found_job = match
        if step["route_id"] is None:
            self.engine.link(folder, run, step["key"], step["request_id"], rid)
        item = self.router.status(folder, rid)
        state = item["state"]
        if found_job is not None and linked_job is None:
            self._cancel_existing(folder, row, running=True)
            return self._finish(folder, run, step, "ambiguous")
        if state in ("queued", "running"):
            return self.engine.get(folder, run)
        if state == "planned":
            # Never begin somebody else's unstarted ledger claim.
            return self._finish(folder, run, step, "ambiguous")
        tokens = 0 if step["kind"] in DETERMINISTIC else _measured(item)
        if state == "result_ready":
            outcome = "completed"
            if item.get("stale") or not isinstance(item.get("result"), dict):
                outcome = "stale"
            else:
                try:
                    if not self._prior_fresh(folder, row):
                        outcome = "stale"
                except (ValueError, OSError, sqlite3.Error):
                    outcome = "stale"
            if tokens is None and outcome == "completed":
                outcome = "ambiguous"
        else:
            outcome = "failed" if state in ("failed", "blocked", "cancelled") else "ambiguous"
        return self._finish(folder, run, step, outcome, tokens=tokens)

    def tick(self, folder, run, *, manual=False, version=None):
        """One unit only. No raw route/result is returned, and no retry is issued."""
        if type(manual) is not bool or version is not None and not _positive(version):
            raise ValueError("Некорректная команда шага.")
        if manual and version is None:
            raise ValueError("Для ручного шага нужна текущая версия.")
        with self._lock:
            row = self.engine.get(folder, run)
            if version is not None and version != row["version"]:
                raise ValueError("Версия сценария изменилась.")
            row = self.engine.check(folder, run)
            if row["state"] != "active":
                self._armed.discard((folder, run))
                self._cancel_existing(folder, row, running=row["state"] in ("cancelled", "halted"))
            in_flight = next((s for s in row["steps"] if s["state"] in ("reserved", "linked")), None)
            if in_flight is not None:
                return self._poll(folder, row, in_flight)
            if (row["state"] != "active" or (folder, run) not in self._armed or
                    not manual and (not row["auto"] or row["mode"] in ("manual", "assisted"))):
                return row
            try:
                fresh = self._prior_fresh(folder, row)
            except (OSError, sqlite3.Error, ValueError):
                fresh = False
            if not fresh:
                return self.engine.halt(folder, run, row["version"], "stale_evidence")
            step = self.engine.claim(folder, run, row["version"], manual=manual)
            if not step:
                return self.engine.get(folder, run)
            # Only the CAS winner can reach submission, never a recovered claim.
            now = self.engine.check(folder, run)
            if (now["state"] != "active" or step["kind"] not in RESERVE or
                    step["reserved_tokens"] != RESERVE[step["kind"]]):
                return self._finish(folder, run, step, "ambiguous")
            try:
                existing = self._lookup(folder, step)
                if existing is None:
                    self.router.local_submit(folder, step["kind"], step["query"],
                                             step["model"], step["request_id"])
            except (ValueError, RuntimeError, OSError, sqlite3.Error):
                # Even an exception can follow a committed submit. Look up the
                # receipt; if it is absent or mismatched, fail closed, not retry.
                pass
            return self._poll(folder, self.engine.get(folder, run), step)

    def tick_active(self, limit=10):
        """Fair, bounded cycle. Only process-armed runs may dispatch fresh work."""
        if type(limit) is not int or not 1 <= limit <= 50:
            raise ValueError("Некорректный предел.")
        with self._lock:
            rows = self.engine.active(limit=limit, after=getattr(self, "_cursor", 0))
            if not rows:
                self._cursor = 0
                rows = self.engine.active(limit=limit, after=0)
            changed = []
            for row in rows:
                self._cursor = row["id"]
                try:
                    current = self.tick(row["folder"], row["id"])
                except (ValueError, OSError, sqlite3.Error):
                    # Isolate a concurrent CAS, transient read error, or
                    # broken project. No path here resends a reserved step.
                    continue
                if current["state"] != "active":
                    self._armed.discard((row["folder"], row["id"]))
                if current["version"] != row["version"]:
                    changed.append({"folder": row["folder"], "id": row["id"], "version": current["version"]})
            return changed
