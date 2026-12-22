"""Owner review of an exact JSON snapshot before release to an MCP client.

No persistence, network, or logging. Optional local freshness guards can invalidate a ticket. The caller must expose preview and
decision only through the local human UI, never as MCP tools. Loopback and an
opaque ticket do not isolate this process from malicious same-user processes.
"""
from dataclasses import dataclass
import json
import math
import secrets
from threading import Lock
from time import monotonic, time


ACTIONS = frozenset({
    "studio_status", "studio_folders", "studio_goals", "studio_history",
    "studio_search", "studio_architecture", "studio_audit",
    "studio_pmap_projects", "studio_pmap_snapshot", "studio_pmap_check",
    "studio_route", "studio_route_submit", "studio_route_status",
    "studio_architecture_focus", "studio_architecture_versions", "studio_architecture_compare", "studio_recommendations_history",
    "studio_memory_recall", "studio_sessions", "studio_session", "studio_goal_runs", "studio_goal_run", "studio_worktrees", "studio_worktree_reviews", "studio_evolution", "studio_evolution_candidate",
})
_UNAVAILABLE = "Disclosure ticket is unavailable."


def _snapshot(result, limit):
    """Bound work on oversized inputs; accept only real JSON values and string keys."""
    minimum = 0

    def validate(v, depth):
        nonlocal minimum
        minimum += 1
        kind = type(v)
        if kind is str:
            minimum += len(v) + 1
        if minimum > limit:
            raise ValueError("Disclosure result exceeds the size limit.")
        if depth > 64:
            raise ValueError("Disclosure result is too deeply nested.")
        if v is None or kind in (bool, str):
            return
        if kind is int:
            if v.bit_length() > 4 * limit:
                raise ValueError("Disclosure result exceeds the size limit.")
        elif kind is float:
            if not math.isfinite(v):
                raise ValueError("Disclosure result must be JSON.")
        elif kind in (list, dict):
            if len(v) > limit - minimum:
                raise ValueError("Disclosure result exceeds the size limit.")
            if kind is list:
                for item in v:
                    validate(item, depth + 1)
            else:
                for key, item in v.items():
                    if type(key) is not str:
                        raise ValueError("Disclosure keys must be strings.")
                    validate(key, depth + 1)
                    validate(item, depth + 1)
        else:
            raise ValueError("Disclosure result must be JSON.")

    validate(result, 0)
    encoder = json.JSONEncoder(sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                               allow_nan=False)
    buffer = bytearray()
    try:
        for chunk in encoder.iterencode(result):
            raw = chunk.encode("utf-8")
            if len(buffer) + len(raw) > limit:
                break
            buffer.extend(raw)
        else:
            return bytes(buffer)
    except (TypeError, ValueError, RecursionError, RuntimeError, OverflowError):
        raise ValueError("Disclosure result cannot be encoded as JSON.") from None
    raise ValueError("Disclosure result exceeds the size limit.")


@dataclass
class _Entry:
    action: str
    payload: bytes
    created: float
    expires: float
    deadline: float
    approved: bool = False
    validator: object = None

    def metadata(self, ticket):
        return {"ticket": ticket, "action": self.action,
                "state": "approved" if self.approved else "pending",
                "created": self.created, "expires": self.expires, "size": len(self.payload)}


class DisclosureGate:
    """Process-local one-shot gate. max_bytes is per result, max_pending includes approvals."""

    def __init__(self, ttl_seconds=300, max_pending=16, max_bytes=262144):
        if (type(ttl_seconds) not in (int, float) or not 0 < ttl_seconds <= 86400
                or type(max_pending) is not int or max_pending < 1
                or type(max_bytes) is not int or max_bytes < 1):
            raise ValueError("Invalid disclosure limits.")
        self._ttl = ttl_seconds
        self._max_pending = max_pending
        self._max_bytes = max_bytes
        self._entries = {}
        self._lock = Lock()

    def _expire(self):
        now = monotonic()
        for ticket in [t for t, e in self._entries.items() if e.deadline <= now]:
            del self._entries[ticket]

    def _entry(self, ticket):
        if type(ticket) is not str or len(ticket) != 43 or ticket not in self._entries:
            raise ValueError(_UNAVAILABLE)
        entry = self._entries[ticket]
        if entry.validator is not None:
            try:
                current = entry.validator() is True
            except Exception:
                current = False
            if not current:
                del self._entries[ticket]
                raise ValueError(_UNAVAILABLE)
        return entry

    def request(self, action, result, validator=None):
        if type(action) is not str or action not in ACTIONS:
            raise ValueError("Unknown disclosure action.")
        with self._lock:
            self._expire()
            if len(self._entries) >= self._max_pending:
                raise ValueError("Too many pending disclosures.")
            payload = _snapshot(result, self._max_bytes)
            ticket = secrets.token_urlsafe(32)
            if ticket in self._entries:
                raise ValueError("Could not issue disclosure ticket.")
            created = time()
            self._entries[ticket] = _Entry(action, payload, created, created + self._ttl,
                                            monotonic() + self._ttl, validator=validator)
            return {"status": "approval_required", "ticket": ticket,
                    "message": "Review this request in the local Intelligence Studio."}

    def list(self):
        with self._lock:
            self._expire()
            return [entry.metadata(ticket) for ticket, entry in self._entries.items()]

    def preview(self, ticket):
        with self._lock:
            self._expire()
            entry = self._entry(ticket)
            return {"metadata": entry.metadata(ticket), "result": json.loads(entry.payload)}

    def decide(self, ticket, approved):
        if type(approved) is not bool:
            raise ValueError("Decision must be true or false.")
        with self._lock:
            self._expire()
            entry = self._entry(ticket)
            if not approved:  # Reject or withdraw a still-uncollected approval.
                del self._entries[ticket]
                return {"status": "denied"}
            if entry.approved:
                raise ValueError(_UNAVAILABLE)
            entry.approved = True
            return {"status": "approved"}

    def collect(self, ticket):
        with self._lock:
            self._expire()
            entry = self._entry(ticket)
            if not entry.approved:
                return {"status": "pending"}
            del self._entries[ticket]
            return {"status": "released", "result": json.loads(entry.payload)}
