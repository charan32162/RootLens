"""Append-only, hash-chained audit log.

Every record includes the SHA-256 of the previous record, so any later modification, deletion or
reordering is detectable with `verify_chain`. Details are redacted before being stored.
"""

from __future__ import annotations

import hashlib
import json
import threading
from typing import Any

from rootlens.errors import ConcurrencyError
from rootlens.models import serialize
from rootlens.ports import AuditSink
from rootlens.redaction import redact
from rootlens.runtime import Runtime

GENESIS = "0" * 64
MAX_APPEND_ATTEMPTS = 5


def _digest(prev_hash: str, body: dict[str, Any]) -> str:
    payload = json.dumps(body, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256((prev_hash + payload).encode()).hexdigest()


class AuditLogger:
    def __init__(self, sink: AuditSink, runtime: Runtime) -> None:
        self._sink = sink
        self._rt = runtime
        self._lock = threading.Lock()

    def record(
        self,
        *,
        actor: str,
        action: str,
        outcome: str,
        resource_type: str = "",
        resource_id: str = "",
        incident_id: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        safe_details = redact(serialize(details or {}))
        with self._lock:
            # A shared sink (PostgreSQL) may reject an append whose prev_hash lost a race with another process:
            # re-read the head of the chain and try again, so the chain never forks.
            for attempt in range(MAX_APPEND_ATTEMPTS):
                prev = self._sink.last_hash()
                body = {
                    "id": self._rt.new_id("audit"),
                    "timestamp": self._rt.now().isoformat(),
                    "actor": actor,
                    "action": action,
                    "outcome": outcome,
                    "resource_type": resource_type,
                    "resource_id": resource_id,
                    "incident_id": incident_id,
                    "details": safe_details,
                    "prev_hash": prev,
                }
                record = {**body, "hash": _digest(prev, body)}
                try:
                    self._sink.append(record)
                except ConcurrencyError:
                    if attempt == MAX_APPEND_ATTEMPTS - 1:
                        raise
                    continue
                return record
        raise AssertionError("unreachable")  # pragma: no cover

    def records(self, incident_id: str | None = None, action: str | None = None) -> list[dict[str, Any]]:
        items = self._sink.all()
        if incident_id is not None:
            items = [r for r in items if r["incident_id"] == incident_id]
        if action is not None:
            items = [r for r in items if r["action"] == action]
        return items

    def verify_chain(self) -> bool:
        return verify_chain(self._sink.all())


def verify_chain(records: list[dict[str, Any]]) -> bool:
    prev = GENESIS
    for record in records:
        body = {k: v for k, v in record.items() if k != "hash"}
        if body.get("prev_hash") != prev or record.get("hash") != _digest(prev, body):
            return False
        prev = record["hash"]
    return True
